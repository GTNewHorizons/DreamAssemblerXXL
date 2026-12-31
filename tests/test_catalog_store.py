import asyncio
import hashlib
import subprocess
from pathlib import Path
from shutil import copytree
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from click.testing import CliRunner
from gidgethub.httpx import GitHubAPI
from httpx import AsyncClient, MockTransport, Response

from daxxl.assembler.downloader import get_asset_version_cache_location
from daxxl.cli import catalog
from daxxl.cli.catalog import cli, v0_to_v1
from daxxl.defs import DevRelease, ModSource, Side, VersionableType
from daxxl.exceptions import InvalidDailyIDException, NoModAssetFound
from daxxl.gui.github.github_panel import GithubPanel
from daxxl.models.artifact import GitHubOrigin, GitHubTracking
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_modpack import GTNHModpack
from daxxl.models.gtnh_release import GTNHRelease
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.mod_info import GTNHModInfo
from daxxl.release_controller import ReleaseController
from daxxl.services import asset_service, catalog_store
from daxxl.services.artifact_service import IntegrityError, RepublicationError
from daxxl.services.catalog_migration import v1_to_v2
from daxxl.services.catalog_store import CatalogStore, json_text, read_object
from daxxl.services.counter_service import CounterService
from daxxl.services.download_service import DownloadService
from daxxl.services.github_client import GitHubClient
from daxxl.services.release_service import ReleaseService
from daxxl.services.update_orchestrator import AssetUpdateError, AssetUpdateOrchestrator
from daxxl.services.update_service import UpdateService
from daxxl.utils import AttributeDict


def legacy_data():
    asset = {"name": "Config", "repo_url": "https://example.org", "latest_version": "1", "versions": [{"version_tag": "1"}]}
    jar = {"version_tag": "1", "filename": "mod.jar", "download_url": "https://example.org/mod.jar"}
    return {
        "config": asset,
        "translations": asset | {"name": "Translations"},
        "mods": [
            {"name": "Zed", "latest_version": "1", "versions": [jar, jar], "license": None},
            {"name": "Mobs Info", "latest_version": "", "versions": [], "source": "curse"},
            {"name": "Mobs-Info", "latest_version": "<unknown>", "versions": []},
        ],
        "latest_daily": 10,
        "latest_successful_daily": 9,
        "latest_experimental": 6,
        "latest_successful_experimental": 5,
    }


@pytest.fixture
def split(tmp_path):
    original = tmp_path / "original.json"
    original.write_text(json_text(legacy_data()), encoding="utf-8")
    root = tmp_path / "split"
    report = v0_to_v1(original, root)
    return original, root, report


def test_v1_load_matches_original_v0_in_memory(split, monkeypatch):
    original, root, _ = split
    expected = AvailableAssets.parse_raw(original.read_bytes())

    monkeypatch.setattr(asset_service, "ROOT_DIR", root)
    service = asset_service.AssetService(Mock(spec=GitHubClient), Mock(spec=GitHubAPI), "example")

    assert service.assets == expected
    source = read_object(original)
    counter = CounterService(root)
    for channel in (DevRelease.DAILY, DevRelease.EXPERIMENTAL):
        assert counter.get_dev_release_count(channel) == source[f"latest_{channel.value}"]
        assert counter.get_last_successful_dev_build_id(channel) == source[f"latest_successful_{channel.value}"]


def test_catalog_cli_has_no_downgrade():
    result = CliRunner().invoke(cli, ["v1-to-v0"])
    assert result.exit_code == 2
    assert "No such command 'v1-to-v0'" in result.output


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("gtnh-assets.json", "local changes"),
        ("automated-builds-metadata/notes.txt", "discard a local entry"),
        ("catalog/mods/notes.txt", "discard a local entry"),
        ("catalog/local/notes.txt", "discard a local entry"),
    ],
)
def test_migrate_refuses_local_catalog_changes(tmp_path, monkeypatch, name, message):
    legacy = tmp_path / "gtnh-assets.json"
    legacy.write_text(json_text(legacy_data()), encoding="utf-8")
    root, tracked = tmp_path, legacy
    if name != legacy.name:
        root = tmp_path / "v1"
        v0_to_v1(legacy, root)
        tracked = root / ".gitignore"
        tracked.write_text("notes.txt\n", encoding="utf-8")
    git = ["git", "-C", str(root), "-c", "user.email=fixture@example.test", "-c", "user.name=Fixture"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", tracked.name], check=True)
    subprocess.run([*git, "commit", "-qm", "Record catalog input"], check=True)
    local = root / name
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(b"uncommitted data")
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file() and ".git" not in path.relative_to(root).parts}
    monkeypatch.chdir(root)
    result = CliRunner().invoke(cli, ["migrate"])
    assert result.exit_code != 0 and message in result.output
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file() and ".git" not in path.relative_to(root).parts} == before
    assert not list(root.glob(".migration-*"))
    if name == legacy.name:
        assert not (root / "catalog").exists()
    else:
        assert str(local if local.parent.name != "local" else local.parent) in result.output


