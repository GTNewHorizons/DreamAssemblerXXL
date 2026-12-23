import asyncio
from threading import get_ident
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from daxxl.assembler import assembler_controller
from daxxl.defs import Side
from daxxl.exceptions import ReleaseNotFoundException
from daxxl.gui import gui
from daxxl.gui.external import external_panel
from daxxl.gui.github import github_panel
from daxxl.gui.modpack import release_list
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_modpack import GTNHModpack
from daxxl.models.gtnh_release import parse_manifest
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.mod_info import GTNHModInfo
from daxxl.release_controller import ReleaseController
from daxxl.services.catalog_store import json_text
from daxxl.services.modpack_persistence import ModpackPersistenceService
from daxxl.services.release_service import ReleaseService


@pytest.mark.parametrize("github", [True, False])
@pytest.mark.parametrize("included", [True, False])
def test_failed_catalog_delete_preserves_the_list_and_release(monkeypatch, github, included):
    module = github_panel if github else external_panel
    action = github_panel.GithubPanel.delete_repo if github else external_panel.ExternalPanel.delete_external_mod
    delete = AsyncMock(side_effect=ValueError("stale catalog"))
    window = Mock(get_context_callback=AsyncMock(return_value=Mock(asset_service=Mock(delete_mod=delete))))
    controller = ReleaseController()
    selections = controller.github_mods if github else controller.external_mods
    if included:
        (controller.add_github_mod if github else controller.add_external_mod)("Example", "1")
    window.delete_mod_from_memory = Mock(wraps=controller.delete_github_mod if github else controller.delete_external_mod)
    window.listbox.get_value_at_index.return_value = "Example"
    monkeypatch.setattr(module, "showerror", Mock())
    asyncio.run(action(window))
    window.delete_mod_from_memory.assert_not_called()
    window.listbox.set_values.assert_not_called()
    window.listbox.delete_value_at_index.assert_not_called()
    assert ("Example" in selections) == included
    delete.side_effect = None
    delete.return_value = True
    monkeypatch.setattr(module, "showinfo", Mock(), raising=False)
    window.listbox.get_values.return_value = ["Example"]
    asyncio.run(action(window))
    window.delete_mod_from_memory.assert_called_once_with("Example")
    assert "Example" not in selections


