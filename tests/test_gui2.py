import asyncio
import gc
import hashlib
import threading
from http import HTTPStatus
from io import BytesIO, TextIOWrapper
from tkinter import Canvas, TclError, Text, Tk, Toplevel, ttk
from tkinter.font import nametofont
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pytest
from gidgethub import BadRequest
from httpx import AsyncClient, ConnectError, MockTransport, Response
from structlog import PrintLogger

from daxxl.assembler.assembler_controller import ReleaseAssemblerController, write_release_changelog
from daxxl.assembler.downloader import get_asset_version_cache_location
from daxxl.assembler.platforms.curse import CurseAssembler, CurseForgePreflightError
from daxxl.cli import _generate
from daxxl.defs import Archive, DevRelease, Side, VersionableType, technic_archive_name
from daxxl.exceptions import InvalidReleaseException, ReleaseNotFoundException
from daxxl.gui import gui2
from daxxl.gui.gui2 import GUI2
from daxxl.gui.workspace import PRESETS, BuildResults, ReleaseDraft, build_targets, missing_platform_file
from daxxl.models.artifact import CurseForgeOrigin, ExternalOrigin, GitHubOrigin, GitHubTracking, ModrinthOrigin
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_modpack import GTNHModpack
from daxxl.models.gtnh_release import Selection, load_release, parse_manifest
from daxxl.models.gtnh_version import ExtraAsset, GTNHVersion
from daxxl.models.mod_info import GTNHModInfo
from daxxl.services import asset_service, catalog_store
from daxxl.services.artifact_service import ArtifactService, IntegrityError, RepublicationError, set_mirror
from daxxl.services.catalog_store import CatalogStore, counter_path, json_text, read_history, write_history, write_if_changed
from daxxl.services.comparison_service import ComparisonService
from daxxl.services.counter_service import CounterService
from daxxl.services.download_service import DownloadService
from daxxl.services.github_client import GitHubClient
from daxxl.services.modpack_persistence import ModpackPersistenceService
from daxxl.services.release_service import ReleaseService, save_release
from daxxl.services.update_orchestrator import AssetUpdateError, AssetUpdateOrchestrator
from daxxl.services.update_service import UpdateService
from daxxl.utils import AttributeDict


@pytest.fixture(autouse=True)
def collect_tk_objects():
    yield
    # Finalize Tk variables on the UI thread, not in a later build worker.
    gc.collect()


@pytest.fixture
def assets():
    config = {"name": "Config", "repo_url": "https://example.test", "latest_version": "2", "versions": [{"version_tag": "1"}, {"version_tag": "2"}]}
    mod = {
        "name": "Example",
        "legacy_section": "github_mods",
        "latest_version": "2",
        "side": "BOTH",
        "versions": [{"version_tag": "1"}, {"version_tag": "2"}],
    }
    return AvailableAssets.parse_obj({"config": config, "translations": config, "mods": [mod]})


def release(name="daily", **fields):
    baseline = f"previous_{name}" if name in {channel.value for channel in DevRelease} else None
    return parse_manifest({"version": name, "last_version": baseline, "config": "1", "github_mods": {"Example": "1"}, "external_mods": {}} | fields)


@pytest.fixture
def workspace(assets, tmp_path, monkeypatch):
    try:
        app = GUI2()
    except TclError:
        pytest.skip()
    for callback in app.tk.splitlist(app.tk.call("after", "info")):
        app.after_cancel(callback)
    app.withdraw()
    store = CatalogStore(tmp_path)
    write_if_changed(store.schema_path, json_text({"schema_version": 2}))
    for version in assets.mods[0].versions:
        version.origin = ExternalOrigin(download_url="https://example.test/mod.jar")
    store.save(assets)
    directory = tmp_path / "releases" / "manifests"
    directory.mkdir(parents=True)
    monkeypatch.setattr("daxxl.models.gtnh_release.RELEASE_MANIFEST_DIR", directory)
    monkeypatch.setattr("daxxl.services.release_service.RELEASE_MANIFEST_DIR", directory)
    monkeypatch.setattr("daxxl.services.release_service.load_release", lambda name, *args: load_release(name, directory))
    monkeypatch.setattr(gui2, "load_release", lambda name: load_release(name, directory))
    persistence = ModpackPersistenceService()
    persistence.manifest_path = tmp_path / "gtnh-modpack.json"
    pack = GTNHModpack()
    persistence.save(pack)
    service = ReleaseService(pack, assets, persistence, catalog=store)
    app.context = Mock(
        assets=assets,
        mod_pack=pack,
        persistence=persistence,
        release_service=service,
        asset_service=Mock(store=store, load_assets=store.load),
        comparison=ComparisonService(assets),
        update_service=UpdateService(assets, service, AsyncMock()),
    )
    service.add_release(release("previous_daily").copy(update={"visible": False}))
    service.add_release(release())
    asyncio.run(app.load_releases())
    app.open_release("daily")
    try:
        yield app
    finally:
        app.destroy()


def test_open_reloads_catalog_and_revalidates_failed_saves(workspace, monkeypatch):
    app = workspace
    store = app.data.asset_service.store
    fresh = store.load()
    fresh.mods[0].add_version(GTNHVersion(version_tag="3", origin=ExternalOrigin(download_url="https://example.test/mod.jar")))
    store.save(fresh)
    current = app.data.release_service.get_release("daily")
    current.config = "2"
    current.mods["example"].version_tag = "3"
    app.data.release_service.add_release(current, update=True, revision=current._revision)
    assert not app.data.assets.mods[0].has_version("3")
    assert asyncio.run(app.switch_release()) == "Opened daily"
    assert app.catalog_version.get() in {"1", "2", "3"} and app.data.assets.mods[0].has_version("3")
    assert app.release_table.set("example", "Reference") == "OK"
    pack = app.data.persistence.load()
    pack.client_exclusions = ["config/example.cfg"]
    app.data.persistence.save(pack)
    rules = Mock(return_value=Mock(result=None))
    monkeypatch.setattr(gui2, "PackRules", rules)
    asyncio.run(app.pack_rules())
    assert rules.call_args.args[1].client_exclusions == ["config/example.cfg"]
    assert app.data.mod_pack.client_exclusions == pack.client_exclusions
    draft = app.need_draft()
    draft.value.visible = False
    with monkeypatch.context() as patch:
        patch.setattr(app.data.release_service, "add_release", Mock(side_effect=ValueError("conflict")))
        patch.setattr(app.data.asset_service, "load_assets", Mock(side_effect=OSError("locked")))
        with pytest.raises(ValueError, match="conflict"):
            asyncio.run(app.save_draft())
        app.release_query.set("Example")
        assert app.release_table.set("example", "Reference") == "Not checked"
        asyncio.run(app.toggle_visibility())
        assert "Catalog not checked" in app.banner.get()
        assert app.release_table.set("example", "Reference") == "Not checked"
        assert all(button.instate(["disabled"]) for button in (app.cache_button, app.assemble_button, app.technic_button, app.publish_button))
        assert "locked" in app.build_hint.cget("text") and "Reload releases" in app.build_hint.cget("text")
    asyncio.run(app.load_releases())
    assert app.release_table.set("example", "Reference") == "OK"
    assert "Catalog not checked" not in app.banner.get()
    draft.value.visible = False
    # Simulate an external writer that bypasses application dependency checks.
    for path in store.paths("example"):
        path.unlink()
    with pytest.raises(InvalidReleaseException):
        asyncio.run(app.save_draft())
    assert draft.dirty and "Invalid references" in app.banner.get()
    assert app.release_table.set("!mods:example", "Reference") == "Unresolved"
    monkeypatch.setattr(gui2, "askyesnocancel", lambda *args, **kwargs: False)
    asyncio.run(app.switch_release())
    assert not app.need_draft().dirty
    assert "Saved" in app.banner.get() and "Invalid references" in app.banner.get()
    assert all(button.instate(["disabled"]) for button in (app.cache_button, app.assemble_button, app.technic_button, app.publish_button))
    assert app.release_actions.entrycget("Changelog", "state") == "disabled"
    assert "example" in app.build_hint.cget("text")


def test_release_loading_can_retry_after_a_startup_lock(workspace, monkeypatch):
    app = workspace
    app.draft = None
    app.releases.clear()
    app.release_choices()
    context = app.data
    app.context = None
    client = Mock(is_closed=False)
    create_client = Mock(return_value=client)
    monkeypatch.setattr(gui2, "AsyncClient", create_client)
    factory = Mock(side_effect=[OSError("index locked"), context])
    monkeypatch.setattr(gui2, "AppContext", factory)
    report = Mock()
    monkeypatch.setattr(app, "show_report", report)

    async def retry():
        button = app.release_commands["Reload releases"]
        app.start("Load workspace", lambda: app.load(None))
        assert button.instate(["disabled"]) and app.active_task is not None
        await app.active_task
        assert app.context is None and button.instate(["!disabled"])
        assert "index locked" in report.call_args.args[1][0][1]
        button.invoke()
        assert button.instate(["disabled"]) and app.active_task is not None
        await app.active_task
        assert app.status.get() == "Workspace ready" and button.instate(["!disabled"])

    asyncio.run(retry())
    assert app.http is client and factory.call_count == 2 and create_client.call_count == 1
    app.draft = None
    app.releases.clear()
    app.release_choices()
    with app.data.persistence.lock(), pytest.raises(ValueError, match="locked"):
        asyncio.run(app.load_releases())
    assert not app.manifest_list.get_children()
    assert any(button.cget("text") == "Reload releases" for button in app.mutating if isinstance(button, ttk.Button))
    assert asyncio.run(app.reload_releases()) == "Release list reloaded"
    assert asyncio.run(app.switch_release()) == "Opened daily"
    saved = context.release_service.get_release("daily")
    saved.config = "2"
    context.release_service.add_release(saved, update=True, revision=saved._revision)
    asyncio.run(app.reload_releases())
    assert app.config_picker.get() == app.manifest_list.set("daily", "Config") == "2"
    assert not app.need_draft().dirty and "Saved" in app.banner.get()
    draft = app.need_draft()
    draft.value.config = "1"
    asyncio.run(app.reload_releases())
    assert app.draft is draft and draft.dirty and draft.value.config == "1"
    saved = context.release_service.get_release("daily")
    saved.visible = False
    context.release_service.add_release(saved, update=True, revision=saved._revision)
    assert "draft kept" in asyncio.run(app.reload_releases())
    assert app.draft is draft and draft.dirty and draft.value.config == "1"
    app.open_release("daily")
    (context.persistence.manifest_path.parent / "releases/manifests/daily.json").unlink()
    assert "no longer available" in asyncio.run(app.reload_releases())
    assert app.draft is None and app.config_picker.get() == "" and not app.manifest_list.selection()


@pytest.mark.parametrize("channel", list(DevRelease))
@pytest.mark.parametrize("unavailable", ["Config", "Translations", "snapshot file", "snapshot index", "snapshot file and index"])
def test_generation_stops_before_rotation_on_unavailable_inputs(workspace, monkeypatch, channel, unavailable):
    context = workspace.data
    root = context.persistence.manifest_path.parent
    if channel != DevRelease.DAILY:
        context.release_service.add_release(release(f"previous_{channel.value}"))
        context.release_service.add_release(release(channel.value))
    context.assets.mods[0].auto_update = GitHubTracking(repo="owner/Example")
    context.assets.translations.name = "Translations"
    context.counter = CounterService(root)
    write_if_changed(counter_path(root, channel), json_text({"latest": 9, "latest_successful": 9}))
    snapshot = f"previous_{channel.value}"
    if "file" in unavailable:
        (root / "releases/manifests" / f"{snapshot}.json").unlink()
    if "index" in unavailable:
        context.mod_pack.releases.remove(snapshot)
        context.persistence.save(context.mod_pack)
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    async def lookup(name):
        if name == unavailable:
            raise OSError("repo unavailable")
        return Mock()

    context.asset_service.update_tracked_mod = AsyncMock(return_value=False)
    context.asset_service.update_versionable_from_repo = AsyncMock(return_value=False)
    github = Mock(get_repo=AsyncMock(side_effect=lookup))
    orchestrator = AssetUpdateOrchestrator(github, context.asset_service, context.assets)
    monkeypatch.setattr(orchestrator, "_refresh_translations", AsyncMock(return_value=False))
    context.update_service = UpdateService(context.assets, context.release_service, orchestrator.update_all)
    monkeypatch.setattr(_generate, "AppContext", lambda client: context)
    missing_snapshot = unavailable.startswith("snapshot")
    with pytest.raises(ReleaseNotFoundException if missing_snapshot else AssetUpdateError, match=snapshot if missing_snapshot else "repo unavailable") as error:
        asyncio.run(_generate.generate_release(channel, True, None))
    if missing_snapshot:
        assert f"{snapshot}.json" in str(error.value) and "gtnh-modpack.json" in str(error.value)
        github.get_repo.assert_not_awaited()
        context.asset_service.update_tracked_mod.assert_not_awaited()
        context.asset_service.save_assets.assert_not_called()
    assert context.counter.get_dev_release_count(channel) == 9
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("reload", ["success", "failure", "deleted"])
def test_discard_reloads_the_saved_revision_after_a_conflict(workspace, monkeypatch, reload):
    app = workspace
    service = app.data.release_service
    current = service.get_release("daily")
    current.config = "2"
    service.add_release(current, update=True, revision=current._revision)
    app.need_draft().value.visible = False
    with pytest.raises(ValueError, match="changed or was deleted"):
        asyncio.run(app.save_draft())
    monkeypatch.setattr(gui2, "askyesno", lambda *args, **kwargs: True)
    if reload == "failure":
        monkeypatch.setattr(app.data.asset_service, "load_assets", Mock(side_effect=OSError("locked")))
    elif reload == "deleted":
        (app.data.persistence.manifest_path.parent / "releases/manifests/daily.json").unlink()
    result = asyncio.run(app.discard_draft())
    if reload == "success":
        assert result == "Draft changes discarded"
        draft = app.need_draft()
        assert draft.value.config == "2" and draft.revision == current._revision and not draft.dirty
        draft.value.visible = False
        assert asyncio.run(app.save_draft()) == "Saved daily"
    else:
        assert result is not None and ("could not be reloaded" if reload == "failure" else "no longer available") in result
        assert app.draft is None and "Saved" not in app.banner.get()