@pytest.mark.parametrize("start", [0, 1])
def test_migrate_runs_registered_steps_from_the_installed_schema(tmp_path, monkeypatch, start):
    root = tmp_path / "checkout"
    root.mkdir()
    git = ["git", "-C", str(root), "-c", "user.email=fixture@example.test", "-c", "user.name=Fixture"]
    subprocess.run([*git, "init", "-q"], check=True)
    legacy = root / "gtnh-assets.json"
    legacy.write_text(json_text(legacy_data()), encoding="utf-8")
    subprocess.run([*git, "add", legacy.name], check=True)
    subprocess.run([*git, "commit", "-qm", "Record catalog input"], check=True)
    first = catalog.import_legacy_catalog
    if start == 1:
        monkeypatch.setattr(catalog, "MIGRATIONS", {0: first})
        catalog.migrate_checkout(root)

    calls = []

    def step_zero(source, target):
        calls.append(0)
        return first(source, target)

    def step_one(source, target):
        calls.append(1)
        for name in ("catalog", catalog_store.BUILD_METADATA_DIR):
            copytree(source / name, target / name)
        format_path = CatalogStore(target).schema_path
        format_path.write_text(json_text({"schema_version": 2}), encoding="utf-8")
        return {}

    monkeypatch.setattr(catalog, "MIGRATIONS", {0: step_zero, 1: step_one})
    report = catalog.migrate_checkout(root)
    assert calls == list(range(start, 2))
    assert report["source_schema"] == start and report["schema_version"] == 2
    assert catalog.checkout_schema(root) == 2 and not legacy.exists()
    assert not list(root.glob(".migration-*"))


