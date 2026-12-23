import asyncio
import subprocess
from shutil import copytree
from unittest.mock import AsyncMock, Mock

import pytest
from click.testing import CliRunner
from gidgethub.httpx import GitHubAPI

from daxxl.cli import catalog
from daxxl.cli.catalog import cli, v0_to_v1
from daxxl.defs import DevRelease, ModSource, Side
from daxxl.exceptions import InvalidDailyIDException, NoModAssetFound
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_modpack import GTNHModpack
from daxxl.models.gtnh_release import GTNHRelease
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.mod_info import GTNHModInfo
from daxxl.services import asset_service, catalog_store
from daxxl.services.catalog_store import CatalogStore, json_text, read_object
from daxxl.services.counter_service import CounterService
from daxxl.services.github_client import GitHubClient
from daxxl.services.release_service import ReleaseService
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
    assert service.set_mod_side("Zed", Side.CLIENT)
    service.add_mod(mod.copy(update={"name": "Another"}))
    assert service.assets.has_mod("Another")
    persisted = service.load_assets()
    assert persisted.has_mod("Another") and not persisted.has_mod("ZED")
    assert persisted.get_mod("Zed").side == Side.CLIENT


def test_migration_and_scoped_writes(split):
    original, root, report = split
    assert report["anomalies"] == ["Zed: 2 entries for 1"]
    assert set(report["id_overrides"].values()) == {"mobs-info-curse", "mobs-info-github"}

    def snapshot():
        return {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}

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
        update = UpdateService(assets, releases, unexpected_update, lambda: None)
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