def test_draft_freezes_v1_side_and_saves_only_after_confirmation(assets, tmp_path, monkeypatch):
    saved = release("manual")
    draft = ReleaseDraft.open(saved, assets)
    assert not draft.dirty
    assets.mods[0].side = Side.SERVER
    assert draft.value.selections(assets)[0]["example"][1].side == Side.BOTH
    draft.select("example", "2", Side.CLIENT, assets)
    assert draft.dirty
    assert assets.mods[0].side == Side.SERVER and saved.github_mods["Example"].version == "1"
    context = Mock(assets=assets, release_service=Mock(add_release=Mock(return_value=False)))
    with pytest.raises(ValueError, match="Could not save"):
        draft.save(context)
    assert draft.dirty
    context.release_service.add_release.return_value = True
    draft.save(context)
    assert not draft.dirty
    context.persistence.save.assert_not_called()
    draft.select("example", "2", Side.NONE, assets)
    assert draft.value.mods == {}
    draft.discard()
    assert draft.value.mods["example"].side == Side.CLIENT

    store = CatalogStore(tmp_path)
    write_if_changed(store.schema_path, json_text({"schema_version": 2}))
    for version in assets.mods[0].versions:
        version.origin = ExternalOrigin(download_url="https://example.test/mod.jar")
    store.save(assets)
    context = Mock(assets=assets, release_service=ReleaseService(GTNHModpack(), assets, catalog=store))
    monkeypatch.setattr("daxxl.models.gtnh_release.RELEASE_MANIFEST_DIR", tmp_path)
    monkeypatch.setattr("daxxl.services.release_service.RELEASE_MANIFEST_DIR", tmp_path)
    context.release_service.add_release(saved)
    draft = ReleaseDraft.open(saved, assets, name="new")
    other = store.load()

    def save_with_competing_catalog_writer(*args, **kwargs):
        with pytest.raises(ValueError, match="catalog is locked"):
            store.save(other)
        return save_release(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("daxxl.services.release_service.save_release", save_with_competing_catalog_writer)
        draft.save(context)
    assert not draft.dirty and (tmp_path / "new.json").exists()
    draft = ReleaseDraft.open(saved, assets, name="stale")
    other.mods.clear()
    other.refresh_modmap()
    store.save(other)
    with pytest.raises(InvalidReleaseException, match="example"):
        draft.save(context)
    assert draft.dirty and not (tmp_path / "stale.json").exists()


@pytest.mark.parametrize("baseline", ["daily", "stable", ""])
def test_new_release_uses_fresh_source_and_rejects_later_changes(workspace, monkeypatch, baseline):
    app = workspace
    service = app.data.release_service
    service.add_release(release("stable").copy(update={"visible": False}))
    source = service.get_release("daily")
    source.mods["example"].version_tag = "2"
    service.add_release(source, update=True, revision=source._revision)
    real_form = gui2.Form
    form = Mock(result={"Release name": "saved-copy", "Copy from release": "daily"})
    monkeypatch.setattr(gui2, "Form", Mock(return_value=form))
    confirm = Mock(side_effect=AssertionError("Saving a baseline must not open a prompt"))
    monkeypatch.setattr(gui2, "askyesno", confirm)
    monkeypatch.setattr(gui2, "askyesnocancel", confirm)
    report = Mock()
    monkeypatch.setattr(app, "show_report", report)
    directory = app.data.persistence.manifest_path.parent / "releases/manifests"
    original = {path: path.read_bytes() for path in directory.glob("*.json")}
    for reserved in gui2.RELEASE_CHANNELS:
        form.result["Release name"] = reserved
        with pytest.raises(ValueError, match="reserved"):
            asyncio.run(app.new_release())
    form.result["Release name"] = "saved-copy"
    checked = []

    def create():
        dialog = next(child for child in app.winfo_children() if isinstance(child, real_form))
        dialog.values["Copy from release"].set("previous_daily")
        for invalid in ("", "bad/name", "stable", *gui2.RELEASE_CHANNELS):
            dialog.values["Release name"].set(invalid)
            dialog.ok()
            assert dialog.winfo_exists() and dialog.result is None
            assert dialog.values["Copy from release"].get() == "previous_daily"
            assert dialog.values["Release name"].get() == invalid
            assert dialog.initial_focus is dialog.inputs["Release name"]
            assert not app.need_draft().dirty
        dialog.values["Release name"].set("saved-copy")
        dialog.values["Copy from release"].set("daily")
        checked.append(True)
        dialog.ok()

    with monkeypatch.context() as patch:
        patch.setattr(gui2, "Form", real_form)
        patch.setattr(gui2, "showerror", Mock())
        app.after(100, create)
        timer = app.after(3000, lambda: [child.destroy() for child in app.winfo_children() if isinstance(child, real_form)])
        asyncio.run(app.new_release())
        app.after_cancel(timer)
    assert checked
    assert app.release_scope == "" and app.release_tabs.select() == str(app.release_pages[""])
    assert app.previous_picker.get() == ""
    assert app.need_draft().value.last_version is None
    assert app.need_draft().baseline.last_version == "previous_daily"
    assert "stable" in app.previous_picker["values"] and not app.manifest_list.exists("stable")
    assert app.previous_picker in app.mutating
    app.previous_picker.set(baseline)
    app.previous_picker.event_generate("<<ComboboxSelected>>")
    draft = app.need_draft()
    assert draft.value.last_version == (baseline or None) and app.compare_picker.get() == "daily"
    assert service.get_release("saved-copy") is None
    app.compare_picker.set("daily" if baseline == "stable" else "stable")
    asyncio.run(app.compare())
    assert draft.value.last_version == (baseline or None)
    asyncio.run(app.preview_changes())
    assert (None, f"Changelog base: previous_daily → {baseline or '(none)'}") in report.call_args.args[1]
    assert asyncio.run(app.save_draft()) == "Saved saved-copy"
    saved = service.get_release("saved-copy")
    assert saved.last_version == (baseline or None) and saved.mods["example"].version_tag == "2"
    assert {path: path.read_bytes() for path in original} == original
    changelogs = directory.parent / "changelogs"
    changelogs.mkdir()
    monkeypatch.setattr("daxxl.assembler.assembler_controller.RELEASE_CHANGELOG_DIR", changelogs)
    monkeypatch.setattr(gui2, "AppContext", lambda client: app.data)
    generate = Mock(wraps=app.data.comparison.generate_changelog)
    monkeypatch.setattr(app.data.comparison, "generate_changelog", generate)
    asyncio.run(app.changelog())
    assert (changelogs / f"changelog from {baseline or None} to saved-copy.md").exists()
    previous = generate.call_args.args[1]
    assert (previous.version if previous is not None else None) == (baseline or None)
    assert asyncio.run(app.save_draft()) == "No unsaved changes"
    assert not draft.dirty

    replacement = "daily" if baseline == "stable" else "stable"
    app.previous_picker.set(replacement)
    app.previous_picker.event_generate("<<ComboboxSelected>>")
    assert draft.dirty and service.get_release("saved-copy").last_version == (baseline or None)
    asyncio.run(app.preview_changes())
    assert (None, f"Changelog base: {baseline or '(none)'} → {replacement}") in report.call_args.args[1]
    with monkeypatch.context() as patch:
        patch.setattr(gui2, "askyesno", lambda *args, **kwargs: True)
        asyncio.run(app.discard_draft())
    assert app.previous_picker.get() == baseline and not app.need_draft().dirty
    app.previous_picker.set(replacement)
    app.previous_picker.event_generate("<<ComboboxSelected>>")
    assert asyncio.run(app.save_draft()) == "Saved saved-copy"
    assert service.get_release("saved-copy").last_version == replacement
    app.open_release("saved-copy")
    assert app.previous_picker.get() == replacement
    assert "saved-copy" not in app.previous_picker["values"]
    confirm.assert_not_called()

    form.result["Release name"] = "collision"
    reload_releases = app.load_releases
    before = app.need_draft()

    async def concurrent_create():
        service.add_release(release("collision"))
        await reload_releases()

    with monkeypatch.context() as patch:
        patch.setattr(app, "load_releases", concurrent_create)
        with pytest.raises(ValueError, match="already exists"):
            asyncio.run(app.new_release())
    assert app.draft is before and not before.dirty
    form.result["Release name"] = "new"
    asyncio.run(app.new_release())
    draft = app.need_draft()
    assert draft.value.mods["example"].version_tag == "2"
    app.previous_picker.set(baseline)
    app.previous_picker.event_generate("<<ComboboxSelected>>")
    source.config = "2"
    service.add_release(source, update=True, revision=source._revision)
    with pytest.raises(ValueError, match="changed or was deleted"):
        asyncio.run(app.save_draft())
    assert draft.dirty and service.get_release("new") is None
    (app.data.persistence.manifest_path.parent / "releases/manifests/daily.json").unlink()
    with pytest.raises(ValueError, match="changed or was deleted"):
        asyncio.run(app.save_draft())
    assert service.get_release("new") is None
    app.data.persistence.manifest_path.write_bytes(b"invalid index")
    monkeypatch.setattr(gui2, "askyesno", lambda *args, **kwargs: True)
    assert "discarded; releases could not be reloaded" in asyncio.run(app.discard_draft())
    assert app.draft is None and not app.manifest_list.selection()
    assert app.data.persistence.manifest_path.read_bytes() == b"invalid index"


@pytest.mark.parametrize("channel", [DevRelease.DAILY, DevRelease.EXPERIMENTAL])
def test_historical_baselines_allow_edits_but_not_invalid_new_references(workspace, channel):
    service = workspace.data.release_service
    if channel == DevRelease.EXPERIMENTAL:
        service.add_release(release(f"previous_{channel.value}"))
        service.add_release(release(channel.value))
    for _ in range(2):
        asyncio.run(workspace.data.update_service.update_rolling_release(channel, update_available=False))
    previous = service.get_release(f"previous_{channel.value}")
    assert previous.last_version is None
    current = service.get_release(channel.value)
    assert current.last_version == previous.version
    directory = workspace.data.persistence.manifest_path.parent / "releases/manifests"
    before = {path: path.read_bytes() for path in directory.glob("*.json")}
    for baseline in (None, "", channel.value, "manual", f"previous_{'experimental' if channel == DevRelease.DAILY else 'daily'}"):
        invalid = current.copy(update={"last_version": baseline})
        for action in (
            lambda: service.add_release(invalid),
            lambda: service.add_release(invalid, update=True, revision=current._revision),
            lambda: service.rotate_release(invalid, current, previous),
            lambda: ReleaseAssemblerController(workspace.data, invalid),
            lambda: write_release_changelog(workspace.data, invalid),
        ):
            with pytest.raises(ValueError, match=f"must use 'previous_{channel.value}'"):
                action()
        assert {path: path.read_bytes() for path in before} == before
    snapshot_path = directory / f"{previous.version}.json"
    persistence = workspace.data.persistence
    index = persistence.load()
    for missing in ("file", "index", "both"):
        if missing != "index":
            snapshot_path.unlink()
        if missing != "file":
            persistence.save(index.copy(update={"releases": index.releases - {previous.version}}))
        missing_state = {path: path.read_bytes() for path in persistence.manifest_path.parent.rglob("*") if path.is_file()}
        for expected_previous in (previous, None):
            with pytest.raises(ReleaseNotFoundException, match=f"snapshot '{previous.version}' is unavailable") as error:
                service.rotate_release(current, current, expected_previous)
            assert str(snapshot_path) in str(error.value) and "gtnh-modpack.json" in str(error.value)
            assert {path: path.read_bytes() for path in persistence.manifest_path.parent.rglob("*") if path.is_file()} == missing_state
        snapshot_path.write_bytes(before[snapshot_path])
        persistence.save(index)
    snapshot_path.unlink()
    with pytest.raises(ValueError, match=f"Previous release '{previous.version}' is unavailable"):
        service.add_release(current, update=True, revision=current._revision)
    for action in (ReleaseAssemblerController, write_release_changelog):
        for revision in (None, previous._revision):
            with pytest.raises(ReleaseNotFoundException, match=previous.version) as error:
                action(workspace.data, current, previous_revision=revision)
            assert f"{previous.version}.json" in str(error.value) and "gtnh-modpack.json" in str(error.value)
            assert "changed on disk" not in str(error.value)
        snapshot_path.write_bytes(before[snapshot_path] + b"\n")
        with pytest.raises(ValueError, match="changed on disk"):
            action(workspace.data, current, previous_revision=previous._revision)
        snapshot_path.unlink()
    snapshot_path.write_bytes(before[snapshot_path])
    for baseline in (previous.version, "removed-stable"):
        previous.last_version = baseline
        save_release(previous, workspace.data.assets, update=True)
        asyncio.run(workspace.load_releases())
        workspace.open_release(previous.version)
        assert workspace.previous_picker.get() == baseline
        before_visibility = "Visible" if previous.visible else "Hidden"
        after_visibility = "Hidden" if previous.visible else "Visible"
        assert workspace.draft_panel.cget("text").endswith(before_visibility)
        assert workspace.release_actions.entrycget(0, "label") == ("Hide" if previous.visible else "Show")
        assert workspace.release_actions.entrycget("Delete…", "state") == "disabled"
        assert f"Baseline for {channel.value}" in workspace.draft_hint.cget("text")

        async def toggle():
            workspace.release_actions.invoke(0)
            assert workspace.active_task is not None
            await workspace.active_task

        asyncio.run(toggle())
        assert workspace.draft_panel.cget("text").endswith(after_visibility)
        assert after_visibility.lower() in workspace.status.get()
        assert workspace.manifest_list.set(previous.version, "Visibility") == before_visibility
        assert workspace.release_actions.entrycget(0, "label") == ("Show" if previous.visible else "Hide")
        assert asyncio.run(workspace.save_draft()) == f"Saved {previous.version}"
        assert workspace.manifest_list.set(previous.version, "Visibility") == after_visibility
        previous = service.get_release(previous.version)
        assert previous.last_version == baseline
        previous.last_version = "new-missing-base"
        with pytest.raises(ValueError, match="Previous release"):
            service.add_release(previous, update=True, revision=previous._revision)
    with pytest.raises(ValueError, match="Previous release"):
        service.add_release(release("new", last_version="removed-stable"))
    service.add_release(release("baseline"))
    directory = workspace.data.persistence.manifest_path.parent / "releases/manifests"
    previous = service.get_release(previous.version)
    original = (directory / f"{previous.version}.json").read_bytes()
    previous.last_version = "baseline"
    baseline = {"version": "baseline", "config": "1", "github_mods": {"Unknown": "1"}, "external_mods": {}}
    for contents in ("{", json_text(baseline | {"schema_version": 99}), json_text(baseline | {"version": "wrong-name"})):
        (directory / "baseline.json").write_text(contents, encoding="utf-8")
        with pytest.raises(ValueError, match="baseline.json"):
            service.add_release(previous, update=True, revision=previous._revision)
        assert (directory / f"{previous.version}.json").read_bytes() == original
    (directory / "baseline.json").write_text(json_text(baseline), encoding="utf-8")
    assert service.add_release(previous, update=True, revision=previous._revision)
    assert service.get_release(previous.version).last_version == "baseline"


@pytest.mark.parametrize("channel", list(DevRelease))
def test_release_workspaces_protect_drafts_and_keep_rolling_actions_local(workspace, monkeypatch, channel):
    app = workspace
    service = app.data.release_service
    service.add_release(release("manual"))
    service.add_release(release("hidden").copy(update={"visible": False}))
    if channel == DevRelease.EXPERIMENTAL:
        service.add_release(release("previous_experimental").copy(update={"visible": False}))
        service.add_release(release("experimental"))
    asyncio.run(app.load_releases())
    app.open_release("manual")
    assert [app.release_tabs.tab(tab, "text") for tab in app.release_tabs.tabs()] == ["Manual releases", "Daily", "Experimental"]
    assert app.manifest_list.get_children() == ("manual",)
    app.show_hidden.set(True)
    app.release_choices()
    assert set(app.manifest_list.get_children()) == {"manual", "hidden"}
    confirm = Mock()
    report = Mock()
    monkeypatch.setattr(gui2, "askyesnocancel", confirm)
    monkeypatch.setattr(app, "show_report", report)
    directory = app.data.persistence.manifest_path.parent / "releases/manifests"
    snapshot = directory / f"previous_{channel.value}.json"
    original_snapshot = snapshot.read_bytes()

    async def select(scope):
        app.release_tabs.select(app.release_pages[scope])
        app.update()
        if app.active_task is not None:
            await app.active_task
        app.update()

    for choice in (None, False, True):
        app.open_release("manual")
        draft = app.need_draft()
        draft.value.config = "2"
        app.render_draft()
        confirm.return_value = choice
        asyncio.run(select(channel.value))
        assert service.get_release("manual").config == ("2" if choice else "1")
        if choice is None:
            assert app.draft is draft and draft.dirty
            assert app.release_scope == "" and app.release_tabs.select() == str(app.release_pages[""])
            assert app.target_panel.cget("text") == "Assembly · manual"
        else:
            assert app.release_scope == channel.value
            assert app.need_draft().value.version == channel.value
            assert app.target_panel.cget("text") == f"Assembly · {channel.value}"
        assert snapshot.read_bytes() == original_snapshot
    assert confirm.call_count == 3
    assert set(app.manifest_list.get_children()) == {channel.value, f"previous_{channel.value}"}
    assert app.fixed_previous.cget("text") == f"previous_{channel.value} (fixed)"
    assert not app.previous_picker.winfo_manager() and app.previous_picker.instate(["disabled"])
    app.previous_picker.set("manual")
    app.previous_picker.event_generate("<<ComboboxSelected>>")
    assert app.need_draft().value.last_version == f"previous_{channel.value}" and not app.need_draft().dirty
    app.compare_picker.set("manual")
    asyncio.run(app.compare())
    assert app.need_draft().value.last_version == f"previous_{channel.value}"
    assert app.release_actions.entrycget("Delete…", "state") == "disabled"
    browse = Mock()
    monkeypatch.setattr(gui2.webbrowser, "open", browse)
    app.channel_links[channel.value].invoke()
    browse.assert_called_once_with(f"{gui2.WORKFLOWS}/{channel.value}-modpack-build.yml")
    before_trial = {path: path.read_bytes() for path in directory.glob("*.json")}

    async def trial():
        app.release_commands[f"Trial {channel.value}"].invoke()
        assert app.active_task is not None
        await app.active_task

    asyncio.run(trial())
    assert app.need_draft().dirty and app.need_draft().value.last_version == f"previous_{channel.value}"
    assert {path: path.read_bytes() for path in before_trial} == before_trial
    app.open_release(channel.value)
    snapshot.unlink()
    asyncio.run(app.reload_releases())
    assert f"Missing snapshot: previous_{channel.value}" in app.release_hint.cget("text")
    trial_button = app.release_commands[f"Trial {channel.value}"]
    assert trial_button.instate(["disabled"])
    trial_button.invoke()
    assert app.active_task is None
    with pytest.raises(ValueError, match="Missing snapshot"):
        asyncio.run(app.trial(channel))
    snapshot.write_bytes(original_snapshot)
    asyncio.run(app.reload_releases())
    assert trial_button.instate(["!disabled"])
    manifest = directory / f"{channel.value}.json"
    original_manifest = manifest.read_bytes()
    for baseline in (None, "manual"):
        write_if_changed(manifest, json_text(catalog_store.read_object(manifest) | {"last_version": baseline}))
        asyncio.run(app.reload_releases())
        assert trial_button.instate(["disabled"])
        assert f"must use 'previous_{channel.value}'" in app.release_hint.cget("text")
        with pytest.raises(ValueError, match="must use"):
            asyncio.run(app.trial(channel))
    manifest.write_bytes(original_manifest)
    asyncio.run(app.reload_releases())
    assert trial_button.instate(["!disabled"])
    asyncio.run(select(""))
    assert app.need_draft().value.version == "manual" and app.previous_picker.winfo_manager() == "pack"
    app.open_release("hidden")
    hidden_draft = app.need_draft()
    include_hidden = next(widget for widget in app.release_pages[""].winfo_children() if isinstance(widget, ttk.Checkbutton))
    include_hidden.invoke()
    assert not app.show_hidden.get() and not app.manifest_list.exists("hidden")
    assert app.draft is hidden_draft
    assert "Active release 'hidden' is filtered out" in app.release_hint.cget("text")
    assert "Include hidden" in app.release_hint.cget("text")
    asyncio.run(select(channel.value))
    asyncio.run(select(""))
    assert app.need_draft().value.version == "hidden" and not app.manifest_list.selection()
    assert app.target_panel.cget("text") == "Assembly · hidden"
    assert "Active release 'hidden' is filtered out" in app.release_hint.cget("text")
    include_hidden.invoke()
    assert app.manifest_list.exists("hidden") and "filtered out" not in app.release_hint.cget("text")
    app.open_release("manual")
    draft = app.need_draft()
    with monkeypatch.context() as patch:
        patch.setattr(app, "load_releases", AsyncMock(side_effect=OSError("locked")))
        asyncio.run(select(channel.value))
    assert app.draft is draft and app.release_scope == ""
    assert report.call_args.args[0] == "Switch release workspace failed"

    async def busy():
        app.active_task = asyncio.current_task()
        app.update_actions()
        app.release_tabs.select(app.release_pages[channel.value])
        app.update()
        assert app.release_scope == "" and app.draft is draft
        assert app.release_tabs.select() == str(app.release_pages[""])
        app.active_task = None
        app.update_actions()

    asyncio.run(busy())
    (directory / f"{channel.value}.json").unlink()
    asyncio.run(select(channel.value))
    assert app.draft is None and app.release_scope == channel.value
    assert f"Missing channel: {channel.value}" in app.release_hint.cget("text")
    assert trial_button.instate(["disabled"])
    assert app.target_panel.cget("text") == "Assembly · no release open"
    assert app.cache_button.instate(["disabled"]) and app.assemble_button.instate(["disabled"])
    app.deiconify()
    app.tabs.select(app.release_tab)
    app.update()

    async def keyboard():
        for _ in range(app.release_tabs.index("current")):
            app.release_tabs.focus_force()
            app.update()
            app.release_tabs.event_generate("<Left>")
            app.update()
            assert app.active_task is not None
            await app.active_task
            app.update()

    asyncio.run(keyboard())
    assert app.release_scope == "" and app.need_draft().value.version == "manual"


def test_comparison_distinguishes_changes_and_unresolved_refs(assets):
    original = release(github_mods={"Example": "1", "Unknown": "1"})
    draft = ReleaseDraft.open(release(), assets)
    draft.select("example", "1", Side.CLIENT, assets)
    changes = ComparisonService(assets).describe_changes(draft.value, original)
    assert changes == ["Unresolved: github_mods: mod 'Unknown' not found", "Changed: Example (1 · BOTH → 1 · CLIENT)"]
    draft = ReleaseDraft.open(release(github_mods={}, external_mods={"Example": "1"}), assets)
    draft.select("example", "2", Side.CLIENT, assets, replace=("external_mods", "Example"))
    changes = ComparisonService(assets).describe_changes(draft.value, draft.baseline) + draft.repair_changes(assets)
    assert "Removed unresolved reference: external_mods / Example (1)" in changes
    assert "Selected replacement: Example [example] (2 · CLIENT)" in changes
    before = release(github_mods={"Example": "2"})
    after = release(github_mods={"Example": {"version": "1", "side": "CLIENT"}})
    changelog = ComparisonService(assets).generate_changelog(after, before)["Example"][0]
    assert "# Updated - Example - 2 --> 1" in changelog
    assert "Mod side changed from on both sides to client-side only." in changelog
    equivalent = ("0.0.1.0", "0.0.1")
    for tag in equivalent:
        assets.mods[0].add_version(GTNHVersion(version_tag=tag))
    for old in equivalent:
        for new in equivalent:
            before = release(github_mods={"Example": old})
            after = release(github_mods={"Example": {"version": new, "side": "CLIENT"}})
            changelog = ComparisonService(assets).generate_changelog(after, before)["Example"][0]
            assert f"# Updated - Example - {old} --> {new}" in changelog
            assert "Mod side changed from on both sides to client-side only." in changelog


@pytest.mark.parametrize(("channel", "expected"), [("daily", "2"), ("experimental", "3-pre")])
@pytest.mark.parametrize("latest", ["1", "3-pre"])
def test_local_trial_preserves_side_without_saving(assets, channel, expected, latest):
    assets.config.add_version(GTNHVersion(version_tag="3-pre"))
    assets.config.latest_version = latest
    data = release(github_mods={"Example": {"version": "1", "side": "CLIENT"}})
    service = Mock(get_release=Mock(return_value=data))
    refresh = AsyncMock()
    preview, errors = asyncio.run(UpdateService(assets, service, refresh).update_release(channel, data, update_available=False))
    assert not errors and preview.mods is not None
    assert preview.mods["example"].version_tag == "2" and preview.mods["example"].side == Side.CLIENT
    assert preview.config == expected and assets.config.latest_version == latest
    assert data.github_mods["Example"].version == "1"
    service.add_release.assert_not_called()
    refresh.assert_not_called()
    service.delete_release.assert_not_called()


@pytest.mark.parametrize("choice", [True, False, None])
def test_trial_uses_the_release_saved_in_the_dialog(workspace, monkeypatch, choice):
    app = workspace
    draft = app.need_draft()
    draft.select("example", "", Side.NONE, app.data.assets)
    draft.value.config = "2"
    monkeypatch.setattr(gui2, "askyesnocancel", lambda *args, **kwargs: choice)
    monkeypatch.setattr(app, "show_report", Mock())
    root = app.data.persistence.manifest_path.parent
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    result = asyncio.run(app.trial(DevRelease.DAILY))
    service = app.data.release_service
    assert (service.get_release("daily").mods == {}) == bool(choice)
    assert ("Saved daily" in app.log) == bool(choice)
    changed = {path for path in before if path.read_bytes() != before[path]}
    assert changed == ({root / "releases/manifests/daily.json"} if choice else set())
    if choice is None:
        assert result is None and app.draft is draft and draft.dirty
        return
    assert result == f"{'Saved daily · ' if choice else ''}daily trial result in draft"
    assert (app.need_draft().value.mods == {}) == choice
    assert app.need_draft().dirty != choice
    app.open_release("daily")

    store = app.data.asset_service.store
    fresh = store.load()
    fresh.mods[0].add_version(GTNHVersion(version_tag="3", origin=ExternalOrigin(download_url="https://example.test/mod.jar")))
    fresh.config.add_version(GTNHVersion(version_tag="3"))
    store.save(fresh)
    current = service.get_release("daily")
    current.mods = {"example": Selection(version_tag="3", side=Side.CLIENT)}
    current.config = "3"
    service.add_release(current, update=True, revision=current._revision)
    before = {path: path.read_bytes() for path in store.directory.parent.rglob("*.json")}
    assert not app.data.assets.mods[0].has_version("3")
    assert asyncio.run(app.trial(DevRelease.DAILY)) == "daily trial result in draft"
    assert app.need_draft().value.mods["example"] == Selection(version_tag="3", side=Side.CLIENT)
    assert app.need_draft().value.config == "3" and not app.need_draft().dirty
    assert {path: path.read_bytes() for path in before} == before

    draft = app.need_draft()
    draft.value.visible = False
    app.log.clear()
    monkeypatch.setattr(app, "load_releases", AsyncMock(side_effect=OSError("trial reload failed")))
    asyncio.run(app.perform("Trial daily", app.trial(DevRelease.DAILY)))
    assert service.get_release("daily").visible != choice
    assert ("Saved daily" in app.log) == choice
    assert app.log[-1] == "Trial daily failed: trial reload failed"
    if choice:
        assert app.log.index("Saved daily") < len(app.log) - 1


def test_missing_platform_file_checks_required_platforms_only():
    data = {"version_tag": "1", "origin": {"type": "curseforge", "project_id": 2, "file_id": 3}}
    assert not missing_platform_file(GTNHVersion.parse_obj(data | {"required_mirrors": ["curseforge"]}))
    assert missing_platform_file(GTNHVersion.parse_obj(data | {"required_mirrors": ["modrinth"]}))
    data["origin"].pop("file_id")
    assert missing_platform_file(GTNHVersion.parse_obj(data | {"required_mirrors": ["curseforge"]}))


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
@pytest.mark.parametrize("foreign_write", [False, True])
@pytest.mark.parametrize("reload_failed", [False, True])
def test_refresh_reports_all_blocking_and_ordinary_errors(workspace, monkeypatch, encoding, foreign_write, reload_failed):
    app = workspace
    store = app.data.asset_service.store
    fresh = store.load()
    for name, repo in (("Alpha", "Alpha"), ("Alpha: child", "Beta"), ("Gamma", "Gamma")):
        fresh.add_mod(GTNHModInfo(name=name, latest_version="", auto_update=GitHubTracking(repo=f"owner/{repo}")))
    store.save(fresh)
    app.show_catalog(store.load())
    calls = []
    stream = TextIOWrapper(BytesIO(), encoding=encoding)
    monkeypatch.setattr("daxxl.services.update_orchestrator.log", PrintLogger(stream))

    async def update(mod, release_version):
        calls.append(mod.name)
        if mod.name == "Gamma":
            if foreign_write:
                other = store.load()
                other.get_mod("Example").add_version(
                    GTNHVersion(version_tag="3", origin=ExternalOrigin(type="external", download_url="https://example.test/mod.jar"))
                )
                store.save(other)
            raise OSError("repo unavailable")
        raise RepublicationError("republished")

    service = Mock(load_assets=store.load, update_tracked_mod=update, update_versionable_from_repo=AsyncMock(return_value=False))
    if reload_failed:
        service.load_assets = Mock(side_effect=OSError("catalog locked"))
    github = Mock(get_repo=AsyncMock(return_value=Mock()), org="owner")
    orchestrator = AssetUpdateOrchestrator(github, service, fresh)
    monkeypatch.setattr(orchestrator, "_refresh_translations", AsyncMock(return_value=False))
    context = Mock(assets=fresh, asset_service=service, update_orchestrator=orchestrator)
    monkeypatch.setattr(gui2, "AppContext", lambda client: context)
    monkeypatch.setattr(gui2, "askyesno", lambda *args, **kwargs: True)
    report = Mock()
    monkeypatch.setattr(app, "show_report", report)
    before = store._revisions()
    assert asyncio.run(app.refresh("catalog")) == f"Refresh failed · {4 if reload_failed else 3} failure(s)"
    assert set(calls) == {"Alpha", "Alpha: child", "Gamma"}
    rows = report.call_args.args[1]
    assert {ref[0] for ref, message in rows if ref is not None} == {"alpha", "alpha-child", "gamma"}
    assert (("alpha-child", None), "Failed to update Alpha: child: republished") in rows
    assert sum("republished" in message for ref, message in rows) == 2
    assert any("repo unavailable" in message for ref, message in rows)
    assert any("republished" in message for message in app.log)
    if reload_failed:
        assert any("catalog locked" in message for ref, message in rows)
        app.render_draft()
        assert app.catalog_error == "catalog locked" and "Catalog not checked" in app.banner.get()
        assert app.release_table.set("example", "Reference") == "Not checked"
        asyncio.run(app.load_releases())
        assert app.catalog_error is None and app.release_table.set("example", "Reference") == "OK"
    service.save_assets.assert_not_called()
    assert (store._revisions() != before) == foreign_write
    stream.close()


@pytest.mark.parametrize("reload_failed", [False, True])
@pytest.mark.parametrize("write_failure", ["none", "partial", "conflict", "validation"])
@pytest.mark.parametrize("network_failed", [False, True])
def test_refresh_reconciles_write_and_reload_failures(workspace, monkeypatch, reload_failed, write_failure, network_failed):
    app = workspace
    store = app.data.asset_service.store
    saved = store.load()
    for name in ("Alpha", "Beta", *(("Gamma",) if network_failed else ())):
        saved.add_mod(
            GTNHModInfo(
                name=name,
                latest_version="1",
                auto_update=GitHubTracking(repo=f"owner/{name}"),
                versions=[GTNHVersion(version_tag="1", origin=ExternalOrigin(type="external", download_url=f"https://example.test/{name}.jar"))],
            )
        )
    store.save(saved)
    app.show_catalog(store.load())
    fresh = store.load()

    async def update(mod, release_version):
        if mod.name == "Gamma":
            raise OSError("Gamma network unavailable")
        mod.add_version(GTNHVersion(version_tag="2", origin=mod.versions[0].origin))
        return True

    def save():
        if write_failure == "conflict":
            other = store.load()
            other.get_mod("Example").add_version(GTNHVersion(version_tag="3", origin=other.get_mod("Example").versions[0].origin))
            store.save(other)
        elif write_failure == "validation":
            fresh.get_mod("Alpha").auto_update.repo = "https://github.com/owner/Alpha"
        store.save(fresh)

    service = Mock(load_assets=store.load, save_assets=save, update_tracked_mod=update, update_versionable_from_repo=AsyncMock(return_value=False))
    if reload_failed:
        service.load_assets = Mock(side_effect=OSError("reload refused"))
    github = Mock(get_repo=AsyncMock(return_value=Mock()), org="owner")
    orchestrator = AssetUpdateOrchestrator(github, service, fresh)
    monkeypatch.setattr(orchestrator, "_refresh_translations", AsyncMock(return_value=False))
    monkeypatch.setattr(gui2, "AppContext", lambda client: Mock(assets=fresh, asset_service=service, update_orchestrator=orchestrator))
    monkeypatch.setattr(gui2, "askyesno", lambda *args, **kwargs: True)
    report = Mock()
    monkeypatch.setattr(app, "show_report", report)
    write = catalog_store.write_history

    def refuse(path, entries):
        if write_failure == "partial" and path.name == "beta.jsonl" and any(entry["version_tag"] == "2" for entry in entries):
            raise OSError("Beta history write refused")
        return write(path, entries)

    monkeypatch.setattr(catalog_store, "write_history", refuse)
    result = asyncio.run(app.refresh("catalog"))
    disk = store.load()
    saved_alpha = write_failure in {"none", "partial"}
    saved_beta = write_failure == "none"
    assert disk.get_mod("Alpha").latest_version == ("2" if saved_alpha else "1")
    assert disk.get_mod("Beta").latest_version == ("2" if saved_beta else "1")
    assert app.data.assets.get_mod("Alpha").latest_version == ("2" if saved_alpha and not reload_failed else "1")
    assert app.data.assets.get_mod("Beta").latest_version == ("2" if saved_beta and not reload_failed else "1")
    rows = report.call_args.args[1]
    assert any("Gamma network unavailable" in text for _, text in rows) == network_failed
    assert any("Gamma network unavailable" in text for text in app.log) == network_failed
    assert any("Beta history write refused" in text for _, text in rows) == (write_failure == "partial")
    assert any("may have been saved" in text for _, text in rows) == (write_failure == "partial")
    failures = int(network_failed) + int(write_failure != "none") + int(reload_failed)
    if reload_failed:
        status = ("partially completed" if network_failed else "saved") + " · display update failed" if saved_beta else "failed"
        assert result == f"Refresh {status} · {failures} failure(s)"
        assert app.catalog_error == "reload refused" and "Catalog not checked" in app.banner.get()
        assert any("Displayed catalog values may be outdated" in text for _, text in rows)
    else:
        status = "complete" if failures == 0 else "partially completed" if saved_alpha else "failed"
        assert result == f"Refresh {status} · {failures} failure(s)"
        assert app.catalog_error is None
    alpha_link = None if reload_failed else ("alpha", "2")
    beta_link = None if reload_failed else ("beta", "2")
    assert ((alpha_link, "Alpha: 2") in rows) == (saved_beta or (saved_alpha and not reload_failed))
    assert ((beta_link, "Beta: 2") in rows) == saved_beta
    observed = write_failure in {"partial", "conflict"} and not reload_failed
    assert any("Changes observed on disk" in text for _, text in rows) == observed
    assert ((("example", "3"), "Example: 3") in rows) == (write_failure == "conflict" and not reload_failed)


@pytest.mark.parametrize(
    "error", [None, RepublicationError("Example 2: origin changed"), ConnectError("fixture offline"), BadRequest(HTTPStatus.BAD_REQUEST, "fixture bad request")]
)
@pytest.mark.parametrize("first_tag", [False, True])
def test_individual_refresh_links_saved_tags_and_errors_to_displayed_records(workspace, monkeypatch, error, first_tag):
    failed = error is not None
    app = workspace
    store = app.data.asset_service.store
    monkeypatch.setattr(asset_service, "ROOT_DIR", store.directory.parent)
    service = asset_service.AssetService(Mock(), Mock(), "owner")
    service.assets.get_mod("Example").auto_update = GitHubTracking(repo="owner/Example")
    service.assets.add_mod(GTNHModInfo(name="Example 2", latest_version="", auto_update=None))
    if first_tag:
        mod = service.assets.get_mod("Example")
        mod.versions.clear()
        mod.latest_version = ""
    service.save_assets()
    app.show_catalog(store.load())
    app.open_mod("example", "2")

    async def update(mod):
        if error is not None:
            raise error
        mod.add_version(GTNHVersion(version_tag="3", origin=ExternalOrigin(download_url="https://example.test/mod.jar")))
        return True

    monkeypatch.setattr(service, "update_tracked_mod", update)
    monkeypatch.setattr(service, "load_assets", Mock(side_effect=OSError("reload refused")))
    monkeypatch.setattr(gui2, "AppContext", lambda client: Mock(assets=service.assets, asset_service=service))
    monkeypatch.setattr(gui2, "askyesno", lambda *args, **kwargs: True)
    report = Mock()
    monkeypatch.setattr(app, "show_report", report)
    result = asyncio.run(app.refresh("mod"))
    assert result == ("Refresh failed · 2 failure(s)" if failed else "Refresh saved · display update failed · 1 failure(s)")
    assert store.load().mods_by_id()["example"].has_version("3") != failed
    assert not app.data.assets.mods_by_id()["example"].has_version("3")
    rows = report.call_args.args[1]
    assert ((None, "Example: 3") in rows) != failed
    assert not any(ref is not None and ref[1] == "3" for ref, _ in rows)
    if failed:
        assert (("example", None), str(error)) in rows
        assert not any(ref is not None and ref[0] == "example-2" for ref, _ in rows)


@pytest.mark.parametrize(("scope", "repository_missing"), [("catalog", False), ("config", False), ("catalog", True), ("config", True), ("translations", True)])
def test_refresh_reports_auxiliary_asset_availability(workspace, monkeypatch, scope, repository_missing):
    app = workspace
    store = app.data.asset_service.store
    monkeypatch.setattr(asset_service, "ROOT_DIR", store.directory.parent)
    service = asset_service.AssetService(Mock(), Mock(), "owner")
    service.assets.config.versionable_type = VersionableType.config
    service.assets.translations.name = "Translations"
    service.save_assets()
    payload = []

    async def upstream(url):
        for item in payload:
            yield item

    monkeypatch.setattr(service.gh, "getiter", upstream)
    if repository_missing:
        service.gh_client = GitHubClient(Mock(), "owner")
        monkeypatch.setattr(service.gh_client.gh, "getitem", AsyncMock(side_effect=BadRequest(HTTPStatus.NOT_FOUND, "fixture repository missing")))
    else:
        service.gh_client.get_repo = AsyncMock(return_value=AttributeDict(name="Config"))
    orchestrator = AssetUpdateOrchestrator(service.gh_client, service, service.assets)
    monkeypatch.setattr(orchestrator, "_refresh_translations", AsyncMock(return_value=False))
    monkeypatch.setattr(gui2, "AppContext", lambda client: Mock(assets=service.assets, asset_service=service, update_orchestrator=orchestrator))
    monkeypatch.setattr(gui2, "askyesno", lambda *args, **kwargs: True)
    report = Mock()
    monkeypatch.setattr(app, "show_report", report)
    reload_assets = Mock(wraps=service.load_assets)
    monkeypatch.setattr(service, "load_assets", reload_assets)
    before = store._revisions()
    result = asyncio.run(app.refresh(scope))
    rows = [text for _, text in report.call_args.args[1]]
    if repository_missing:
        names = ("Config", "Translations") if scope == "catalog" else ("Config" if scope == "config" else "Translations",)
        assert result == f"Refresh failed · {len(names)} failure(s)"
        assert report.call_args.args[0] == result
        assert all(ref is None for ref, _ in report.call_args.args[1])
        for name in names:
            assert any(f"Repo not found {name}" in text for text in rows)
            assert any(f"Repo not found {name}" in text for text in app.log)
        reload_assets.assert_called_once_with()
        assert store._revisions() == before and not app.need_draft().dirty
        return
    if scope == "catalog":
        assert result == "Refresh complete · 0 failure(s) · 1 warning(s)"
        assert "Config: 1 archived — no downloadable ZIP in fetched releases." in rows
        assert "No eligible configuration for daily or experimental: no downloadable ZIP." in rows
        assert set(store.load().config.archived_versions) == {"1", "2"}
        assert app.config_status.get().startswith("Archived")
        assert "Config: 1 archived — no downloadable ZIP in fetched releases." in app.log
    else:
        assert "1 failure(s)" in result
        assert store.load().config.archived_versions == []

    for tag in ("3-pre", "2"):
        payload[:] = [
            {
                "tag_name": tag,
                "body": "",
                "prerelease": tag.endswith("-pre"),
                "assets": [
                    {
                        "id": 3,
                        "name": "config.zip",
                        "created_at": "2026-01-01T00:00:00Z",
                        "url": "https://api.github.com/repos/owner/Config/releases/assets/3",
                        "browser_download_url": f"https://github.com/owner/Config/releases/download/{tag}/config.zip",
                    }
                ],
            }
        ]
        result = asyncio.run(app.refresh(scope))
        rows = [text for _, text in report.call_args.args[1]]
        if tag.endswith("-pre"):
            assert "1 warning(s)" in result
            assert "No eligible configuration for daily: only prerelease ZIPs available." in rows
        else:
            assert result == "Refresh complete · 0 failure(s)"
            assert "Config: 2 available again." in rows
        assert store.load().config.latest_version == tag
        assert app.need_draft().value.config == "1" and not app.need_draft().dirty
        assert app.config_status.get().startswith("Archived")
    files = payload[0]["assets"]
    assert isinstance(files, list)
    asset = files[0]
    asset["id"] = 4
    asset["url"] = "https://api.github.com/repos/owner/Config/releases/assets/4"
    assert asyncio.run(app.refresh(scope)) == "Refresh complete · 0 failure(s)"
    rows = [text for _, text in report.call_args.args[1]]
    changed = next(text for text in rows if "Config: 2 ZIP reference changed" in text)
    assert "/assets/3" in changed and "/assets/4" in changed and changed in app.log
    assert asyncio.run(app.refresh(scope)) == "Refresh complete · 0 failure(s)"
    assert app.config_status.get().startswith("Archived")
    app.config_picker.set("2")
    app.set_config(None)
    assert app.config_status.get() == ""


def test_busy_workspace_explains_blocked_commands_and_allows_comparison():
    async def run():
        host = Mock(active_task=None, closing=False, mutating=[Mock()], log=[])
        host.note = Mock(side_effect=lambda *args, **kwargs: GUI2.note(host, *args, **kwargs))
        host.perform = lambda *args, **kwargs: GUI2.perform(host, *args, **kwargs)
        host.update_actions = lambda: GUI2.update_actions(host)
        finish, compared = asyncio.Event(), asyncio.Event()

        async def refresh():
            await finish.wait()

        GUI2.start(host, "Refresh", refresh)
        active = host.active_task
        save = AsyncMock()
        GUI2.start(host, "Save release", save)
        assert "Refresh is running" in host.note.call_args.args[0]

        async def compare():
            compared.set()
            return "Compared"

        GUI2.start(host, "Compare", compare, exclusive=False)
        await compared.wait()
        assert host.active_task is active
        host.status.set.assert_called_with("Refresh…")
        assert "Compared" in host.log
        host.mutating[0].state.assert_called_once_with(["disabled"])
        save.assert_not_called()
        finish.set()
        await active
        assert host.active_task is None
        host.mutating[0].state.assert_called_with(["!disabled"])

    asyncio.run(run())


@pytest.mark.parametrize("selected", [[], ["modrinth"], ["curseforge", "modrinth"]])
def test_catalog_settings_save_known_mirror_choices(workspace, monkeypatch, selected):
    app = workspace
    mod = app.data.assets.get_mod("Example")
    mod.expected_mirror_platforms = ["curseforge"]
    store = app.data.asset_service.store
    store.save(app.data.assets)
    app.open_mod("example")
    error = Mock()
    monkeypatch.setattr(gui2, "showerror", error)
    checked = []

    def fill():
        dialog = next(child for child in app.winfo_children() if isinstance(child, gui2.Form))
        assert dialog.checks["Expect a mirror on CurseForge"].get()
        assert not dialog.checks["Expect a mirror on Modrinth"].get()
        for platform, label in gui2.PLATFORMS.items():
            dialog.checks[f"Expect a mirror on {label}"].set(platform in selected)
        field = "Tracked GitHub owner/repo (optional)"
        dialog.values["Default side"].set("CLIENT")
        dialog.values[field].set("https://github.com/owner/Example")
        dialog.ok()
        assert dialog.winfo_exists() and dialog.result is None
        assert dialog.initial_focus is dialog.inputs[field]
        assert dialog.values["Default side"].get() == "CLIENT"
        assert {key for key, label in gui2.PLATFORMS.items() if dialog.checks[f"Expect a mirror on {label}"].get()} == set(selected)
        dialog.values[field].set("owner/Example")
        checked.append(True)
        dialog.ok()

    app.after(100, fill)
    timeout = app.after(3000, lambda: [child.destroy() for child in app.winfo_children() if isinstance(child, gui2.Form)])
    asyncio.run(app.mod_settings())
    app.after_cancel(timeout)
    saved = store.load().get_mod("Example")
    assert checked and error.call_count == 1
    assert saved.expected_mirror_platforms == selected and saved.side == Side.CLIENT
    assert saved.auto_update is not None and saved.auto_update.repo == "owner/Example"
    assert mod.expected_mirror_platforms == ["curseforge"]


@pytest.mark.parametrize("source_kind", ["GitHub repository", "Manual"])
def test_add_catalog_record_keeps_invalid_identity_input(workspace, monkeypatch, source_kind):
    app = workspace
    calls = []

    async def add(repo):
        calls.append(repo)
        mod = GTNHModInfo(name="Added", latest_version="", auto_update=GitHubTracking(repo=repo))
        app.data.assets.add_mod(mod)
        return mod

    monkeypatch.setattr(app.data.asset_service, "add_github_mod", add)

    def version(mod):
        mod.add_version(GTNHVersion(version_tag="1", origin=ExternalOrigin(download_url="https://example.test/added.jar")))
        return "1"

    manual = Mock(side_effect=version)
    monkeypatch.setattr(app, "manual_version", manual)
    service = asset_service.AssetService.__new__(asset_service.AssetService)
    service.store, service.assets = app.data.asset_service.store, app.data.assets
    monkeypatch.setattr(app.data.asset_service, "add_mod", service.add_mod)
    error = Mock()
    monkeypatch.setattr(gui2, "showerror", error)
    checked = []

    def fill():
        dialog = next(child for child in app.winfo_children() if isinstance(child, gui2.Form))
        source = dialog.inputs["Source"]
        source.event_generate("<MouseWheel>", delta=-120)
        dialog.update()
        assert dialog.values["Source"].get() == "GitHub repository"
        source.focus_force()
        source.event_generate("<Down>")
        dialog.update()
        listing = f"{app.tk.call('ttk::combobox::PopdownWindow', source)}.f.l"
        app.tk.call("event", "generate", listing, "<Down>")
        app.tk.call("event", "generate", listing, "<Return>")
        dialog.update()
        assert dialog.values["Source"].get() == "Manual"
        dialog.values["Source"].set(source_kind)
        invalid = ("", "https://github.com/owner/Added") if source_kind == "GitHub repository" else ("", "Example", "example", "EXAMPLE!", "!!!", "CON")
        for value in invalid:
            dialog.values["Name or owner/repo"].set(value)
            dialog.ok()
            assert dialog.winfo_exists() and dialog.result is None
            assert dialog.values["Name or owner/repo"].get() == value and not calls
            assert dialog.values["Source"].get() == source_kind
            manual.assert_not_called()
            assert "Name or owner/repo" in error.call_args.args[1] or "Invalid catalog ID" in error.call_args.args[1]
        dialog.values["Name or owner/repo"].set("owner/Added" if source_kind == "GitHub repository" else "Added")
        checked.append(True)
        dialog.ok()

    app.after(100, fill)
    timeout = app.after(3000, lambda: [child.destroy() for child in app.winfo_children() if isinstance(child, gui2.Form)])
    assert asyncio.run(app.add_mod()) == "Added Added to the catalog"
    app.after_cancel(timeout)
    assert checked and error.call_count == (2 if source_kind == "GitHub repository" else 6)
    if source_kind == "GitHub repository":
        assert calls == ["owner/Added"]
        manual.assert_not_called()
    else:
        assert not calls and manual.call_count == 1
        assert service.store.load().get_mod("Added").name == "Added"


def test_catalog_and_release_tabs_show_separate_data(assets, monkeypatch):
    try:
        app = GUI2()
    except TclError:
        pytest.skip()
    app.withdraw()
    try:
        for callback in app.tk.splitlist(app.tk.call("after", "info")):
            app.after_cancel(callback)
        assets.add_mod(GTNHModInfo(name="Catalog only", side=Side.NONE, latest_version="1", versions=[GTNHVersion(version_tag="1")]))
        app.context = Mock(assets=assets)
        app.releases = {"2.9.1": release("2.9.1")}
        app.release_choices()
        app.render_catalog()
        assert set(app.catalog.get_children()) == {"example", "catalog-only"}
        assert app.manifest_list.get_children() == ("2.9.1",)
        assert not app.release_table.get_children()
        assert all(app.release_commands[name].instate(["disabled"]) for name in ("Save", "Discard Changes", "View Changes", "Add mod"))
        assert app.previous_picker.instate(["disabled"]) and app.config_picker.instate(["disabled"])
        assert app.inspect_button.instate(["disabled"])
        assert "Open or create" in app.draft_hint.cget("text")
        for name in ("Save", "Discard Changes", "View Changes"):
            assert app.release_commands[name].master.master is app.draft_panel

        app.open_release("2.9.1")
        assert set(app.catalog.get_children()) == {"example", "catalog-only"}
        assert app.release_table.get_children() == ("example",)
        assert app.draft_panel.cget("text") == "Release draft · 2.9.1 · Visible"
        assert app.release_commands["Save"].instate(["disabled"])
        assert app.selection_buttons["Edit selection"].instate(["!disabled"])
        assert app.inspect_button.instate(["!disabled"])
        assert "Example · 1 · BOTH" in app.selection_hint.cget("text")
        app.deiconify()
        app.tabs.select(app.catalog_tab)
        app.update()
        app.catalog.selection_set("example")
        assert app.catalog.heading("Mod", "text") == "Mod ↑"

        def sort_by_keyboard(index):
            app.sort_picker.focus_force()
            app.update()
            app.sort_picker.event_generate("<Down>")
            app.update()
            listing = f"{app.tk.call('ttk::combobox::PopdownWindow', app.sort_picker)}.f.l"
            app.tk.call("event", "generate", listing, "<Control-Home>")
            for _ in range(index):
                app.tk.call("event", "generate", listing, "<Down>")
            app.tk.call("event", "generate", listing, "<Return>")
            app.update()
            assert app.catalog.selection() == ("example",)
            assert not app.need_draft().dirty

        sort_by_keyboard(2)
        assert app.catalog.get_children() == ("example", "catalog-only")
        assert app.sort_picker.get() == "Sort: Default side ↑"
        assert app.catalog.heading("Default side", "text") == "Default side ↑"
        assert app.catalog.heading("Mod", "text") == "Mod"
        sort_by_keyboard(3)
        assert app.catalog.get_children() == ("catalog-only", "example")
        assert app.catalog.heading("Default side", "text") == "Default side ↓"
        app.tk.call(app.catalog.heading("Mod", "command"))
        assert app.catalog.get_children() == ("catalog-only", "example")
        assert app.sort_picker.get() == "Sort: Mod ↑"
        sort_by_keyboard(1)
        assert app.catalog.get_children() == ("example", "catalog-only")
        assert app.sort_picker.get() == "Sort: Mod ↓"
        app.withdraw()
        app.release_query.set("absent")
        assert all(button.instate(["disabled"]) for button in app.selection_buttons.values())
        assert app.inspect_button.instate(["disabled"])
        assert "Select a mod" in app.selection_hint.cget("text")
        app.release_query.set("")
        app.inspect_selection()
        assert app.catalog_version.get() == "1"
        app.query.set("absent")
        assert "0 of 2 catalog records" in app.catalog_count.get()
        app.clear_catalog_filters()
        assert len(app.catalog.get_children()) == 2
        assets.add_mod(GTNHModInfo(name="Empty", latest_version=""))
        app.render_catalog()
        assert app.catalog.exists("empty")
        for side in ("", "CLIENT"):
            form = Mock(side_effect=[Mock(result={"Mod": "Catalog only"}), Mock(result={"Tag": "1", "Side for this release": side})])
            monkeypatch.setattr(gui2, "Form", form)
            app.release_query.set("Example")
            if not side:
                with pytest.raises(ValueError, match="explicit side"):
                    asyncio.run(app.add_to_release())
                assert not app.need_draft().dirty
            else:
                asyncio.run(app.add_to_release())
                assert app.need_draft().dirty
                assert app.release_table.selection() == ("catalog-only",)
                selections = app.need_draft().value.mods
                assert selections is not None and selections["catalog-only"].side == Side.CLIENT
                assert app.release_commands["Save"].instate(["!disabled"])
                assert app.release_actions.entrycget("Changelog", "state") == "disabled"
                assert app.release_commands["Add mod"].instate(["disabled"])
                assert "no versions yet" in app.draft_hint.cget("text")
            assert form.call_args_list[0].args[2]["Mod"] == ("Catalog only",)
            assert "NONE" not in form.call_args_list[1].args[2]["Side for this release"]

        async def browse_while_busy():
            app.active_task = asyncio.current_task()
            app.update_actions()
            app.release_table.selection_set("catalog-only")
            app.release_action_state()
            assert "Catalog only · 1 · CLIENT" in app.selection_hint.cget("text")
            assert app.inspect_button.instate(["!disabled"])
            assert all(button.instate(["disabled"]) for button in app.selection_buttons.values())
            assert app.release_commands["Save"].instate(["disabled"])
            app.active_task = None
            app.update_actions()
            assert app.release_commands["Save"].instate(["!disabled"])
            app.release_table.selection_remove(*app.release_table.selection())
            app.release_action_state()
            assert all(button.instate(["disabled"]) for button in app.selection_buttons.values())

        asyncio.run(browse_while_busy())
        app.releases["broken"] = release("broken", github_mods={"Example": "1", "Missing": "1", "Catalog only": {"version": "1", "side": "CLIENT"}})
        app.open_release("broken")
        app.release_table.selection_set("!github_mods:Missing")
        app.release_action_state()
        assert app.selection_buttons["Edit selection"].instate(["disabled"])
        app.need_draft().select("catalog-only", "", Side.NONE, assets)
        app.render_draft()
        app.release_table.selection_set("!github_mods:Missing")
        app.release_action_state()
        assert app.selection_buttons["Edit selection"].instate(["!disabled"])
        form = Mock(side_effect=[Mock(result={"Mod": "Catalog only"}), Mock(result=None)])
        monkeypatch.setattr(gui2, "Form", form)
        assert asyncio.run(app.edit_selection()) is None
        assert form.call_args_list[0].args[2]["Mod"] == ("", "Catalog only")
        assert app.catalog.exists("empty")
    finally:
        app.destroy()


@pytest.mark.parametrize("font_size", [16, 20])
def test_release_commands_remain_visible_at_minimum_window_size(assets, font_size, monkeypatch):
    try:
        app = GUI2()
    except TclError:
        pytest.skip()
    try:
        app.geometry("860x600")
        app.tabs.select(app.release_tab)
        for callback in app.tk.splitlist(app.tk.call("after", "info")):
            app.after_cancel(callback)
        app.update()

        labels = {"Save", "Discard Changes", "New from…", "Pack Rules"}
        visible = {button.cget("text") for button in app.mutating if isinstance(button, ttk.Button) and button.winfo_ismapped()}
        assert labels <= visible
        assert app.release_table.winfo_ismapped()
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            nametofont(name).configure(size=font_size)
        config_tag, mod_tag = "2.10.0-nightly-2026-12-19-03", "rv3-beta-1109-GTNH"
        assets.config.add_version(GTNHVersion(version_tag=config_tag))
        inspected = GTNHVersion(
            version_tag=mod_tag,
            origin=GitHubOrigin(repo="owner/repo", asset_id=42),
            sha256="a" * 64,
            external_mirror=gui2.ExternalMirror(url="https://mirror.test/example.jar"),
        )
        set_mirror(inspected, "curseforge", "7", "9", "example.jar")
        assets.mods[0].add_version(inspected)
        app.context = Mock(assets=assets)
        app.releases = {"A": release("A", config=config_tag, github_mods={"Example": "1", "Missing": "1"}, last_version="B"), "B": release("B")}
        app.open_release("A")
        app.update()
        app.release_table.selection_set("!github_mods:Missing")
        app.release_action_state()
        assert app.selection_buttons["Remove"].instate(["!disabled"])
        assert app.inspect_button.instate(["disabled"])
        assert "Unresolved" in app.selection_hint.cget("text")
        app.release_table.selection_set("example")
        app.release_action_state()
        compare = next(widget for widget in app.compare_picker.master.winfo_children() if isinstance(widget, ttk.Button) and widget.cget("text") == "Compare")
        assert compare.winfo_ismapped() and compare.winfo_width() >= compare.winfo_reqwidth()
        assert app.previous_picker.winfo_width() >= 180
        assert app.config_picker.get() == config_tag and app.config_picker.xview() == (0.0, 1.0)

        release_canvas = next(widget for widget in app.release_tab.winfo_children() if isinstance(widget, Canvas))
        app.release_search.focus_force()
        app.update()
        before = app.need_draft().value.copy(deep=True)
        for control in (app.previous_picker, app.config_picker):
            release_canvas.yview_moveto(0)
            control.event_generate("<MouseWheel>", delta=-120)
            app.update()
            assert release_canvas.yview()[0] > 0
            assert app.need_draft().value == before and not app.need_draft().dirty
            assert app.focus_get() is app.release_search
        release_canvas.yview_moveto(0)
        release_canvas.event_generate("<MouseWheel>", delta=-120)
        app.update()
        assert release_canvas.yview()[0] > 0
        if app.tk.call("tk", "windowingsystem") == "win32":
            step = release_canvas.yview()
            release_canvas.yview_moveto(0)
            for delta in (-60, 60, -119):
                app.config_picker.event_generate("<MouseWheel>", delta=delta)
                app.update()
                assert release_canvas.yview()[0] == 0
            app.config_picker.event_generate("<MouseWheel>", delta=-1)
            app.update()
            assert release_canvas.yview() == step
            assert app.need_draft().value == before
        if app.tk.call("tk", "windowingsystem") == "x11":
            app.previous_picker.event_generate("<Button-4>")
            app.previous_picker.event_generate("<Button-5>")
            app.update()
            assert app.need_draft().value == before
        app.previous_picker.focus_force()
        app.update()
        app.previous_picker.event_generate("<Down>")
        app.update()
        previous_list = f"{app.tk.call('ttk::combobox::PopdownWindow', app.previous_picker)}.f.l"
        app.tk.call("event", "generate", previous_list, "<Up>")
        app.tk.call("event", "generate", previous_list, "<Return>")
        app.update()
        assert app.need_draft().value.last_version is None
        app.open_release("A")
        app.config_picker.configure(values=tuple(str(index) for index in range(30)), height=5)
        app.config_picker.set("0")
        app.tk.call("ttk::combobox::Post", app.config_picker)
        app.update()
        popdown = app.tk.call("ttk::combobox::PopdownWindow", app.config_picker)
        listing = f"{popdown}.f.l"
        app.tk.call("event", "generate", listing, "<MouseWheel>", "-delta", -120)
        app.update()
        assert float(app.tk.call(listing, "yview")[0]) > 0
        app.tk.call("ttk::combobox::Unpost", app.config_picker)
        app.render_draft()
        extra_rows = [app.release_table.insert("", "end", values=(str(index), "", "", "")) for index in range(30)]
        app.update()
        position = release_canvas.yview()
        app.release_table.event_generate("<MouseWheel>", delta=-120)
        app.update()
        assert app.release_table.yview()[0] > 0 and release_canvas.yview() == position
        app.release_table.delete(*extra_rows)

        def commands_fit():
            for control in (*app.mutating, app.open_output_button, app.outputs_folder_button):
                if isinstance(control, (ttk.Button, ttk.Menubutton, ttk.Checkbutton)) and control.winfo_viewable():
                    assert control.winfo_width() >= control.winfo_reqwidth(), control.cget("text")
                    assert control.winfo_x() + control.winfo_width() <= control.master.winfo_width(), control.cget("text")

        commands_fit()
        for channel in DevRelease:
            app.releases[channel.value] = release(channel.value)
            app.releases[f"previous_{channel.value}"] = release(f"previous_{channel.value}")
            app.open_release(channel.value)
            app.update()
            commands_fit()
            assert app.release_commands[f"Trial {channel.value}"].winfo_ismapped()
            other = "experimental" if channel == DevRelease.DAILY else "daily"
            assert not app.release_commands[f"Trial {other}"].winfo_ismapped()
            assert not app.release_commands["New from…"].winfo_ismapped()
            assert app.fixed_previous.winfo_ismapped() and app.fixed_previous.winfo_width() >= app.fixed_previous.winfo_reqwidth()
            link = app.channel_links[channel.value]
            assert link.winfo_width() >= link.winfo_reqwidth()
        app.open_release("A")
        app.update()
        panel = app.release_table.master.master
        assert panel is not None
        heading = next(widget for widget in panel.winfo_children() if isinstance(widget, ttk.Label))
        assert "1 unresolved" in app.selection_heading.get()
        assert heading.winfo_width() >= heading.winfo_reqwidth()
        app.render_catalog()
        app.tabs.select(app.catalog_tab)
        app.update()
        app.open_mod("example", mod_tag)
        app.update()
        commands_fit()
        assert app.sort_picker.winfo_width() >= app.sort_picker.winfo_reqwidth()
        assert app.sort_picker.winfo_x() + app.sort_picker.winfo_width() <= app.sort_picker.master.winfo_width()
        assert app.inspector.full_tag.cget("text") == mod_tag
        assert app.inspector.full_tag.winfo_width() >= app.inspector.full_tag.winfo_reqwidth()
        assert app.inspector.full_tag.winfo_height() >= app.inspector.full_tag.winfo_reqheight()
        assert app.inspector.overview.master.winfo_height() >= 120
        app.catalog_search.focus_force()
        app.update()
        app.catalog_search.event_generate("<Down>")
        app.update()
        row = app.catalog.bbox(app.catalog.focus())
        assert row
        y = app.catalog.winfo_rooty() + row[1]
        assert app.catalog_tab.winfo_rooty() <= y
        assert y + row[3] <= app.catalog_tab.winfo_rooty() + app.catalog_tab.winfo_height()
        mirrors = app.inspector.mirror.master
        canvas = mirrors.master
        assert isinstance(canvas, Canvas)
        page = canvas.master
        assert page is not None and isinstance(page.master, ttk.Notebook)
        page.master.select(page)
        radios = mirrors.winfo_children()[0].winfo_children()
        external = next(widget for widget in radios if widget.cget("value") == "external")
        external.focus_force()
        app.update()
        assert external.winfo_ismapped() and external.winfo_width() >= external.winfo_reqwidth()
        assert external.winfo_rootx() + external.winfo_width() <= canvas.winfo_rootx() + canvas.winfo_width()
        app.inspector.platform.set("external")
        app.inspector.show_mirror()
        app.inspector.section(app.inspector.mirror, "External mirror", [("Observed SHA-256", "a" * 64)])
        app.update()
        fields = [widget for card in app.inspector.mirror.winfo_children() for widget in card.winfo_children() if isinstance(widget, ttk.Entry)]
        assert fields and all(field.winfo_width() >= 180 for field in fields)
        filler = ttk.Label(mirrors, text="\n" * 30)
        filler.pack()
        app.update()
        canvas.yview_moveto(0)
        catalog_canvas = next(widget for widget in app.catalog_tab.winfo_children() if isinstance(widget, Canvas))
        position = catalog_canvas.yview()
        fields[-1].event_generate("<MouseWheel>", delta=-120)
        app.update()
        assert canvas.yview()[0] > 0 and catalog_canvas.yview() == position
        filler.destroy()

        def reach_command(button):
            app.catalog_version.focus_force()
            app.update()
            for _ in range(100):
                focused = app.focus_get()
                if focused is button:
                    break
                assert focused is not None
                focused.event_generate("<Tab>")
                app.update()
            else:
                raise AssertionError(f"Keyboard cannot reach {button.cget('text')}")
            top = button.winfo_rooty()
            assert app.catalog_tab.winfo_rooty() <= top
            assert top + button.winfo_height() <= app.catalog_tab.winfo_rooty() + app.catalog_tab.winfo_height()
            owner = button.master
            while owner is not None and not isinstance(owner, Canvas):
                owner = owner.master
            assert isinstance(owner, Canvas)
            assert owner.winfo_rooty() <= top
            assert top + button.winfo_height() <= owner.winfo_rooty() + owner.winfo_height()
            commands_fit()
            with monkeypatch.context() as patch:
                start = Mock()
                patch.setattr(app, "start", start)
                button.event_generate("<KeyPress-space>")
                button.event_generate("<KeyRelease-space>")
                app.update()
                start.assert_called_once()
                assert start.call_args.args[0] == button.cget("text")

        origin_content = app.inspector.origin.master
        assert origin_content is not None
        origin_canvas = origin_content.master
        assert isinstance(origin_canvas, Canvas)
        origin_page = origin_canvas.master
        assert origin_page is not None
        page.master.select(origin_page)
        app.update()
        reach_command(app.origin_metadata)
        reach_command(app.origin_republication)
        page.master.select(page)
        for platform in ("curseforge", "modrinth", "external"):
            app.inspector.platform.set(platform)
            app.inspector.show_mirror()
            app.update()
            reach_command(app.mirror_buttons["set"])
            if platform != "modrinth":
                reach_command(app.mirror_buttons["read"])
                reach_command(app.mirror_buttons["remove"])
            if platform == "curseforge":
                reach_command(app.mirror_buttons["approve"])
                reach_command(app.mirror_buttons["reset"])
        app.tabs.select(app.release_tab)
        app.update()
        save = next(button for button in app.mutating if isinstance(button, ttk.Button) and button.cget("text") == "Save")
        save.focus_force()
        app.update()
        app.event_generate("<Control-f>")
        app.update()
        app.release_search.event_generate("<Down>")
        app.update()
        row = app.release_table.bbox(app.release_table.focus())
        assert row
        top = app.release_table.winfo_rooty() + row[1]
        assert app.release_tab.winfo_rooty() <= top
        assert top + row[3] <= app.release_tab.winfo_rooty() + app.release_tab.winfo_height()
        app.tabs.select(app.build_tab)
        app.update()
        commands_fit()
        selected = {target: flag.get() for target, flag in app.target_vars.items()}
        app.preset.event_generate("<MouseWheel>", delta=-120)
        app.update()
        assert app.preset.get() == "Stable" and {target: flag.get() for target, flag in app.target_vars.items()} == selected
        app.geometry("1600x900")
        app.tabs.select(app.catalog_tab)
        app.update()
        commands_fit()
        refresh = [button for button in app.catalog_buttons if button.cget("text").startswith("Refresh ")]
        assert len({button.winfo_y() for button in refresh}) == 1
    finally:
        app.destroy()


@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize(("key", "expected"), [("Up", "alpha"), ("Down", "zeta")])
def test_removal_keeps_keyboard_navigation_next_to_the_removed_row(assets, monkeypatch, edit, key, expected):
    try:
        app = GUI2()
    except TclError:
        pytest.skip()
    try:
        for callback in app.tk.splitlist(app.tk.call("after", "info")):
            app.after_cancel(callback)
        for name in ("Alpha", "Zeta"):
            assets.add_mod(GTNHModInfo(name=name, latest_version="1", versions=[GTNHVersion(version_tag="1")]))
        app.context = Mock(assets=assets)
        app.releases = {"A": release("A", github_mods={name: "1" for name in ("Alpha", "Example", "Zeta")})}
        app.open_release("A")
        app.tabs.select(app.release_tab)
        app.update()
        tree = app.release_table
        tree.selection_set("example")
        tree.focus("example")
        tree.focus_force()
        form = Mock(return_value=Mock(result={"Tag": "1", "Side for this release": "NONE"}))
        monkeypatch.setattr(gui2, "Form", form)
        ignored = Mock()
        app.invoke_row(tree, Mock(x=10, y=1), ignored)
        app.invoke_row(tree, Mock(x=10, y=tree.winfo_height() - 1), ignored)
        ignored.invoke.assert_not_called()

        async def queued_action():
            if edit:
                tree.event_generate("<Return>", when="tail")
            else:
                app.selection_buttons["Remove"].invoke()
            tree.event_generate("<Down>", when="tail")
            app.update()
            assert tree.selection() == ("zeta",)
            assert app.active_task is not None
            await app.active_task

        asyncio.run(queued_action())
        if edit:
            assert form.call_args.args[1] == "Draft selection · Example"
        assert not tree.selection() and not tree.exists("example")
        assert tree.exists("zeta")
        tree.event_generate(f"<{key}>")
        app.update()
        assert tree.selection() == (expected,)
        names = [f"Mod {i:03d}" for i in range(100)]
        for name in names:
            assets.add_mod(GTNHModInfo(name=name, latest_version="1", versions=[GTNHVersion(version_tag="1")]))
        app.releases["A"] = release("A", github_mods={name: "1" for name in names})
        app.open_release("A")
        tree.selection_set("mod-075")
        app.focus_table(tree)
        app.update()
        position = tree.yview()[0]
        asyncio.run(app.edit_selection() if edit else app.remove_selection())
        app.update()
        assert abs(tree.yview()[0] - position) < 0.02
        tree.event_generate(f"<{key}>")
        app.update()
        assert tree.selection() == (f"mod-{74 if key == 'Up' else 76:03d}",)
        assert tree.bbox(tree.focus())
    finally:
        app.destroy()


@pytest.mark.parametrize(("label", "expected"), [("Cancel", None), ("OK", {"URL": "example"})])
def test_form_enter_invokes_the_focused_button(label, expected):
    try:
        root = Tk()
    except TclError:
        pytest.skip()
    timed_out = []

    def press_enter():
        dialog = next(child for child in root.winfo_children() if isinstance(child, gui2.Form))
        button = next(
            widget for frame in dialog.winfo_children() for widget in frame.winfo_children() if isinstance(widget, ttk.Button) and widget.cget("text") == label
        )
        button.focus_force()
        button.event_generate("<Return>")

    def timeout():
        timed_out.append(True)
        for child in root.winfo_children():
            child.destroy()

    try:
        root.after(100, press_enter)
        timer = root.after(2000, timeout)
        dialog = gui2.Form(root, "Edit value", {"URL": "example"})
        root.after_cancel(timer)
        assert not timed_out
        assert dialog.result == expected
    finally:
        root.destroy()


@pytest.mark.parametrize("scope", gui2.PackRules.scopes)
def test_pack_rules_adds_and_removes_selected_paths(workspace, scope):
    app = workspace
    side, java = gui2.PackRules.scopes[scope]
    field = GTNHModpack.exclusion_field(side, java)
    for remove in (False, True):
        checked = []

        def edit():
            dialog = next(child for child in app.winfo_children() if isinstance(child, gui2.PackRules))
            dialog.scope.set(scope)
            dialog.show_paths()
            dialog.path.focus_force()
            for delta in (-120, 120):
                dialog.scope.event_generate("<MouseWheel>", delta=delta)
                dialog.update()
                assert dialog.scope.get() == scope
            if app.tk.call("tk", "windowingsystem") == "x11":
                for event in ("<Button-4>", "<Button-5>"):
                    dialog.scope.event_generate(event)
                    dialog.update()
                    assert dialog.scope.get() == scope
            if remove:
                row = dialog.paths.get_children()[0]
                assert dialog.paths.set(row, "Excluded path") == "config/example.cfg"
                assert not dialog.paths.selection() and dialog.remove_button.instate(["disabled"])
                dialog.paths.focus_force()
                for key in ("Down", "Up", "Home", "End", "space"):
                    dialog.paths.selection_remove(*dialog.paths.selection())
                    dialog.paths.focus("")
                    dialog.paths.event_generate(f"<{key}>")
                    dialog.update()
                    assert dialog.paths.selection() == (row,) and dialog.paths.focus() == row
                    assert dialog.remove_button.instate(["!disabled"])
            else:
                dialog.path.insert(0, "config\\example.cfg")
            current = app.data.persistence.load()
            current.releases.add("foreign-release")
            app.data.persistence.save(current)
            checked.append(True)
            dialog.choose(remove)

        app.after(100, edit)
        timer = app.after(3000, lambda: [child.destroy() for child in app.winfo_children() if isinstance(child, gui2.PackRules)])
        assert asyncio.run(app.pack_rules()) == "Pack Rules saved"
        app.after_cancel(timer)
        assert checked
        saved = app.data.persistence.load()
        assert getattr(saved, field) == ([] if remove else ["config/example.cfg"])
        assert "foreign-release" in saved.releases and not app.need_draft().dirty


@pytest.mark.parametrize("operation", ["add", "replace", "remove"])
def test_release_selection_forms_keep_invalid_values(workspace, monkeypatch, operation):
    app = workspace
    app.data.assets.add_mod(GTNHModInfo(name="Optional", side=Side.NONE, latest_version="1", versions=[GTNHVersion(version_tag="1")]))
    app.releases["broken"] = release("broken", github_mods={"Example": "missing"} if operation == "remove" else {"Missing": "1"})
    app.open_release("broken")
    app.release_table.selection_set("example" if operation == "remove" else "!github_mods:Missing")
    before = app.need_draft().value.copy(deep=True)
    errors = Mock()
    monkeypatch.setattr(gui2, "showerror", errors)
    checked = []

    def select_version():
        dialog = next(child for child in app.winfo_children() if isinstance(child, gui2.Form))
        dialog.values["Tag"].set("1")
        dialog.values["Side for this release"].set("")
        dialog.ok()
        assert dialog.winfo_exists() and dialog.result is None
        assert dialog.values["Tag"].get() == "1"
        assert dialog.initial_focus is dialog.inputs["Side for this release"]
        dialog.values["Side for this release"].set("CLIENT")
        dialog.values["Tag"].set("")
        dialog.ok()
        assert dialog.winfo_exists() and dialog.result is None
        assert dialog.values["Side for this release"].get() == "CLIENT"
        assert dialog.initial_focus is dialog.inputs["Tag"]
        assert app.need_draft().value == before
        if operation == "remove":
            dialog.values["Side for this release"].set("NONE")
        else:
            dialog.values["Tag"].set("1")
        checked.append("version")
        dialog.ok()

    def select_mod():
        dialog = next(child for child in app.winfo_children() if isinstance(child, gui2.Form))
        dialog.values["Mod"].set("")
        dialog.ok()
        assert dialog.winfo_exists() and dialog.result is None
        assert dialog.initial_focus is dialog.inputs["Mod"]
        assert app.need_draft().value == before
        dialog.values["Mod"].set("Optional")
        checked.append("mod")
        app.after(100, select_version)
        dialog.ok()

    app.after(100, select_version if operation == "remove" else select_mod)
    timer = app.after(3000, lambda: [child.destroy() for child in app.winfo_children() if isinstance(child, gui2.Form)])
    result = asyncio.run(app.add_to_release() if operation == "add" else app.edit_selection())
    app.after_cancel(timer)
    assert result is not None and checked == (["version"] if operation == "remove" else ["mod", "version"])
    assert errors.call_count == (2 if operation == "remove" else 3)
    selected, missing = app.selections()
    if operation == "remove":
        assert not selected and not missing
    else:
        assert selected["optional"][1].version == "1" and selected["optional"][1].side == Side.CLIENT
        assert bool(missing) == (operation == "add")
    assert app.need_draft().dirty


def test_manual_version_keeps_fields_after_invalid_id(assets, monkeypatch):
    try:
        app = GUI2()
    except TclError:
        pytest.skip()
    for callback in app.tk.splitlist(app.tk.call("after", "info")):
        app.after_cancel(callback)
    error = Mock()
    monkeypatch.setattr(gui2, "showerror", error)
    checked = []

    def fill_origin():
        dialog = next(child for child in app.winfo_children() if isinstance(child, gui2.Form))
        dialog.values["Owner/repo"].set("owner/repo")
        dialog.values["Asset ID"].set("invalid")
        dialog.ok()
        assert dialog.winfo_exists() and dialog.result is None
        assert dialog.values["Owner/repo"].get() == "owner/repo"
        assert dialog.values["Asset ID"].get() == "invalid"
        assert dialog.initial_focus is dialog.inputs["Asset ID"]
        checked.append(True)
        dialog.values["Asset ID"].set("42")
        dialog.ok()

    def fill_version():
        dialog = next(child for child in app.winfo_children() if isinstance(child, gui2.Form))
        dialog.values["Tag"].set("3")
        dialog.values["JAR filename"].set("example.jar")
        dialog.values["Origin"].set("GitHub")
        dialog.ok()
        app.after(100, fill_origin)

    try:
        app.after(100, fill_version)
        timeout = app.after(3000, app.destroy)
        assert app.manual_version(assets.mods[0]) == "3"
        app.after_cancel(timeout)
        assert checked and error.call_count == 1
        version = assets.mods[0].get_version("3")
        assert version.filename == "example.jar" and version.origin.asset_id == 42
    finally:
        app.destroy()


@pytest.mark.parametrize("workflow", ["curseforge", "modrinth", "external", "legacy external", "legacy external removal", "approval", "unverified approval"])
def test_mirror_forms_keep_invalid_values_until_corrected(workspace, monkeypatch, workflow):
    app = workspace
    store = app.data.asset_service.store
    fresh = store.load()
    version = fresh.mods[0].get_version("2")
    assert version is not None
    version.origin = ExternalOrigin(type="external", download_url="https://example.test/mod.jar")
    version.sha256 = None if workflow == "unverified approval" else "a" * 64
    version.external_mirror = gui2.ExternalMirror(url="https://mirror.test/old.jar")
    for platform in ("curseforge", "modrinth"):
        set_mirror(version, platform, "7", "9", "example.jar")
        getattr(version.platform_files, platform).digests = {"sha256": "b" * 64}
    store.save(fresh)
    external = "external" in workflow
    if workflow.startswith("legacy"):
        history = store.paths("example")[1]
        rows = read_history(history)
        next(row for row in rows if row["version_tag"] == "2")["external_mirror"]["url"] = "https://mirror.test:99999/old.jar"
        write_history(history, rows)
    app.show_catalog(store.load())
    app.open_mod("example", "2")
    app.inspector.platform.set("external" if external else workflow if workflow in {"curseforge", "modrinth"} else "curseforge")
    app.inspector.show_mirror()
    if workflow.startswith("legacy"):
        assert "Invalid external mirror URL" in app.inspector.summary.cget("text")
        assert app.mirror_buttons["read"].cget("text") == "Verify SHA-256"
        assert app.mirror_buttons["read"].instate(["disabled"])
    error = Mock()
    monkeypatch.setattr(gui2, "showerror", error)
    monkeypatch.setattr(gui2, "askyesno", lambda *args, **kwargs: True)
    verify = AsyncMock(return_value=True)
    app.data.downloader.artifacts.verify_reference = verify
    before = store._revisions()
    checked = []
    if workflow == "unverified approval":
        assert app.mirror_buttons["approve"].instate(["disabled"])
        assert "SHA-256" in app.inspector.mirror_hint.cget("text")
        with pytest.raises(ValueError, match="Save a release including Example 2"):
            asyncio.run(app.verify_file("curseforge", action="Verify and approve a difference"))
        verify.assert_not_called()
        assert store._revisions() == before
        return

    def fill():
        dialog = next(child for child in app.winfo_children() if isinstance(child, gui2.Form))
        if workflow in {"curseforge", "modrinth"}:
            invalid = [{"Project ID": "7", "File or version ID": "bad" if workflow == "curseforge" else ""}]
            if workflow == "curseforge":
                invalid.append({"File or version ID": "0"})
            else:
                invalid.append({"File or version ID": "new-version", "Modrinth filename": ""})
            valid = {"File or version ID": "10", **({"Modrinth filename": "new.jar"} if workflow == "modrinth" else {})}
        elif external:
            field = "Direct HTTPS URL (empty to remove)"
            if workflow.startswith("legacy"):
                assert dialog.values[field].get() == "https://mirror.test:99999/old.jar"
            invalid = [{field: "https://mirror.test:bad/new.jar"}, {field: "https://bad host/new.jar"}]
            valid = {field: "https://mirror.test/fixed.jar" if workflow == "legacy external" else ""}
        else:
            assert set(dialog.values) == {"Approval reason"}
            assert dialog.title() == "Approve difference · CurseForge · Example 2"
            invalid = [{"Approval reason": "  "}]
            valid = {"Approval reason": "Reviewed file"}
        for values in invalid:
            for name, value in values.items():
                dialog.values[name].set(value)
            entered = {name: var.get() for name, var in dialog.values.items()}
            dialog.ok()
            assert dialog.winfo_exists() and dialog.result is None
            assert {name: var.get() for name, var in dialog.values.items()} == entered
            assert store._revisions() == before
            verify.assert_not_called()
        for name, value in valid.items():
            dialog.values[name].set(value)
        checked.append(len(invalid))
        dialog.ok()

    app.after(100, fill)
    timeout = app.after(3000, lambda: [child.destroy() for child in app.winfo_children() if isinstance(child, gui2.Form)])
    action = (
        app.mirror if external or workflow in {"curseforge", "modrinth"} else lambda: app.verify_file("curseforge", action="Verify and approve a difference")
    )
    result = asyncio.run(action())
    app.after_cancel(timeout)
    assert checked and error.call_count == checked[0] and result is not None
    if "approval" in workflow:
        verify.assert_awaited_once()
        assert verify.call_args.args[2] == ("Reviewed file" if workflow == "approval" else None)
    else:
        assert store._revisions() != before
    if external:
        mirror = store.load().get_mod("Example").get_version("2").external_mirror
        assert (mirror.url if mirror else None) == ("https://mirror.test/fixed.jar" if workflow == "legacy external" else None)
    assert not app.need_draft().dirty


def test_reports_support_keyboard_navigation(workspace):
    app = workspace
    tag = "2.9.4.0-rc1-maintenance-release"
    app.show_report("Long report", [(("example", tag), f"Line {i}") for i in range(500)])
    window = next(widget for widget in app.winfo_children() if isinstance(widget, Toplevel))
    body = window.winfo_children()[0]
    text = next(widget for widget in body.winfo_children()[0].winfo_children() if isinstance(widget, Text))
    app.update()
    text.focus_force()
    app.update()
    assert text.index("insert") == "1.0"
    text.event_generate("<Down>")
    app.update()
    assert text.yview()[0] < 0.05
    keys = ("<Tab>", "<Shift-Tab>", "<ISO_Left_Tab>") if app.tk.call("tk", "windowingsystem") == "x11" else ("<Tab>", "<Shift-Tab>")
    for key in keys:
        text.focus_force()
        app.update()
        text.event_generate(key)
        app.update()
        assert window.focus_get() is not text, key
    for frame in body.winfo_children():
        for widget in frame.winfo_children():
            if isinstance(widget, ttk.Combobox):
                assert widget.winfo_width() > nametofont("TkTextFont").measure(widget.get()) + 25


@pytest.mark.parametrize("platform", ["curseforge", "modrinth", "external"])
@pytest.mark.parametrize("required", [False, True])
def test_remove_mirror_preserves_origin_and_export_requirements(workspace, monkeypatch, platform, required):
    app = workspace
    store = app.data.asset_service.store
    fresh = store.load()
    version = fresh.mods[0].get_version("2")
    assert version is not None
    version.origin = ExternalOrigin(type="external", download_url="https://example.test/mod.jar")
    for target in ("curseforge", "modrinth"):
        set_mirror(version, target, "7", "9", "example.jar")
    version.external_mirror = gui2.ExternalMirror(url="https://mirror.test/example.jar")
    export_platform = "curseforge" if platform == "external" else platform
    version.required_mirrors = [export_platform] if required else []
    store.save(fresh)
    app.show_catalog(store.load())
    app.open_mod("example", "2")
    app.inspector.platform.set(platform)
    confirm = Mock(return_value=False)
    monkeypatch.setattr(gui2, "askyesno", confirm)
    assert any(button.cget("text") == "Remove mirror…" for button in app.mutating if isinstance(button, ttk.Button))
    before = store._revisions()
    assert asyncio.run(app.remove_mirror()) is None
    assert store._revisions() == before
    if platform == "external":
        with monkeypatch.context() as patch:
            patch.setattr(gui2, "Form", Mock(return_value=Mock(result={"Direct HTTPS URL (empty to remove)": ""})))
            assert asyncio.run(app.external_mirror()) is None
        assert store._revisions() == before
    label = "External" if platform == "external" else gui2.PLATFORMS[platform]
    assert f"{label} · Example 2" in confirm.call_args.args[1] and confirm.call_args.kwargs["default"] == "no"
    confirm.return_value = True
    with monkeypatch.context() as patch:
        patch.setattr(store, "save_mod", Mock(side_effect=OSError("write refused")))
        with pytest.raises(OSError, match="write refused"):
            asyncio.run(app.remove_mirror())
    assert store._revisions() == before
    assert app.edited_version()[2] == version

    async def remove_clicked():
        app.update_actions()
        app.mirror_buttons["remove"].invoke()
        app.open_mod("example", "1")
        app.inspector.platform.set("external" if platform != "external" else "curseforge")
        app.inspector.show_mirror()
        assert app.active_task is not None
        await app.active_task

    asyncio.run(remove_clicked())
    assert "Removed mirror" in app.status.get()
    app.open_mod("example", "2")
    app.inspector.platform.set(platform)
    current = store.load().mods[0].get_version("2")
    assert current is not None
    expected = version.copy(deep=True)
    if platform == "external":
        expected.external_mirror = None
    else:
        setattr(expected.platform_files, platform, None)
    assert current == expected and app.edited_version()[2] == expected
    service = ArtifactService(Mock())
    if platform == "external":
        assert current.platform_files == version.platform_files
    elif required:
        with pytest.raises(IntegrityError, match="reference missing"):
            asyncio.run(service.export_reference(current, platform))
    else:
        assert asyncio.run(service.export_reference(current, platform)) is None
    with pytest.raises(ValueError, match="existing mirror"):
        asyncio.run(app.remove_mirror())
    native = app.data.assets.mods[0].get_version("2")
    assert native is not None
    native.origin = CurseForgeOrigin(project_id=7, file_id=9) if platform == "curseforge" else ModrinthOrigin(project_id="p", version_id="v")
    with pytest.raises(ValueError, match="not the origin"):
        asyncio.run(app.remove_mirror())
    assert store._revisions() != before
    assert not app.need_draft().dirty


def test_version_inspector_shows_fields_and_updates_on_version_change(assets, monkeypatch):
    try:
        app = GUI2()
    except TclError:
        pytest.skip()
    app.withdraw()
    try:
        mod = assets.mods[0]
        mod.add_version(
            GTNHVersion.parse_obj(
                {
                    "version_tag": "2",
                    "filename": "example.jar",
                    "origin": {"type": "github", "repo": "team/example", "asset_id": 42},
                    "external_mirror": {"url": "https://mirror.test/example.jar"},
                    "required_mirrors": ["curseforge", "modrinth"],
                    "platform_files": {
                        "curseforge": {
                            "project_id": 7,
                            "file_id": 9,
                            "approved_difference": {"sha256": "a" * 64, "reason": "Loader-specific JAR"},
                        }
                    },
                }
            )
        )
        app.context = Mock(assets=assets)
        app.render_catalog()
        inspector = app.inspector

        def fields(pane):
            return {widget.get() for card in pane.winfo_children() for widget in card.winfo_children() if isinstance(widget, ttk.Entry)}

        assert {"example.jar", "Not verified"} <= fields(inspector.overview)
        assert fields(inspector.origin) == {"team/example", "42"}
        assert {"7", "9", "Approved difference", "Loader-specific JAR"} <= fields(inspector.mirror)
        assert all(button.master is inspector.mod_actions for button in app.mod_buttons.values())
        assert all(button.master.master is app.catalog_search.master.master for button in app.catalog_buttons)
        assert app.origin_metadata.master is inspector.origin_actions
        assert app.mirror_buttons["remove"].master is inspector.mirror_actions
        assert app.mirror_buttons["remove"].instate(["!disabled"])
        assert app.mirror_buttons["approve"].instate(["disabled"])
        button_count = len(app.mutating)
        inspector.platform.set("modrinth")
        inspector.show_mirror()
        assert any(widget.cget("text") == "Required file missing" for widget in inspector.mirror.winfo_children())
        assert app.mirror_buttons["set"].instate(["!disabled"])
        assert all(app.mirror_buttons[key].instate(["disabled"]) for key in ("read", "remove", "approve", "reset"))
        assert "Set a mirror" in inspector.mirror_hint.cget("text")
        inspector.platform.set("external")
        inspector.show_mirror()
        assert {"Not checked", "https://mirror.test/example.jar"} <= fields(inspector.mirror)
        assert app.mirror_buttons["remove"].instate(["!disabled"])
        assert app.mirror_buttons["read"].instate(["disabled"])
        assert "SHA-256" in inspector.mirror_hint.cget("text")
        assert "Save a release including Example 2" in inspector.mirror_hint.cget("text")
        dialog = Mock(return_value=Mock(result=None))
        monkeypatch.setattr(gui2, "Form", dialog)
        assert asyncio.run(app.mirror()) is None
        assert "External mirror" in dialog.call_args.args[1]
        assert dialog.call_args.args[2] == {"Direct HTTPS URL (empty to remove)": "https://mirror.test/example.jar"}
        inspector.platform.set("modrinth")
        asyncio.run(app.mirror())
        assert "Modrinth" in dialog.call_args.args[1]
        assert "Platform" not in dialog.call_args.args[2]
        assert dialog.call_args.args[2]["Modrinth filename"] == "example.jar"
        inspector.platform.set("curseforge")
        dialog.return_value.result = {"Project ID": "7", "File or version ID": "9"}
        assert asyncio.run(app.mirror()) == "Mirror unchanged"
        assert "CurseForge" in dialog.call_args.args[1]
        assert "Platform" not in dialog.call_args.args[2]
        assert "Modrinth filename" not in dialog.call_args.args[2]
        assert dialog.call_args.args[2]["Project ID"] == "7"
        assert dialog.call_args.args[2]["File or version ID"] == "9"
        assert app.edited_version()[2].platform_files.curseforge.approved_difference.reason == "Loader-specific JAR"
        version = mod.get_version("2")
        assert version is not None
        verify = AsyncMock(return_value=False)
        with monkeypatch.context() as patch:
            patch.setattr(app, "start", lambda _title, action, **_kwargs: asyncio.run(action()))
            patch.setattr(app.data.downloader.artifacts, "verify_reference", verify)
            app.origin_metadata.invoke()
            assert verify.call_args.args[0].version_tag == "2" and verify.call_args.args[1] is None
            verify.return_value = True
            advice = asyncio.run(app.verify_file())
            assert advice is not None and "save a release including Example 2" in advice
            verify.return_value = False
            inspector.platform.set("curseforge")
            inspector.show_mirror()
            app.mirror_buttons["read"].invoke()
            assert verify.call_args.args[0].version_tag == "2" and verify.call_args.args[1] == "curseforge"
            inspector.platform.set("modrinth")
            inspector.show_mirror()
            verify.reset_mock()
            app.mirror_buttons["read"].invoke()
            verify.assert_not_called()

        async def browse_while_busy():
            app.active_task = asyncio.current_task()
            app.update_actions()
            for platform in ("curseforge", "modrinth", "external"):
                inspector.platform.set(platform)
                inspector.show_mirror()
                assert all(button.instate(["disabled"]) for button in app.mirror_buttons.values())
                assert "running" in inspector.mirror_hint.cget("text")
            app.active_task = None
            app.update_actions()
            assert app.mirror_buttons["remove"].instate(["!disabled"])
            assert app.mirror_buttons["read"].instate(["disabled"])

        asyncio.run(browse_while_busy())
        for origin in (CurseForgeOrigin(project_id=7, file_id=9), ModrinthOrigin(project_id="p", version_id="v", filename="example.jar")):
            with monkeypatch.context() as patch:
                patch.setattr(version, "origin", origin)
                inspector.platform.set(origin.type)
                inspector.show_mirror()
                assert all(button.instate(["disabled"]) for button in app.mirror_buttons.values())
                assert app.origin_metadata.instate(["!disabled"])
                assert "Origin panel" in inspector.mirror_hint.cget("text")
                dialog.reset_mock()
                result = asyncio.run(app.mirror())
                assert result is not None and "hosts the original JAR; see Origin" in result
                assert inspector.platform.get() == origin.type
                dialog.assert_not_called()
                with patch.context() as incomplete:
                    incomplete.setattr(origin, "project_id", None)
                    incomplete.setattr(version, "sha256", "a" * 64)
                    incomplete.setattr(mod, "_catalog_id", "saved-example-id")
                    inspector.show_mirror()
                    assert app.origin_metadata.instate(["disabled"]) and app.origin_republication.instate(["disabled"])
                    hint = inspector.origin_hint.cget("text")
                    for text in (
                        "Project ID (project_id)",
                        "Example · tag '2'",
                        "catalog/versions/saved-example-id.jsonl",
                        "version_tag '2'",
                        "close the GUI",
                        "correct origin",
                        "usage.md → Repair an incomplete origin",
                        "Origin → Read metadata",
                    ):
                        assert text in hint
        for platform, missing in (("curseforge", ("project_id", "file_id")), ("modrinth", ("project_id", "version_id", "filename"))):
            with monkeypatch.context() as patch:
                patch.setattr(version, "sha256", "a" * 64)
                patch.setattr(version, "platform_files", version.platform_files.copy(deep=True))
                set_mirror(version, platform, "7", "9", "example.jar")
                reference = getattr(version.platform_files, platform)
                for field in missing:
                    with patch.context() as incomplete:
                        incomplete.setattr(reference, field, None)
                        inspector.platform.set(platform)
                        inspector.show_mirror()
                        assert app.mirror_buttons["read"].instate(["disabled"]) and app.mirror_buttons["approve"].instate(["disabled"])
                        assert all(app.mirror_buttons[key].instate(["!disabled"]) for key in ("set", "remove", "reset"))
                        assert "Missing explicit" in inspector.mirror_hint.cget("text")
        for origin, metadata in (
            (GitHubOrigin(repo="team/example"), False),
            (GitHubOrigin(repo="team/example", download_url="https://[invalid"), False),
            (GitHubOrigin(repo="team/example", download_url="https://github.com/team/example/releases/download/2/example.jar"), True),
            (ExternalOrigin(download_url="https://example.test/mod.jar"), False),
        ):
            with monkeypatch.context() as patch:
                patch.setattr(version, "origin", origin)
                inspector.show_mirror()
                assert app.origin_metadata.instate(["!disabled"]) == metadata
                if origin.type == "external":
                    assert "no provider metadata" in inspector.origin_hint.cget("text")
                    assert "Save a release including Example 2" in inspector.origin_hint.cget("text")
                    assert "Repair an incomplete origin" not in inspector.origin_hint.cget("text")
                elif not metadata:
                    hint = inspector.origin_hint.cget("text")
                    assert "asset_id" in hint and "download_url" in hint
                    assert "catalog/versions/example.jsonl" in hint and "version_tag '2'" in hint
        save = AsyncMock()
        monkeypatch.setattr(app, "save_mod", save)
        monkeypatch.setattr(gui2, "askyesno", lambda *args, **kwargs: False)
        assert asyncio.run(app.verify_file("curseforge", action="Reset mirror verification")) is None
        save.assert_not_called()
        monkeypatch.setattr(gui2, "askyesno", lambda *args, **kwargs: True)
        assert asyncio.run(app.verify_file("curseforge", action="Reset mirror verification")) == "Reset verification for CurseForge · Example 2"
        assert save.call_args.args[0].get_version("2").platform_files.curseforge.approved_difference is None
        assert app.edited_version()[2].platform_files.curseforge.approved_difference is not None
        monkeypatch.delattr(app, "save_mod")

        app.open_mod("example", "1")
        assert not fields(inspector.origin)
        assert app.catalog_version.get() == "1"
        assert app.origin_metadata.instate(["disabled"])
        assert "recorded origin" in inspector.origin_hint.cget("text")
        app.catalog.selection_remove(*app.catalog.selection())
        app.mod_detail()
        assert inspector.selected_version is None
        assert all(button.instate(["disabled"]) for button in (*app.mod_buttons.values(), *app.mirror_buttons.values()))
        assert len(app.mutating) == button_count
        app.open_mod("example", "1")
        app.releases = {"A": release("A", github_mods={"Example": "3"})}
        app.open_release("A")
        assert app.release_table.set("example", "Reference") == "Missing tag"

        def add_version(mod):
            mod.add_version(GTNHVersion(version_tag="3"))
            return "3"

        monkeypatch.setattr(app, "manual_version", add_version)
        app.query.set("Examp")
        asyncio.run(app.add_version())
        assert app.query.get() == "Examp"
        assert app.catalog_version.get() == "3"
        assert app.edited_version()[2].version_tag == "3"
        assert app.release_table.set("example", "Reference") == "OK"
        app.open_mod("example", "missing")
        app.show_catalog(assets.copy(deep=True))
        assert app.catalog_version.get() == "missing"
        assert app.inspector.selected_version is None
        assert all(button.instate(["disabled"]) for button in app.mirror_buttons.values())
        empty = GTNHModInfo(name="Empty", latest_version="<unknown>")
        assets.add_mod(empty)
        app.render_catalog()
        app.open_mod("empty")
        assert app.catalog_version.get() == "<unknown>"
        fresh = assets.copy(deep=True)
        fresh.mods_by_id()["empty"].add_version(GTNHVersion(version_tag="1"))
        app.show_catalog(fresh)
        assert app.catalog_version.get() == "1"
        assert app.edited_version()[2].version_tag == "1"
    finally:
        app.destroy()


def test_build_uses_saved_draft_and_isolates_export_blockers(tmp_path, monkeypatch, assets):
    saved = release()
    draft = ReleaseDraft.open(saved, assets)
    host = Mock(need_draft=Mock(return_value=draft))
    draft.select("example", "2", Side.CLIENT, assets)
    with pytest.raises(ValueError, match="Save or discard"):
        GUI2.saved_draft(host)

    path = tmp_path / "client.zip"
    zip_assembler = Mock(get_archive_path=Mock(return_value=path))
    curse = AsyncMock(side_effect=CurseForgePreflightError({("example", "1"): "Reference missing"}))
    assembler = Mock(zip_assembler=zip_assembler, assemble_zip=AsyncMock(), assemble_curse=curse)
    monkeypatch.setattr("daxxl.gui.workspace.ReleaseAssemblerController", Mock(return_value=assembler))
    context = Mock(downloader=Mock(download_release=AsyncMock()))
    assert all(archive != Archive.MODRINTH for targets in PRESETS.values() for _, archive in targets)
    targets = ((Side.CLIENT_JAVA9, Archive.CURSEFORGE), (Side.CLIENT, Archive.ZIP))
    result = asyncio.run(build_targets(context, saved, targets, Mock()))
    assert result.files == [path]
    assert result.blockers == [(("example", "1"), "CurseForge · Client Java 17-26: Reference missing")]
    assert len(result.failures) == 1
    assembler.assemble_zip.assert_awaited_once_with(Side.CLIENT)


@pytest.mark.parametrize(
    "targets",
    [
        ((Side.SERVER_JAVA9, Archive.ZIP),),
        ((Side.SERVER_JAVA9, Archive.ZIP), (Side.CLIENT_JAVA9, Archive.ZIP), (Side.CLIENT_JAVA9, Archive.PRISM)),
        ((Side.CLIENT_JAVA9, Archive.ZIP), (Side.CLIENT_JAVA9, Archive.PRISM)),
        ((Side.CLIENT, Archive.PRISM), (Side.CLIENT_JAVA9, Archive.ZIP), (Side.CLIENT_JAVA9, Archive.PRISM)),
        ((Side.CLIENT_JAVA9, Archive.CURSEFORGE),),
    ],
)
def test_build_prepares_only_files_consumed_by_its_targets(tmp_path, monkeypatch, assets, jar_bytes, targets):
    monkeypatch.setattr("daxxl.assembler.downloader.CACHE_DIR", tmp_path / "cache")
    payload = jar_bytes()
    version = GTNHVersion(
        version_tag="1",
        filename="lwjgl.jar",
        sha256=hashlib.sha256(payload).hexdigest(),
        origin=ExternalOrigin(download_url="https://example.test/lwjgl.jar"),
        extra_assets=[
            ExtraAsset(filename=name, download_url=f"https://example.test/{name}")
            for name in ("lwjgl-forgePatches.jar", "lwjgl-multimc.zip", "lwjgl-curse.zip", "version.json")
        ],
    )
    mod = GTNHModInfo(name="lwjgl3ify", latest_version="1", side=Side.BOTH_JAVA9, versions=[version])
    assets.mods = [mod]
    assets.refresh_modmap()
    config = assets.config.get_version("1")
    assert config is not None
    config.filename, config.download_url = "config.zip", "https://example.test/config.zip"
    assets.translations.name = "Translations"
    assets.translations.versions = [GTNHVersion(version_tag="1", filename="locales.zip", download_url="https://example.test/locales.zip")]
    requested = []
    consumed = {"/lwjgl.jar", "/config.zip"}
    if any(side.is_server() for side, _ in targets):
        consumed.add("/lwjgl-forgePatches.jar")
    if any(side.is_client() for side, _ in targets):
        consumed.add("/locales.zip")
    if any(archive == Archive.PRISM for _, archive in targets):
        consumed.add("/lwjgl-multimc.zip")
    if any(archive == Archive.CURSEFORGE for _, archive in targets):
        consumed.add("/lwjgl-curse.zip")
    curse_zip = BytesIO()
    with ZipFile(curse_zip, "w") as archive:
        archive.writestr("manifest-additions.json", '{"minecraft":{"javaVersion":25,"patches":["patch.jar"]}}')
        archive.writestr("overrides/patch.jar", payload)

    def respond(request):
        requested.append(request.url.path)
        content = curse_zip.getvalue() if request.url.path == "/lwjgl-curse.zip" else payload
        return Response(200 if request.url.path in consumed else 404, content=content)

    prepared = []

    async def assemble_zip(side):
        assert get_asset_version_cache_location(mod, version).read_bytes() == payload
        if side.is_server():
            assert get_asset_version_cache_location(mod, version, "forgePatches.jar").read_bytes() == payload
        else:
            assert get_asset_version_cache_location(assets.translations, assets.translations.versions[0]).is_file()
        prepared.append((side, Archive.ZIP, set(requested)))

    async def assemble_prism(side):
        if side.is_java9():
            assert get_asset_version_cache_location(mod, version, "multimc.zip").read_bytes() == payload
        else:
            assert not get_asset_version_cache_location(mod, version, "multimc.zip").exists()
        prepared.append((side, Archive.PRISM, set(requested)))

    assembler = Mock(
        assemble_zip=AsyncMock(side_effect=assemble_zip),
        assemble_prism=AsyncMock(side_effect=assemble_prism),
        assemble_curse=AsyncMock(),
        zip_assembler=Mock(get_archive_path=Mock(return_value=tmp_path / "pack.zip")),
        prism_assembler=Mock(get_archive_path=Mock(return_value=tmp_path / "prism.zip")),
        curse_assembler=Mock(get_archive_path=Mock(return_value=tmp_path / "curse.zip")),
    )
    monkeypatch.setattr("daxxl.gui.workspace.ReleaseAssemblerController", Mock(return_value=assembler))

    async def run():
        async with AsyncClient(transport=MockTransport(respond)) as client:
            context = Mock(assets=assets, mod_pack=GTNHModpack(), downloader=DownloadService(client, assets))
            manifest = release("trial", github_mods={"lwjgl3ify": "1"})
            assembler.assemble_curse.side_effect = CurseAssembler(context, manifest).preflight
            return await build_targets(context, manifest, targets, Mock())

    result = asyncio.run(run())
    assert not result.failures and len(result.files) == len(targets)
    assert set(requested) == consumed and requested.count("/locales.zip") == int("/locales.zip" in consumed)
    for side, archive, files in prepared:
        if side.is_server():
            assert "/locales.zip" not in files and "/lwjgl-multimc.zip" not in files
        elif archive == Archive.ZIP:
            assert "/lwjgl-multimc.zip" not in files


@pytest.mark.parametrize("cache_accepted", [False, True])
@pytest.mark.parametrize("reload_failed", [False, True])
def test_build_results_are_reset_before_early_failures(workspace, monkeypatch, tmp_path, cache_accepted, reload_failed):
    app = workspace
    monkeypatch.setattr(gui2, "RELEASE_TECHNIC_DIR", tmp_path / "technic")
    app.build_action_state()
    assert app.cache_button.master.master is app.target_panel
    assert app.publish_button.master.master is app.solder_hint.master
    assert app.assemble_button.instate(["!disabled"])
    assert app.publish_button.instate(["disabled"])
    assert "Prepare the Technic ZIP" in app.solder_hint.cget("text")
    assert app.open_output_button.instate(["disabled"])
    for flag in app.target_vars.values():
        flag.set(False)
    assert app.assemble_button.instate(["disabled"]) and app.cache_button.instate(["!disabled"])
    assert "Choose at least one target" in app.build_hint.cget("text")
    app.select_preset()
    assert app.assemble_button.instate(["!disabled"])
    gui2.RELEASE_TECHNIC_DIR.mkdir()
    (gui2.RELEASE_TECHNIC_DIR / technic_archive_name("daily")).touch()
    app.build_action_state()
    assert app.publish_button.instate(["!disabled"])
    current = app.releases["daily"]
    app.releases["daily"] = current.copy(update={"config": "missing"})
    app.open_release("daily")
    assert all(button.instate(["disabled"]) for button in (app.cache_button, app.assemble_button, app.technic_button, app.publish_button))
    assert "config version 'missing'" in app.build_hint.cget("text")
    app.releases["daily"] = current
    previous = app.releases.pop("previous_daily")
    app.open_release("daily")
    assert app.cache_button.instate(["!disabled"]) and app.publish_button.instate(["!disabled"])
    assert app.assemble_button.instate(["disabled"]) and app.technic_button.instate(["disabled"])
    assert app.release_actions.entrycget("Changelog", "state") == "disabled"
    assert "Previous release 'previous_daily' is unavailable" in app.build_hint.cget("text")
    assert app.compare_picker.instate(["!disabled"]) and app.release_commands["Reload releases"].instate(["!disabled"])
    app.releases["previous_daily"] = previous
    app.open_release("daily")
    app.need_draft().select("example", "2", Side.CLIENT, app.data.assets)
    app.render_draft()
    assert all(button.instate(["disabled"]) for button in (app.cache_button, app.assemble_button, app.technic_button, app.publish_button))
    assert "Save or discard" in app.build_hint.cget("text")
    app.open_release("daily")
    confirm = Mock(return_value=False)
    ui_thread = threading.get_ident()

    def ask(title, message, **kwargs):
        assert threading.get_ident() == ui_thread
        assert kwargs["parent"] is app and kwargs["default"] == "no"
        return cache_accepted if title == "Use verified legacy cache" else confirm.return_value

    confirm.side_effect = ask
    monkeypatch.setattr(gui2, "askyesno", confirm)
    worker = AsyncMock(return_value=BuildResults())
    monkeypatch.setattr(gui2, "run_build", worker)
    app.data.release_service.add_release(release("manual"))
    asyncio.run(app.load_releases())
    app.open_release("manual")

    async def invoke(button):
        button.invoke()
        assert app.active_task is not None
        await app.active_task

    for button in (app.assemble_button, app.technic_button):
        assert button.instate(["!disabled"])
        asyncio.run(invoke(button))
        popups = [widget for widget in app.winfo_children() if isinstance(widget, Toplevel)]
        assert len(popups) == 1
        popup = popups[0]
        assert popup.title() == f"{button.cget('text')} failed"
        text = next(widget for frame in popup.winfo_children()[0].winfo_children() for widget in frame.winfo_children() if isinstance(widget, Text))
        assert "Select Previous release in Releases and save before assembling manual." in text.get("1.0", "end")
        popup.destroy()
    worker.assert_not_awaited()
    confirm.assert_not_called()
    asyncio.run(invoke(app.cache_button))
    worker.assert_awaited_once()
    assert worker.call_args.args[1] == ()
    confirm.assert_not_called()
    app.data.release_service.add_release(release("previous"))
    asyncio.run(app.load_releases())
    app.previous_picker.set("previous")
    app.previous_picker.event_generate("<<ComboboxSelected>>")
    assert app.assemble_button.instate(["disabled"])
    asyncio.run(app.save_draft())
    assert app.assemble_button.instate(["!disabled"])
    app.open_release("daily")
    assert any(control.cget("text") == "Technic · Java 25" for control in app.mutating if isinstance(control, ttk.Checkbutton))
    assert asyncio.run(app.build(technic=True)) is None
    assert confirm.call_args.args[1] == "Assemble daily?\n\nTechnic · Java 25"
    confirm.return_value = True

    for cache_only, technic in ((False, False), (False, True), (True, False)):
        for failures in ([], ["Target refused"]):
            files = [] if cache_only else [tmp_path / "daily.zip"]
            result = BuildResults(files=files, failures=failures, warnings=["Optional target warning"])
            with monkeypatch.context() as patch:
                patch.setattr(gui2, "run_build", AsyncMock(return_value=result))
                patch.setattr(app, "show_report", Mock())
                if reload_failed:
                    patch.setattr(app.data.asset_service, "load_assets", Mock(side_effect=OSError("catalog locked")))
                asyncio.run(app.perform("Prepare release cache" if cache_only else "Assemble selected", app.build(cache_only=cache_only, technic=technic)))
                summary = app.status.get()
                assert f"{1 + int(reload_failed)} warning(s)" in summary
                assert ("Catalog reload failed; use Reload releases" in summary) == reload_failed
                if cache_only:
                    assert summary.startswith("Cache preparation failed for daily" if failures else "Cache prepared for daily")
                else:
                    assert summary.startswith(f"daily · 1 created, {len(failures)} failed")
                    assert tmp_path / "daily.zip" in app.build_rows.values()
                assert result.warnings == ["Optional target warning"] and result.failures == failures
                if reload_failed:
                    assert app.catalog_error == "catalog locked" and app.cache_button.instate(["disabled"])
                    assert any("Catalog reload failed: catalog locked" in app.outputs.set(row, "Output / diagnostic") for row in app.outputs.get_children())
            asyncio.run(app.load_releases())
            assert app.catalog_error is None and app.cache_button.instate(["!disabled"])
    app.outputs.delete(*app.outputs.get_children())
    app.build_rows.clear()

    async def fail(*args, confirm_legacy_cache, **kwargs):
        assert threading.get_ident() != ui_thread
        assert await confirm_legacy_cache("fixture cache decision") == cache_accepted
        raise ValueError("comparison release unavailable")

    monkeypatch.setattr(gui2, "run_build", fail)
    for cache_only in (False, True):
        created = app.outputs.insert("", "end", values=("Created", "daily.zip"))
        app.build_rows[created] = tmp_path / "daily.zip"
        app.build_release = "daily"
        app.deiconify()
        app.tabs.select(app.build_tab)
        app.update()
        app.outputs.focus_force()
        for key in ("Down", "Up", "Home", "End", "space"):
            app.outputs.selection_remove(*app.outputs.selection())
            app.outputs.focus("")
            app.outputs.event_generate(f"<{key}>")
            app.update()
            rows = app.outputs.get_children()
            expected = rows[-1] if key in {"Up", "End"} else rows[0]
            assert app.outputs.selection() == (expected,) and app.outputs.focus() == expected
        assert app.open_output_button.instate(["!disabled"])
        with monkeypatch.context() as patch:
            open_path = AsyncMock()
            patch.setattr(app, "open_path", open_path)
            patch.setattr(app, "start", lambda _title, action, **_kwargs: asyncio.run(action()))
            app.open_output_button.invoke()
            open_path.assert_awaited_once_with(tmp_path)
        diagnostic = app.outputs.insert("", "end", values=("Failed", "old cache failure"), tags=("cache",))
        app.build_rows[diagnostic] = ("example", "1")
        with pytest.raises(ValueError, match="comparison release unavailable"):
            asyncio.run(app.build(cache_only=cache_only))
        assert not app.outputs.exists(diagnostic) and diagnostic not in app.build_rows
        assert app.outputs.exists(created) == cache_only
        assert (created in app.build_rows) == cache_only
    app.data.release_service.add_release(release("next"))
    asyncio.run(app.load_releases())
    app.open_release("next")
    assert app.output_heading.get() == "Last build / cache results · daily"
    assert app.outputs.get_children() and app.build_rows
    with pytest.raises(ValueError, match="comparison release unavailable"):
        asyncio.run(app.build(cache_only=True))
    assert not app.outputs.get_children() and not app.build_rows
    assert app.output_heading.get() == "Last build / cache results · next"


def test_solder_publish_requires_confirmation_and_hides_token(tmp_path, monkeypatch, assets):
    manifest = release("2.9.1")
    (tmp_path / technic_archive_name(manifest.version)).touch()
    service = AsyncMock(side_effect=ValueError("unexpected fixture-token"))
    confirm = Mock(return_value=False)
    monkeypatch.setattr(gui2, "RELEASE_TECHNIC_DIR", tmp_path)
    settings = {"pack": "gtnh", "url": "https://solder.test", "token": "fixture-token", "min_java": "", "min_memory": "", "requests_per_minute": ""}
    monkeypatch.setattr(gui2, "load_solder_config", lambda: settings)
    monkeypatch.setattr(gui2, "askyesno", confirm)
    monkeypatch.setattr(gui2, "publish_solder", service)
    draft = ReleaseDraft.open(manifest, assets)
    host = Mock(saved_draft=Mock(return_value=draft), data=Mock(assets=assets, release_service=Mock(get_release=Mock(return_value=manifest))))
    monkeypatch.setattr(gui2, "AppContext", Mock(return_value=host.data))
    monkeypatch.setattr(gui2, "TechnicAssembler", Mock(return_value=Mock(get_publication_requirements=Mock(return_value=({"mod": "1"}, {"mod": "a" * 64})))))

    assert asyncio.run(GUI2.publish(host)) is None
    service.assert_not_called()
    assert "gtnh / 2.9.1" in confirm.call_args.args[1] and "fixture-token" not in confirm.call_args.args[1]
    confirm.return_value = True
    with pytest.raises(ValueError, match=r"unexpected \[redacted\]"):
        asyncio.run(GUI2.publish(host))
    service.assert_awaited_once()
    assert service.call_args.kwargs["jar_hashes"] == {"mod": "a" * 64}
    assert not {"min_java", "min_memory", "requests_per_minute"} & service.call_args.kwargs.keys()