def test_deleted_release_is_cleared_when_the_next_release_is_invalid(monkeypatch, tmp_path):
    config = {"name": "Config", "repo_url": "https://example.test", "latest_version": "1", "versions": [{"version_tag": "1"}]}
    assets = AvailableAssets.parse_obj({"config": config, "translations": config, "mods": []})
    current = parse_manifest({"version": "A", "config": "1", "github_mods": {}, "external_mods": {}})
    broken = parse_manifest({"version": "B", "config": "1", "github_mods": {"Missing": "1"}, "external_mods": {}})
    manifests = {"A": current, "B": broken}
    service = Mock(get_release=manifests.get, delete_release=lambda name, **kwargs: manifests.pop(name))
    context = Mock(assets=assets, mod_pack=GTNHModpack(releases=set(manifests)), release_service=service)
    controller = ReleaseController()
    monkeypatch.setattr(controller, "get_context", AsyncMock(return_value=context))
    asyncio.run(controller.load_gtnh_version(current))
    window = Mock(controller=controller)
    monkeypatch.setattr(gui, "askyesno", lambda *args, **kwargs: True)
    warning = Mock()
    monkeypatch.setattr(gui, "showwarning", warning)
    asyncio.run(gui.Window.delete_gtnh_version(window, "A"))
    assert "A" not in manifests and not controller.version and controller._loaded_release is None
    window.modpack_list_frame.populate_data.assert_called_once_with([broken])
    window.modpack_list_frame.modpack_list.set_loaded_version.assert_called_once_with("")
    window.github_panel.modpack_version.set.assert_called_once_with("")
    warning.assert_called_once()

    persistence = ModpackPersistenceService()
    persistence.manifest_path = tmp_path / "gtnh-modpack.json"
    pack = GTNHModpack(releases={"A", "B"})
    persistence.save(pack)
    manifests_dir = tmp_path / "releases" / "manifests"
    manifests_dir.mkdir(parents=True)
    monkeypatch.setattr("daxxl.services.release_service.RELEASE_MANIFEST_DIR", manifests_dir)
    baseline = {"version": "A", "config": "1", "schema_version": 2, "visible": False, "mods": {}}
    (manifests_dir / "A.json").write_text(json_text(baseline), encoding="utf-8")
    (manifests_dir / "B.json").write_text(json_text(baseline | {"version": "B", "last_version": "A"}), encoding="utf-8")
    service = ReleaseService(pack, assets, persistence)
    before = {path: path.read_bytes() for path in (persistence.manifest_path, *manifests_dir.glob("*.json"))}
    with pytest.raises(ValueError, match="baseline for: B"):
        service.delete_release("A")
    assert {path: path.read_bytes() for path in before} == before and pack.releases == {"A", "B"}
    service.delete_release("B")
    invalid = manifests_dir / "unindexed.json"
    for contents in ("{", '{"schema_version":999}', '{"schema_version":2}'):
        invalid.write_text(contents, encoding="utf-8")
        with pytest.raises(ValueError, match="unindexed.json"):
            service.delete_release("A")
        assert pack.releases == {"A"} and (manifests_dir / "A.json").read_bytes() == before[manifests_dir / "A.json"]
    invalid.unlink()
    service.delete_release("A")
    assert not pack.releases and not persistence.load().releases and not list(manifests_dir.glob("*.json"))
    for channel in ("daily", "experimental"):
        pack.releases.add(channel)
        persistence.save(pack)
        path = manifests_dir / f"{channel}.json"
        path.write_text(json_text(baseline | {"version": channel}), encoding="utf-8")
        before = path.read_bytes(), persistence.manifest_path.read_bytes()
        with pytest.raises(ValueError, match="required for rolling generation"):
            service.delete_release(channel)
        assert before == (path.read_bytes(), persistence.manifest_path.read_bytes())
        assert channel in pack.releases


def test_release_selection_waits_for_confirmed_save(monkeypatch):
    release_widget: Any = Mock()
    release_widget.modpack.get.return_value = "2.9.2"
    callback = Mock()
    monkeypatch.setattr(release_list.simpledialog, "askstring", lambda **_: "2.8.4")
    release_list.ReleaseList.btn_add_command(release_widget, callback)
    callback.assert_called_once_with("2.9.2", "2.8.4")
    release_widget.listbox.insert.assert_not_called()
    release_widget.set_loaded_version.assert_not_called()

    window: Any = Mock()
    save = AsyncMock(side_effect=ReleaseNotFoundException("Unknown previous version"))
    window.controller.add_gtnh_version = save
    error = Mock()
    monkeypatch.setattr(gui, "showerror", error)
    monkeypatch.setattr(gui, "showinfo", Mock())
    asyncio.run(gui.Window.add_gtnh_version(window, "2.9.2", "unknown"))
    error.assert_called_once_with("Cannot save release", "Unknown previous version")
    window.modpack_list_frame.populate_data.assert_not_called()
    window.modpack_list_frame.modpack_list.set_loaded_version.assert_not_called()

    save.side_effect = None
    save.return_value = True
    releases = [Mock(version="2.9.2")]
    window.controller.get_releases = AsyncMock(return_value=releases)
    asyncio.run(gui.Window.add_gtnh_version(window, "2.9.2", "2.8.4"))
    window.modpack_list_frame.populate_data.assert_called_once_with(releases)
    window.modpack_list_frame.modpack_list.set_loaded_version.assert_called_once_with("2.9.2")
    assert window.trigger_toggle.call_count == 4
    controller = ReleaseController()
    controller.gtnh_config = "1"
    ui_thread = get_ident()

    def persist(release, **kwargs):
        assert get_ident() != ui_thread
        assert not controller.version
        return True

    context = Mock(assets=Mock(mods_by_id=Mock(return_value={})), release_service=Mock(get_release=Mock(return_value=Mock()), add_release=persist))
    monkeypatch.setattr(controller, "get_context", AsyncMock(return_value=context))
    assert asyncio.run(controller.add_gtnh_version("2.9.2", "2.8.4"))
    assert controller.version == "2.9.2"