@pytest.mark.parametrize("source", [ModSource.github, ModSource.other])
def test_rejected_mod_does_not_block_the_next_save(split, monkeypatch, source):
    _, root, _ = split
    monkeypatch.setattr(asset_service, "ROOT_DIR", root)
    github = Mock(spec=GitHubClient)
    github.get_repo = AsyncMock(return_value=AttributeDict({"name": "ZED"}))
    service = asset_service.AssetService(github, Mock(spec=GitHubAPI), "example")
    mod = GTNHModInfo(name="ZED", source=source, latest_version="1", versions=[GTNHVersion(version_tag="1")])
    assert service.assets.has_mod("Zed")

    with pytest.raises(ValueError, match="Catalog ID collision"):
        if source == ModSource.github:
            monkeypatch.setattr(service, "mod_from_repo", AsyncMock(return_value=mod))
            asyncio.run(service.add_github_mod(mod.name))
        else:
            service.add_mod(mod)

    assert not service.assets.has_mod("ZED")
    previous_side = service.assets.get_mod("Zed").side
    with monkeypatch.context() as patch:
        patch.setattr(service.store, "save", Mock(side_effect=ValueError("stale catalog")))
        for _ in range(2):
            with pytest.raises(ValueError, match="stale catalog"):
                service.set_mod_side("Zed", Side.CLIENT)
            assert service.assets.get_mod("Zed").side == previous_side
            assert service.load_assets().get_mod("Zed").side == previous_side
    assert service.set_mod_side("Zed", Side.CLIENT)
    service.add_mod(mod.copy(update={"name": "Another"}))
    assert service.assets.has_mod("Another")
    persisted = service.load_assets()
    assert persisted.has_mod("Another") and not persisted.has_mod("ZED")
    assert persisted.get_mod("Zed").side == Side.CLIENT
    with monkeypatch.context() as patch:
        patch.setattr(service.store, "save", Mock(side_effect=ValueError("stale catalog")))
        with pytest.raises(ValueError, match="stale catalog"):
            asyncio.run(service.delete_mod("Zed"))
    assert service.assets.has_mod("Zed") and service.load_assets().has_mod("Zed")
    manifests = root / "releases" / "manifests"
    manifests.mkdir(parents=True)
    references = {
        "daily": {"github_mods": {"Zed": "1"}, "external_mods": {}},
        "hidden": {"schema_version": 2, "visible": False, "mods": {"zed": {"version_tag": "1", "side": "CLIENT"}}},
    }
    for name, fields in references.items():
        (manifests / f"{name}.json").write_text(json_text({"version": name, "config": "1"} | fields), encoding="utf-8")
    load = catalog_store.parse_object

    def check_locked(data, location):
        if str(manifests) in location:
            with pytest.raises(ValueError, match="catalog is locked"):
                service.store.save(service.assets)
        return load(data, location)

    with monkeypatch.context() as patch:
        patch.setattr("daxxl.models.gtnh_release.parse_object", check_locked)
        with pytest.raises(ValueError, match="daily, hidden"):
            asyncio.run(service.delete_mod("Zed"))
    assert service.assets.has_mod("Zed") and service.load_assets().has_mod("Zed")
    for path in manifests.glob("*.json"):
        path.unlink()
    original = {path: path.read_bytes() for path in service.store.paths("zed")}
    unlink = Path.unlink
    for failed in original:

        def fail_unlink(path, *args, **kwargs):
            if path == failed:
                raise PermissionError("catalog file in use")
            return unlink(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", fail_unlink)
            with pytest.raises(PermissionError, match="file in use"):
                asyncio.run(service.delete_mod("Zed"))
        assert service.assets.has_mod("Zed") and service.load_assets().has_mod("Zed")
        assert {path: path.read_bytes() for path in original} == original
    assert asyncio.run(service.delete_mod("Zed"))
    assert not service.assets.has_mod("Zed") and not service.load_assets().has_mod("Zed")


def test_addition_publishes_its_record_and_revision_together(split, monkeypatch):
    _, legacy, _ = split
    root = legacy.parent / "v2"
    v1_to_v2(legacy, root)
    monkeypatch.setattr(asset_service, "ROOT_DIR", root)
    service = asset_service.AssetService(Mock(get_repo=AsyncMock(return_value=AttributeDict({"name": "Added"}))), Mock(), "owner")
    mod = service.assets.get_mod("Zed").copy(deep=True)
    mod.name, mod._catalog_id = "Added", None
    monkeypatch.setattr(service, "mod_from_repo", AsyncMock(return_value=mod))
    assert service.assets._catalog_revision is not None
    revision = service.assets._catalog_revision.copy()
    written, finish = Event(), Event()
    save = service.store.save_mod

    def pause_after_write(*args, **kwargs):
        save(*args, **kwargs)
        written.set()
        assert finish.wait(5), "The loop did not release the addition"

    monkeypatch.setattr(service.store, "save_mod", pause_after_write)

    async def run():
        task = asyncio.create_task(service.add_github_mod("Added"))
        try:
            assert await asyncio.to_thread(written.wait, 5)
            assert not service.assets.has_mod("Added")
            assert service.assets._catalog_revision == revision
            with pytest.raises(ValueError, match="changed on disk"):
                await service.delete_mod("Zed")
        finally:
            finish.set()
            await task
        assert await service.delete_mod("Zed")

    asyncio.run(run())
    for assets in (service.assets, service.load_assets()):
        assert assets.has_mod("Added") and not assets.has_mod("Zed")


def test_migration_and_scoped_writes(split):
    original, root, report = split
    assert report["anomalies"] == ["Zed: 2 entries for 1"]
    assert set(report["id_overrides"].values()) == {"mobs-info-curse", "mobs-info-github"}

    def snapshot():
        return {
            p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file() and root / "cache" not in p.parents
        }

    initial = snapshot()
    assert all(b"\r\n" not in data and (not data or data.endswith(b"\n")) for data, _ in initial.values())
    store = CatalogStore(root)
    assets = store.load()
    assets.get_mod("Zed")
    store.save(assets)
    assert snapshot() == initial

    assets.get_mod("Zed").side = Side.CLIENT
    store.save(assets)
    changed = snapshot()
    assert [path for path in initial if initial[path] != changed[path]] == ["catalog/mods/zed.json"]

    assets.get_mod("Zed").needs_attention = True
    store.save(assets)
    refreshed = snapshot()
    assert [path for path in changed if changed[path] != refreshed[path]] == ["catalog/state/zed.json"]

    CounterService(root).increment_dev_build_id(DevRelease.DAILY)
    assembler_counter = CounterService(root)
    assert assembler_counter.get_dev_release_count(DevRelease.DAILY) == 11
    assert assembler_counter.get_dev_release_count(DevRelease.EXPERIMENTAL) == 6
    assembler_counter.set_last_successful_dev_build_id(DevRelease.DAILY, 11)
    assert [path for path in refreshed if snapshot()[path] != refreshed[path]] == ["automated-builds-metadata/daily.json"]
    with pytest.raises(InvalidDailyIDException):
        assembler_counter.set_dev_release_id(DevRelease.DAILY, 11)
    with pytest.raises(ValueError, match="already exists"):
        v0_to_v1(original, root)
    assert read_object(original) == legacy_data()


def test_regeneration_updates_history_without_rewriting_mod_settings(split, monkeypatch):
    _, root, _ = split
    monkeypatch.setattr(asset_service, "ROOT_DIR", root)
    github = Mock(spec=GitHubClient)
    github.get_repo = AsyncMock(return_value=AttributeDict({"private": False, "html_url": "https://github.com/example/Zed"}))
    github.get_license_from_repo = AsyncMock(return_value="MIT")
    github.get_maven = AsyncMock(return_value=None)
    service = asset_service.AssetService(github, Mock(spec=GitHubAPI), "example")
    service.set_mod_side("Zed", Side.NONE)
    zed = service.assets.get_mod("Zed")
    zed.license = "All Rights Reserved (fallback)"
    zed.repo_url = "https://github.com/old/Zed"
    zed.maven = "custom.group:zed"
    service.save_assets()
    store = CatalogStore(root)
    fiche, history, state = store.paths("zed")
    original = [path.read_bytes() for path in (fiche, history, state)]
    ui_thread = get_ident()
    save = service.save_assets

    def background_save():
        assert get_ident() != ui_thread
        save()

    monkeypatch.setattr(service, "save_assets", background_save)

    async def regenerate(mod, repo):
        assert mod.side == Side.BOTH
        mod.add_version(GTNHVersion(version_tag="2"))
        return True

    monkeypatch.setattr(service, "update_versions_from_repo", AsyncMock(return_value=False))
    assert not asyncio.run(service.regen_github_repo_asset("Zed"))
    assert [path.read_bytes() for path in (fiche, history, state)] == original

    monkeypatch.setattr(service, "update_versions_from_repo", regenerate)
    assert asyncio.run(service.regen_github_repo_asset("Zed"))
    mod = store.load().get_mod("Zed")
    assert mod.latest_version == "2" and mod.side == Side.NONE
    assert mod.license == "MIT" and mod.repo_url == "https://github.com/example/Zed"
    assert mod.maven == "custom.group:zed"
    assert fiche.read_bytes() == original[0]


def test_batch_regeneration_keeps_going_after_an_empty_history(split, monkeypatch):
    _, root, _ = split
    monkeypatch.setattr(asset_service, "ROOT_DIR", root)
    github = Mock(spec=GitHubClient)
    github.get_repo = AsyncMock(return_value=AttributeDict({"private": False, "html_url": "https://github.com/example/repo"}))
    github.get_license_from_repo = AsyncMock(return_value="MIT")
    github.get_maven = AsyncMock(return_value=None)
    service = asset_service.AssetService(github, Mock(spec=GitHubAPI), "example")

    async def regenerate(mod, repo):
        if mod.name == "Zed":
            return False
        mod.add_version(GTNHVersion(version_tag="2"))
        return True

    monkeypatch.setattr(service, "update_versions_from_repo", regenerate)
    assert asyncio.run(service.regen_github_assets()) == ["Zed"]
    assets = service.load_assets()
    assert assets.get_mod("Zed").latest_version == "1"
    assert assets.get_mod("Mobs-Info").latest_version == "2"


def test_individual_refresh_cannot_leak_into_another_mod_edit(split, monkeypatch):
    _, legacy, _ = split
    root = legacy.parent / "v2"
    v1_to_v2(legacy, root)
    monkeypatch.setattr(asset_service, "ROOT_DIR", root)

    async def upstream(url):
        yield {
            "tag_name": "2",
            "body": "",
            "prerelease": False,
            "assets": [
                {
                    "id": 2,
                    "name": "other.jar",
                    "created_at": "2026-01-01T00:00:00Z",
                    "url": "https://api.github.com/repos/owner/Other/releases/assets/2",
                    "browser_download_url": "https://github.com/owner/Other/releases/download/2/other.jar",
                }
            ],
        }

    service = asset_service.AssetService(Mock(), Mock(getiter=upstream), "owner")
    other = service.assets.get_mod("Zed").copy(deep=True)
    other.name, other._catalog_id = "Other", None
    other.auto_update = GitHubTracking(repo="owner/Other")
    service.add_mod(other)
    context = SimpleNamespace(asset_service=service, assets=service.assets)
    host = Mock(
        spec=GithubPanel,
        listbox=Mock(has_selection=Mock(return_value=True), get_value_at_index=Mock(return_value="Other")),
        get_context_callback=AsyncMock(return_value=context),
    )
    write = catalog_store.write_history

    def refuse_new_history(path, entries):
        if path == service.store.paths("other")[1] and any(entry["version_tag"] == "2" for entry in entries):
            raise OSError("history write refused")
        return write(path, entries)

    with monkeypatch.context() as patch:
        patch.setattr(catalog_store, "write_history", refuse_new_history)
        with pytest.raises(OSError, match="history write refused"):
            asyncio.run(GithubPanel.refresh_repo(host))
    assert service.assets.get_mod("Other").latest_version == service.load_assets().get_mod("Other").latest_version == "1"
    controller = Mock(spec=ReleaseController, get_context=AsyncMock(return_value=context))
    asyncio.run(ReleaseController.set_mod_side_default(controller, "Zed", Side.CLIENT))
    assert service.load_assets().get_mod("Other").latest_version == "1"
    assert asyncio.run(service.regen_github_repo_asset("Other"))
    assert service.load_assets().get_mod("Other").latest_version == service.assets.get_mod("Other").latest_version == "2"


@pytest.mark.parametrize("timing", ["hash first", "refresh first", "before adoption", "origin changed", "save failed"])
def test_individual_refresh_preserves_concurrent_download_hashes(split, monkeypatch, jar_bytes, timing):
    monkeypatch.setattr("daxxl.services.artifact_service.get_github_token", lambda: "test-token")
    _, legacy, _ = split
    root = legacy.parent / "v2"
    v1_to_v2(legacy, root)
    monkeypatch.setattr(asset_service, "ROOT_DIR", root)
    monkeypatch.setattr("daxxl.assembler.downloader.CACHE_DIR", root / "cache")
    service = asset_service.AssetService(Mock(), Mock(), "owner")
    original = service.assets.get_mod("Zed")
    mod = original.copy(deep=True)
    mod.auto_update = GitHubTracking(repo="owner/Zed")
    mod.versions = [GTNHVersion(version_tag="1", filename="zed.jar", origin=GitHubOrigin(repo="owner/Zed", asset_id=1))]
    service.store.save_mod(mod, original=original, assets=service.assets)
    service.assets.update_mod(mod)
    payload = jar_bytes(b"verified old version")
    digest = hashlib.sha256(payload).hexdigest()

    async def run():
        started, resume = asyncio.Event(), asyncio.Event()
        adopt = Event()
        if timing == "before adoption":
            save_mod = service.store.save_mod
            loop = asyncio.get_running_loop()

            def pause_after_save(*args, **kwargs):
                save_mod(*args, **kwargs)
                loop.call_soon_threadsafe(started.set)
                assert adopt.wait(5), "The loop did not release adoption"

            monkeypatch.setattr(service.store, "save_mod", pause_after_save)

        async def upstream(url):
            if timing == "hash first":
                started.set()
                await resume.wait()
            yield {
                "tag_name": "2",
                "body": "",
                "prerelease": False,
                "assets": [
                    {
                        "id": 2,
                        "name": "zed-2.jar",
                        "created_at": "2026-01-01T00:00:00Z",
                        "url": "https://api.github.com/repos/owner/Zed/releases/assets/2",
                        "browser_download_url": "https://github.com/owner/Zed/releases/download/2/zed-2.jar",
                    }
                ],
            }

        async def respond(request):
            if request.headers["Accept"] == "application/vnd.github+json":
                return Response(200, json={"id": 1, "digest": "sha256:" + digest})
            if timing not in {"hash first", "before adoption"}:
                started.set()
                await resume.wait()
            return Response(200, content=payload)

        monkeypatch.setattr(service.gh, "getiter", upstream)
        async with AsyncClient(transport=MockTransport(AsyncMock(side_effect=respond))) as client:
            downloader = DownloadService(client, service.assets, save=service.save_assets)
            if timing in {"hash first", "before adoption"}:
                task = asyncio.create_task(service.regen_github_repo_asset("Zed"))
            else:
                task = asyncio.create_task(downloader.download_asset(mod, "1"))
            try:
                await asyncio.wait_for(started.wait(), 5)
                if timing == "before adoption":
                    with pytest.raises(ValueError, match="changed on disk"):
                        await downloader.download_asset(mod, "1")
                    assert service.load_assets().get_mod("Zed").latest_version == "2"
                    adopt.set()
                    assert await task
                    assert await downloader.download_asset(service.assets.get_mod("Zed"), "1") is not None
                elif timing == "hash first":
                    assert await downloader.download_asset(mod, "1") is not None
                    saved_version = service.load_assets().get_mod("Zed").get_version("1")
                    assert saved_version is not None and saved_version.sha256 == digest
                    resume.set()
                    with pytest.raises(ValueError, match="changed on disk"):
                        await task
                    assert service.assets.get_mod("Zed").latest_version == "1"
                    assert await service.regen_github_repo_asset("Zed")
                else:
                    assert await service.regen_github_repo_asset("Zed")
                    if timing == "origin changed":
                        current_version = service.assets.get_mod("Zed").get_version("1")
                        assert current_version is not None
                        current_version.origin = GitHubOrigin(repo="owner/Zed", asset_id=99)
                        service.save_assets()
                    elif timing == "save failed":
                        downloader.save = Mock(side_effect=OSError("hash write refused"))
                    resume.set()
                    if timing == "origin changed":
                        with pytest.raises(IntegrityError, match="changed during download"):
                            await task
                    elif timing == "save failed":
                        with pytest.raises(OSError, match="hash write refused"):
                            await task
                    else:
                        assert await task is not None
            finally:
                resume.set()
                adopt.set()
                await asyncio.gather(task, return_exceptions=True)
        expected = None if timing in {"origin changed", "save failed"} else digest
        for assets in (service.assets, service.load_assets()):
            current = assets.get_mod("Zed")
            current_version = current.get_version("1")
            assert current.latest_version == "2" and current_version is not None and current_version.sha256 == expected

    asyncio.run(run())


@pytest.mark.parametrize("writer", ["translations", "live catalog"])
def test_full_save_rejects_an_individual_refresh_after_serialization(split, monkeypatch, writer):
    _, legacy, _ = split
    root = legacy.parent / "v2"
    v1_to_v2(legacy, root)
    monkeypatch.setattr(asset_service, "ROOT_DIR", root)
    service = asset_service.AssetService(Mock(get_repo=AsyncMock(return_value=Mock())), Mock(), "owner")
    original = service.assets.get_mod("Zed")
    mod = original.copy(deep=True)
    mod.auto_update = GitHubTracking(repo="owner/Zed")
    service.store.save_mod(mod, original=original, assets=service.assets)
    service.assets.update_mod(mod)
    revision = service.assets._catalog_revision
    assert revision is not None
    expected = revision.copy()
    translations = service.assets.translations.copy(deep=True)
    serialized, finish = Event(), Event()
    document = catalog_store.asset_document

    def pause_after_serialization(assets):
        result = document(assets)
        if not serialized.is_set():
            serialized.set()
            assert finish.wait(5), "The loop did not release the full save"
        return result

    async def update_mod(candidate):
        candidate.add_version(GTNHVersion(version_tag="2", origin=candidate.versions[0].origin))
        return True

    async def update_translations(candidate, repo):
        candidate.add_version(GTNHVersion(version_tag="2-latest"))
        return True

    monkeypatch.setattr(catalog_store, "asset_document", pause_after_serialization)
    monkeypatch.setattr(service, "update_tracked_mod", update_mod)
    monkeypatch.setattr(service, "update_translations_from_repo", update_translations)

    async def run():
        operation = service.regen_translation_assets() if writer == "translations" else asyncio.to_thread(service.save_assets)
        task = asyncio.create_task(operation)
        try:
            assert await asyncio.to_thread(serialized.wait, 5), "The full save did not reach serialization"
            assert await service.regen_github_repo_asset("Zed")
            assert revision == expected
            assert service.assets._catalog_revision != expected
            finish.set()
            with pytest.raises(ValueError, match="changed on disk"):
                await task
        finally:
            finish.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    for assets in (service.assets, service.load_assets()):
        assert assets.get_mod("Zed").latest_version == "2"
        assert assets.translations == translations


@pytest.mark.parametrize("schema", [1, 2])
def test_translation_refresh_adopts_only_saved_candidates(split, monkeypatch, schema):
    _, root, _ = split
    if schema == 2:
        target = root.parent / "v2"
        v1_to_v2(root, target)
        root = target
    monkeypatch.setattr(asset_service, "ROOT_DIR", root)
    service = asset_service.AssetService(Mock(get_repo=AsyncMock(return_value=Mock())), Mock(), "owner")
    before = service.assets.translations.copy(deep=True)
    write = catalog_store.write_if_changed

    def refuse(path, text):
        if path.name == "translations.json" and "2-latest" in text:
            raise OSError("translation write refused")
        return write(path, text)

    async def run():
        started, resume = asyncio.Event(), asyncio.Event()

        async def update(translations, repo):
            translations.add_version(GTNHVersion(version_tag="2-latest"))
            started.set()
            await resume.wait()
            return True

        monkeypatch.setattr(service, "update_translations_from_repo", update)
        with monkeypatch.context() as patch:
            patch.setattr(catalog_store, "write_if_changed", refuse)
            task = asyncio.create_task(service.regen_translation_assets())
            try:
                await asyncio.wait_for(started.wait(), 5)
                assert service.assets.translations == before
                assert service.set_mod_side("Zed", Side.CLIENT)
                assert service.load_assets().translations == before
                resume.set()
                with pytest.raises(OSError, match="translation write refused"):
                    await task
            finally:
                resume.set()
                await asyncio.gather(task, return_exceptions=True)
        assert service.assets.translations == before
        assert service.set_mod_side("Zed", Side.BOTH)
        assert service.load_assets().translations == before
        await service.regen_translation_assets()
        assert service.assets.translations == service.load_assets().translations
        assert service.assets.translations.latest_version == "2-latest"
        assert [version.version_tag for version in service.assets.translations.versions] == ["2-latest"]

    asyncio.run(run())


def test_config_refresh_preserves_history_and_failed_writes(split, monkeypatch, jar_bytes):
    monkeypatch.setattr("daxxl.services.artifact_service.get_github_token", lambda: "test-token")
    _, root, _ = split
    monkeypatch.setattr(asset_service, "ROOT_DIR", root)
    github = Mock(spec=GitHubClient)
    github.get_repo = AsyncMock(return_value=Mock())
    service = asset_service.AssetService(github, Mock(spec=GitHubAPI), "example")

    async def refresh(config, repo):
        config.add_version(GTNHVersion(version_tag="2"))
        return True

    monkeypatch.setattr(service, "update_versionable_from_repo", refresh)
    asyncio.run(service.regen_config_assets())
    assert [version.version_tag for version in service.assets.config.versions] == ["1", "2"]
    assert service.load_assets().config == service.assets.config
    assert service.assets.config.latest_version == "2"
    previous = service.assets.config.copy(deep=True)
    with monkeypatch.context() as patch:
        patch.setattr(service.store, "save", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            asyncio.run(service.regen_config_assets())
    assert service.assets.config == previous and service.load_assets().config == previous
    monkeypatch.setattr(service, "update_versionable_from_repo", AsyncMock(return_value=False))
    with pytest.raises(ValueError, match="No usable releases"):
        asyncio.run(service.regen_config_assets())
    assert service.assets.config == previous and service.load_assets().config == previous

    async def older(config, repo):
        config.add_version(GTNHVersion(version_tag="1"))
        config.add_version(GTNHVersion(version_tag="3-pre"))
        return True

    monkeypatch.setattr(service, "update_versionable_from_repo", older)
    asyncio.run(service.regen_config_assets())
    saved = service.load_assets()
    assert saved.config.has_version("2") and saved.config.archived_versions == ["2"]
    updates = UpdateService(saved, Mock(), AsyncMock())
    for channel, expected in ((DevRelease.DAILY, "1"), (DevRelease.EXPERIMENTAL, "3-pre")):
        generated, _ = asyncio.run(updates.update_release(channel.value, GTNHRelease(version=channel.value, config="2", mods={}), update_available=False))
        assert generated.config == expected

    restored = False
    asset_id = 20

    async def upstream(url):
        for tag in ("1", "2", "3-pre"):
            yield {
                "tag_name": tag,
                "zipball_url": f"https://example.test/source-{tag}.zip",
                "prerelease": tag.endswith("-pre"),
                "body": "",
                "assets": [
                    {
                        "name": f"restored-{tag}.zip",
                        "created_at": "2026-01-01T00:00:00Z",
                        "url": f"https://api.github.com/repos/owner/Config/releases/assets/{asset_id}"
                        if tag == "2"
                        else f"https://example.test/restored-{tag}.zip",
                        "browser_download_url": f"https://example.test/restored-{tag}.zip",
                    }
                ]
                if tag != "2" or restored
                else [],
            }

    service.assets.config.versionable_type = VersionableType.config
    archived_version = service.assets.config.get_version("2")
    assert archived_version is not None
    archived_version.filename = "old.zip"
    monkeypatch.setattr(service.gh, "getiter", upstream)
    monkeypatch.setattr(service, "update_versionable_from_repo", asset_service.AssetService.update_versionable_from_repo.__get__(service))
    github.get_repo.return_value = AttributeDict(name="Config")
    github.get_all_repos = AsyncMock(return_value={name: AttributeDict(name=name) for name in ("Config", "Translations")})
    asyncio.run(service.regen_config_assets())
    orchestrator = AssetUpdateOrchestrator(github, service, service.assets)
    monkeypatch.setattr(orchestrator, "_refresh_translations", AsyncMock(return_value=False))
    for channel, expected in ((DevRelease.DAILY, "1"), (DevRelease.EXPERIMENTAL, "3-pre")):
        assert not asyncio.run(orchestrator.update_all(["Config"], release_version=channel.value))
        saved = service.load_assets()
        archived_version = saved.config.get_version("2")
        assert saved.config.archived_versions == ["2"] and archived_version is not None and archived_version.filename == "old.zip"
        generated, _ = asyncio.run(
            UpdateService(saved, Mock(), AsyncMock()).update_release(channel.value, GTNHRelease(config="2", mods={}), update_available=False)
        )
        assert generated.config == expected

    restored = True
    assert not asyncio.run(orchestrator.update_all(["Config"], release_version=DevRelease.DAILY.value))
    assert not service.assets.config.archived_versions
    restored_version = service.load_assets().config.get_version("2")
    assert restored_version is not None and restored_version.download_url == "https://api.github.com/repos/owner/Config/releases/assets/20"
    latest = service.assets.config.get_latest_version(exclude_pre=True)
    assert latest is not None and latest.version_tag == "2"

    monkeypatch.setattr("daxxl.assembler.downloader.CACHE_DIR", root / "cache")
    legacy_cache = root / "cache" / "config" / "Config" / "restored-2.zip"
    legacy_cache.parent.mkdir(parents=True)
    legacy_cache.write_bytes(jar_bytes(b"unidentified old cache"))
    requests = []
    payload = jar_bytes(b"first asset")

    def download(request):
        requests.append(str(request.url))
        return Response(200, content=payload)

    async def verify_cache():
        nonlocal asset_id, payload
        async with AsyncClient(transport=MockTransport(download)) as client:
            downloader = DownloadService(client, service.assets)
            first = await downloader.download_asset(service.assets.config, "2")
            assert first is not None and first.read_bytes() == payload and first != legacy_cache
            assert await downloader.download_asset(service.assets.config, "2") == first
            assert len(requests) == 1
            asset_id, payload = 21, jar_bytes(b"replacement asset")
            await orchestrator.update_all(["Config"])
            second = await downloader.download_asset(service.assets.config, "2")
            assert second is not None and second != first and second.name == first.name == "restored-2.zip"
            assert second.read_bytes() == payload and len(requests) == 2
            version = service.assets.config.get_version("2")
            assert version is not None and second == get_asset_version_cache_location(service.assets.config, version)
            assert service.load_assets().config.get_version("2").download_url == requests[-1]
            version.download_url = "https://example.test/config.zip"
            for content in (b"unidentified first", b"unidentified replacement"):
                payload = jar_bytes(content)
                path = await downloader.download_asset(service.assets.config, "2")
                assert path is not None and path.read_bytes() == payload
            assert len(requests) == 4

    asyncio.run(verify_cache())


@pytest.mark.parametrize("failure", ["blocked", "write", "ordinary", "Config", "Translations"])
@pytest.mark.parametrize("channel", [None, "daily", "experimental"])
def test_failed_refresh_cannot_leak_into_a_later_catalog_edit(split, monkeypatch, failure, channel):
    _, legacy, _ = split
    root = legacy.parent / "v2"
    v1_to_v2(legacy, root)
    monkeypatch.setattr(asset_service, "ROOT_DIR", root)
    github = Mock(get_repo=AsyncMock(return_value=Mock()), org="example")
    if failure in {"Config", "Translations"}:

        async def repo(name):
            if name == failure:
                raise OSError("repo unavailable")
            return Mock()

        github.get_repo.side_effect = repo
    service = asset_service.AssetService(github, Mock(spec=GitHubAPI), "example")
    shared = service.assets
    shared.get_mod("Zed").auto_update = GitHubTracking(repo="owner/Zed")
    service.save_assets()

    async def update(mod, release_version):
        mod.add_version(GTNHVersion(version_tag="2", origin=mod.versions[0].origin))
        return True

    monkeypatch.setattr(service, "update_tracked_mod", update)
    monkeypatch.setattr(service, "update_versionable_from_repo", AsyncMock(return_value=False))
    orchestrator = AssetUpdateOrchestrator(github, service, shared)
    error = RepublicationError("republished") if failure == "blocked" else OSError("repo unavailable") if failure == "ordinary" else None
    monkeypatch.setattr(orchestrator, "_refresh_translations", AsyncMock(return_value=False, side_effect=error))
    blocked = failure == "blocked" or channel is not None and failure in {"Config", "Translations"}
    with monkeypatch.context() as patch:
        if failure == "write":
            patch.setattr(service, "save_assets", Mock(side_effect=OSError("disk full")))
        if not blocked and failure != "write":
            assert len(asyncio.run(orchestrator.update_all(release_version=channel))) == 1
        else:
            with pytest.raises(AssetUpdateError if blocked else OSError):
                asyncio.run(orchestrator.update_all(release_version=channel))
    expected = "1" if blocked or failure == "write" else "2"
    assert service.assets is shared and shared.get_mod("Zed").latest_version == expected
    service.set_mod_side("Zed", Side.CLIENT)
    assert service.load_assets().get_mod("Zed").latest_version == expected


@pytest.mark.parametrize("replacement", ["add", "delete", "replace"])
def test_latest_is_resolvable_between_writes(split, monkeypatch, replacement):
    _, root, _ = split
    store = CatalogStore(root)
    assets = store.load()
    mod = assets.get_mod("Zed")
    if replacement == "delete":
        mod.versions = [GTNHVersion(version_tag="0"), *mod.versions]
        store.save(assets)
        mod.versions = mod.versions[:1]
        mod.latest_version = "0"
    else:
        mod.add_version(GTNHVersion(version_tag="2"))
        if replacement == "replace":
            mod.versions = mod.versions[-1:]
    _, history, state = store.paths("zed")
    original_write = catalog_store.atomic_write_text
    pointers = []

    def check_write(path, text, **kwargs):
        original_write(path, text, **kwargs)
        if path in (history, state):
            current = store.load().get_mod("Zed")
            assert current.get_version(current.latest_version) is not None
            if replacement == "replace" and not pointers:
                assert [v.version_tag for v in current.versions] == ["1", "1", "2"]
            pointers.append(current.latest_version)

    monkeypatch.setattr(catalog_store, "atomic_write_text", check_write)
    store.save(assets)
    assert pointers == {"add": ["1", "2"], "delete": ["0", "0"], "replace": ["1", "2", "2"]}[replacement]
    assert store.load().get_mod("Zed").versions == mod.versions
    before = {path: path.read_bytes() for path in store.paths("zed")}
    mod.add_version(GTNHVersion(version_tag="3"))
    write = catalog_store.write_if_changed

    def refuse_new_state(path, contents):
        if path == state and '"latest_version": "3"' in contents:
            raise OSError("state write interrupted")
        return write(path, contents)

    with monkeypatch.context() as patch:
        patch.setattr(catalog_store, "write_if_changed", refuse_new_state)
        with pytest.raises(OSError, match="state write interrupted"):
            store.save(assets)
    assert {path: path.read_bytes() for path in before} == before
    reloaded = store.load()
    reloaded.get_mod("Zed").add_version(GTNHVersion(version_tag="3"))
    store.save(reloaded)
    assert store.load().get_mod("Zed").latest_version == "3"


@pytest.mark.parametrize(
    ("file", "contents", "error"),
    [
        ("catalog/format.json", '{"schema_version":42}', "unsupported catalog schema"),
        ("catalog/versions/zed.jsonl", "{}\n\n", r"zed.jsonl:2"),
        ("catalog/state/zed.json", '{"latest_version":"404"}', "not in the history"),
        ("catalog/state/zed.json", None, "incomplete catalog entries"),
        ("catalog/mods/zed.json", '{"name":"Zed","disabled":0}', "would not round-trip"),
    ],
)
def test_catalog_errors_are_not_repaired(split, file, contents, error):
    _, root, _ = split
    path = root / file
    if contents is None:
        path.unlink()
    else:
        path.write_text(contents, encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        CatalogStore(root).load()


@pytest.mark.parametrize("invalid", ["collision", "unknown"])
def test_migration_does_not_publish_partial_output(tmp_path, invalid):
    data = legacy_data()
    if invalid == "collision":
        data["mods"].append(data["mods"][0] | {"name": "ZED"})
    else:
        data["mods"][0]["unmapped"] = True
    original = tmp_path / "legacy.json"
    original.write_text(json_text(data), encoding="utf-8")
    target = tmp_path / "split"
    with pytest.raises(ValueError, match="collision|would not round-trip"):
        v0_to_v1(original, target)
    assert not target.exists() and read_object(original) == data


@pytest.mark.parametrize("name", ["2.9.1", "daily", "experimental"])
def test_release_selection_is_unchanged(name, split):
    original, root, _ = split
    legacy = AvailableAssets.parse_raw(original.read_bytes())
    current = CatalogStore(root).load()
    release = GTNHRelease.parse_obj(
        {
            "version": name,
            "config": "1",
            "github_mods": {"Zed": {"version": "1", "side": "CLIENT"}},
            "external_mods": {"Missing Mod": {"version": "1"}} if name == "experimental" else {},
        }
    )
    releases = ReleaseService(GTNHModpack())

    async def unexpected_update(**kwargs):
        raise AssertionError("Frozen generation should not contact GitHub")

    async def selection(assets):
        update = UpdateService(assets, releases, unexpected_update)
        missing = set()
        for mod in release.github_mods.keys() | release.external_mods.keys():
            try:
                assets.get_mod(mod)
            except NoModAssetFound:
                missing.add(mod)
        failure = None
        if missing:
            with pytest.raises(NoModAssetFound) as error:
                await update.update_release(name, release, update_available=False)
            failure = str(error.value)
        healthy = release.copy(
            update={
                "github_mods": {k: v for k, v in release.github_mods.items() if k not in missing},
                "external_mods": {k: v for k, v in release.external_mods.items() if k not in missing},
            }
        )
        generated, errors = await update.update_release(name, healthy, update_available=False)
        assert errors == []
        files = {}
        for manifest in (release, generated):
            for section in (manifest.github_mods, manifest.external_mods):
                for mod, version in section.items():
                    files[manifest is generated, mod] = assets.get_mod_and_version(mod, version, set(Side))
        return generated.dict(exclude={"last_updated"}), files, missing, failure

    assert asyncio.run(selection(legacy)) == asyncio.run(selection(current))