def test_default_side_failure_restores_the_loaded_value(monkeypatch):
    error = Mock()
    monkeypatch.setattr(gui, "showerror", error)
    window = Mock()
    window.controller.set_mod_side_default = AsyncMock(side_effect=ValueError("stale catalog"))
    window.controller.get_context = AsyncMock(return_value=Mock(assets=Mock(get_mod=Mock(return_value=Mock(side=Side.BOTH)))))
    window.github_panel.mod_info_frame.current_mod_name = "Example"
    asyncio.run(gui.Window.set_mod_side_default(window, "Example", Side.CLIENT))
    error.assert_called_once_with("Cannot save default side", "stale catalog")
    window.github_panel.mod_info_frame.side_default.set.assert_called_once_with("BOTH")
    window.external_mod_frame.mod_info_frame.side_default.set.assert_not_called()


def test_startup_shows_catalog_even_if_no_release_can_be_loaded(monkeypatch):
    controller = ReleaseController()
    assets = Mock(config=Mock(versions=[GTNHVersion(version_tag="1")]))
    mod = GTNHModInfo(name="Example", latest_version="1", versions=[GTNHVersion(version_tag="1")])
    assets.mods = [mod]
    assets.mods_by_id.return_value = {"example": mod}
    experimental = parse_manifest({"version": "experimental", "config": "1", "github_mods": {}, "external_mods": {"Automagy": "1"}})

    def get_release(name):
        if name == "2.8.4":
            raise ValueError("malformed")
        return experimental

    context = Mock(
        assets=assets,
        mod_pack=GTNHModpack(releases={"2.8.4", "experimental"}),
        release_service=Mock(get_release=get_release),
    )
    monkeypatch.setattr(controller, "get_context", AsyncMock(return_value=context))
    window: Any = Mock(controller=controller)
    window.load_gtnh_version = lambda release, **kwargs: gui.Window.load_gtnh_version(window, release, **kwargs)
    error = Mock()
    monkeypatch.setattr(gui, "showerror", error)
    asyncio.run(gui.Window.load_initial_data(window))
    error.assert_called_once_with("Cannot load release", "experimental: external_mods: mod 'Automagy' not found")
    assert window.github_panel.populate_data.call_args.args[0].github_mod_list == ["Example"]
    window.external_mod_frame.populate_data.assert_called_once_with([])
    window.modpack_list_frame.populate_data.assert_called_once_with([experimental])
    window.modpack_list_frame.modpack_list.set_loaded_version.assert_not_called()
    assert not controller.version and not controller.github_mods and not controller.external_mods


def test_startup_explains_how_to_install_a_missing_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(gui, "ROOT_DIR", tmp_path)
    (tmp_path / "gtnh-assets.json").touch()
    window: Any = Mock(controller=Mock(get_repos=AsyncMock(side_effect=FileNotFoundError("Missing catalog/format.json"))))
    error = Mock()
    monkeypatch.setattr(gui, "showerror", error)
    asyncio.run(gui.Window.load_initial_data(window))
    assert error.call_args.args[0] == "Cannot load catalog"
    assert "daxxl.cli.catalog migrate" in error.call_args.args[1]


def test_release_list_uses_visibility_not_release_names(monkeypatch):
    controller = ReleaseController()
    releases = {
        "2.8.4": parse_manifest({"version": "2.8.4", "config": "1", "github_mods": {}, "external_mods": {}}),
        "2.9.0": parse_manifest({"version": "2.9.0", "config": "1", "schema_version": 2, "visible": False, "mods": {}}),
        "2.9.2": parse_manifest({"version": "2.9.2", "config": "1", "schema_version": 2, "visible": True, "mods": {}}),
    }
    context = Mock(mod_pack=GTNHModpack(releases=set(releases)), release_service=Mock(get_release=releases.get))
    monkeypatch.setattr(controller, "get_context", AsyncMock(return_value=context))
    assert {release.version for release in asyncio.run(controller.get_releases())} == {"2.8.4", "2.9.2"}


def test_changelog_is_written_without_downloading_release_assets(tmp_path, monkeypatch):
    controller = ReleaseController(global_callback=Mock())
    controller.version = "2.9.1"
    controller.last_version = "2.9.0"
    controller.gtnh_config = "2.9.1"
    previous = parse_manifest({"version": "2.9.0", "config": "2.9.0", "github_mods": {}, "external_mods": {}})
    context = Mock(
        release_service=Mock(get_release=Mock(return_value=previous)),
        comparison=Mock(generate_changelog=Mock(return_value={"Example": ["Example changed"]})),
        downloader=Mock(download_release=AsyncMock(side_effect=AssertionError("Changelog must not download assets"))),
    )
    monkeypatch.setattr(controller, "get_context", AsyncMock(return_value=context))
    monkeypatch.setattr(assembler_controller, "RELEASE_CHANGELOG_DIR", tmp_path)

    asyncio.run(controller.generate_changelog())

    context.release_service.get_release.assert_called_once_with("2.9.0")
    current, baseline = context.comparison.generate_changelog.call_args.args
    assert current.version == "2.9.1" and baseline is previous
    context.downloader.download_release.assert_not_called()
    assert (tmp_path / "changelog from 2.9.0 to 2.9.1.md").read_text() == "Example changed\n"
    context.release_service.get_release.return_value = None
    with pytest.raises(ReleaseNotFoundException, match="previous release '2.9.0'"):
        asyncio.run(controller.generate_changelog())
    assert (tmp_path / "changelog from 2.9.0 to 2.9.1.md").read_text() == "Example changed\n"


@pytest.mark.parametrize("channel", ["daily", "experimental"])
def test_changelog_for_previous_release_does_not_replace_channel_changelog(tmp_path, monkeypatch, channel):
    monkeypatch.setattr(assembler_controller, "RELEASE_CHANGELOG_DIR", tmp_path)
    monkeypatch.setattr(assembler_controller, "RELEASE_CHANGELOG_DAILY_BUILDS_DIR", tmp_path)
    monkeypatch.setattr(assembler_controller, "RELEASE_CHANGELOG_EXPERIMENTAL_BUILDS_DIR", tmp_path)
    counter = Mock(get_last_successful_dev_build_id=Mock(return_value=10), get_dev_release_count=Mock(return_value=11))
    context = Mock(counter=counter, comparison=Mock(generate_changelog=Mock(side_effect=[{"Mod": ["Current"]}, {"Mod": ["Previous"]}])))
    controller = ReleaseController()
    controller.gtnh_config = "1"
    monkeypatch.setattr(controller, "get_context", AsyncMock(return_value=context))

    controller.version = channel
    controller.last_version = f"previous_{channel}"
    asyncio.run(controller.generate_changelog())
    controller.version = f"previous_{channel}"
    controller.last_version = None
    asyncio.run(controller.generate_changelog())

    assert (tmp_path / f"changelog from {channel} 10 to 11.md").read_text(encoding="utf-8") == "Current\n"
    assert (tmp_path / f"changelog from None to previous_{channel}.md").read_text(encoding="utf-8") == "Previous\n"


def test_changelog_requires_a_loaded_release(monkeypatch):
    controller = ReleaseController()
    get_context = AsyncMock()
    monkeypatch.setattr(controller, "get_context", get_context)
    with pytest.raises(ReleaseNotFoundException, match="Load a release"):
        asyncio.run(controller.generate_changelog())
    get_context.assert_not_called()
