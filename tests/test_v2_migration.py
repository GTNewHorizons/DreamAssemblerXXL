import asyncio
import hashlib
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from click.testing import CliRunner
from httpx import AsyncClient, MockTransport, Response

from daxxl.cli import artifacts
from daxxl.cli.catalog import cli, v0_to_v1
from daxxl.defs import ROOT_DIR, Side
from daxxl.gui import gui2
from daxxl.models import gtnh_release
from daxxl.models.artifact import CurseForgeOrigin, ExternalMirror, ExternalOrigin, GitHubOrigin, ModrinthOrigin
from daxxl.models.gtnh_modpack import GTNHModpack
from daxxl.models.gtnh_release import parse_manifest
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.services import artifact_service, asset_service
from daxxl.services.catalog_migration import v1_to_v2
from daxxl.services.catalog_store import CatalogStore, json_text, read_history, read_object, write_history
from daxxl.services.comparison_service import ComparisonService
from daxxl.services.manifest_migration import MANIFESTS, stage_manifests
from daxxl.services.release_service import ReleaseService
from daxxl.services.update_service import UpdateService
from daxxl.utils import AttributeDict


@pytest.fixture
def staged(tmp_path):
    source, v1, v2 = (tmp_path / name for name in ("v0.json", "v1", "v2"))
    asset = {"name": "Config", "repo_url": "https://example.test", "latest_version": "1", "versions": [{"version_tag": "1"}]}
    github = {"version_tag": "1", "download_url": "https://api.github.com/repos/third/One/releases/assets/42"}
    curse = {"version_tag": "1", "download_url": "https://mediafilez.forgecdn.net/files/1/0/a.jar", "curse_file": {"project_no": "7", "file_no": "9"}}
    source.write_text(
        json_text(
            {
                "config": asset,
                "translations": asset,
                "mods": [
                    {"name": "Mobs-Info", "latest_version": "1", "repo_url": "https://github.com/third/One", "versions": [github, github]},
                    {"name": "Mobs Info", "latest_version": "1", "source": "curse", "project_id": "7", "versions": [curse], "disabled": True},
                ],
                "latest_daily": 4,
                "latest_successful_daily": 3,
                "latest_experimental": 2,
                "latest_successful_experimental": 1,
            }
        ),
        encoding="utf-8",
    )
    v0_to_v1(source, v1)
    return v1, v2


@pytest.mark.parametrize(
    "case",
    [
        "identical",
        "distinct",
        pytest.param(
            "repository",
            marks=pytest.mark.skipif(not (ROOT_DIR / "gtnh-assets.json").is_file(), reason="V0 catalog is no longer present in the checkout"),
        ),
    ],
)
def test_catalog_upgrade_preserves_exact_origins_and_ids(staged, case):
    v1, v2 = staged
    source = v1.parent / "v0.json"
    if case == "repository":
        source = ROOT_DIR / "gtnh-assets.json"
        v1 = v1.with_name("repository-v1")
        v0_to_v1(source, v1)
    elif case == "distinct":
        history = CatalogStore(v1).paths("mobs-info-github")[1]
        with history.open("a", encoding="utf-8") as file:
            file.write('{"version_tag":"1","download_url":"https://example.org/other.jar"}\n')
    snapshot = {path: path.read_bytes() for path in v1.rglob("*") if path.is_file()}
    if case == "distinct":
        with pytest.raises(ValueError, match="distinct legacy files"):
            v1_to_v2(v1, v2)
        assert not v2.exists()
        assert snapshot == {path: path.read_bytes() for path in snapshot}
        return
    report = v1_to_v2(v1, v2)
    store = CatalogStore(v2)
    assets = store.load()
    mods = assets.mods_by_id()
    original = read_object(source)["mods"]
    assert len(mods) == report["mods"] == len(original)
    assert sum(len(mod.versions) for mod in mods.values()) == report["versions"]
    assert report["versions"] == sum(len({version["version_tag"] for version in mod.get("versions", [])}) for mod in original)
    if case == "identical":
        warnings = report["warnings"]
        assert any("identical" in warning for warning in warnings) and any("disabled" in warning for warning in warnings)
        assert set(mods) == {"mobs-info-github", "mobs-info-curse"}
        tracking = mods["mobs-info-github"].auto_update
        github = mods["mobs-info-github"].versions[0].origin
        curse = mods["mobs-info-curse"].versions[0].origin
        assert tracking and tracking.repo == "third/One"
        assert isinstance(github, GitHubOrigin) and github.asset_id == 42
        assert isinstance(curse, CurseForgeOrigin) and curse.file_id == 9
        assert not mods["mobs-info-curse"].versions[0].platform_files.__fields_set__
        assert all(not mod.expected_mirror_platforms for mod in mods.values())
    assert snapshot == {path: path.read_bytes() for path in snapshot}
    before = {path: path.read_bytes() for path in v2.rglob("*") if path.is_file()}
    store.save(assets)
    assert before == {path: path.read_bytes() for path in before}
    with pytest.raises(ValueError, match="No forward"):
        v1_to_v2(v2, v2.with_name("downgrade"))


@pytest.mark.parametrize("url", ["https://mirror.test/mod.jar", "https://mirror.test/mod pack.jar", "https://mirror.test:99999/mod.jar"])
def test_v2_catalog_round_trips_an_optional_external_mirror(staged, url):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    store = CatalogStore(v2)
    assets = store.load()
    first = assets.mods_by_id()["mobs-info-github"].versions[0]
    first.external_mirror = ExternalMirror(url="https://mirror.test/mod.jar", sha256="a" * 64)
    store.save(assets)
    history = store.paths("mobs-info-github")[1]
    rows = read_history(history)
    rows[0]["external_mirror"]["url"] = url
    write_history(history, rows)
    assets = store.load()
    original = assets.mods_by_id()["mobs-info-github"]
    mirror = original.versions[0].external_mirror
    assert mirror is not None
    assert mirror.url == url and mirror.sha256 == "a" * 64
    assert bool(mirror.url_error) == (url != "https://mirror.test/mod.jar")
    assert assets.mods_by_id()["mobs-info-curse"].versions[0].external_mirror is None
    store.save(assets)
    assert read_history(history) == rows
    candidate = original.copy(deep=True)
    candidate.side = Side.CLIENT
    store.save_mod(candidate, original=original, assets=assets)
    assert read_history(history) == rows
    assets = store.load()
    original = assets.mods_by_id()["mobs-info-github"]
    candidate = original.copy(deep=True)
    assert candidate.versions[0].external_mirror is not None
    candidate.versions[0].external_mirror.url = "https://mirror.test:bad/new.jar"
    with pytest.raises(ValueError):
        store.save_mod(candidate, original=original, assets=assets)
    assets.update_mod(candidate)
    with pytest.raises(ValueError):
        store.save(assets)
    assert read_history(history) == rows
    candidate.versions[0].external_mirror = ExternalMirror(url="https://mirror.test/fixed.jar")
    store.save_mod(candidate, original=original)
    fixed = store.load().mods_by_id()["mobs-info-github"].versions[0].external_mirror
    assert fixed is not None and fixed.url == "https://mirror.test/fixed.jar"


@pytest.mark.parametrize(
    ("file_kind", "changes", "message"),
    [
        ("mod", {"expected_mirror_platforms": ["curseforge", "curseforge"]}, "distinct mirror platforms"),
        ("version", {"required_mirrors": ["modrinth", "modrinth"]}, "distinct mirror platforms"),
        ("version", {"version_tag": " "}, "version_tag must not be blank"),
        (
            "version",
            {"origin": {"type": "github", "repo": "third/One", "asset_id": 42, "digests": {"sha256": "a" * 64}}, "sha256": "b" * 64},
            "SHA-256 conflicts",
        ),
    ],
)
def test_v2_catalog_rejects_invalid_rows_before_read_or_write(staged, file_kind, changes, message):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    store = CatalogStore(v2)
    document = store.document()
    record = next(mod for mod in document["mods"] if mod["name"] == "Mobs-Info")
    row = record if file_kind == "mod" else record["versions"][0]
    row.update(changes)
    mod_path, history_path, state_path = store.paths("mobs-info-github")
    before = {file: file.read_bytes() for file in (mod_path, history_path, state_path)}
    if "version_tag" in changes:
        record["latest_version"] = changes["version_tag"]

    with pytest.raises(ValueError, match=message):
        store.write_document(document)
    assert all(file.read_bytes() == contents for file, contents in before.items())

    if file_kind == "mod":
        mod_path.write_text(json_text(read_object(mod_path) | changes), encoding="utf-8")
    else:
        history_path.write_text(json_text(row, compact=True), encoding="utf-8")
        if "version_tag" in changes:
            state_path.write_text(json_text(read_object(state_path) | {"latest_version": record["latest_version"]}), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        store.load()


def test_operator_can_add_an_exact_manual_origin_without_network(staged, tmp_path):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    reference = tmp_path / "origin.json"
    reference.write_text(json_text({"type": "modrinth", "project_id": "p", "version_id": "v", "filename": "mod.jar"}), encoding="utf-8")
    result = CliRunner().invoke(cli, ["artifacts", "add-version", str(v2), "mobs-info-github", "manual", "mod.jar", str(reference)])
    assert result.exit_code == 0, result.output
    version = CatalogStore(v2).load().mods_by_id()["mobs-info-github"].get_version("manual")
    assert version is not None and isinstance(version.origin, ModrinthOrigin)
    assert version.origin.filename == "mod.jar" and version.sha256 is None and version.required_mirrors == []
    for url in ("https://", "https:///mod.jar", "https://bad host/mod.jar", "https://example.test:abc/mod.jar", "https://example.test:99999/mod.jar"):
        reference.write_text(json_text({"type": "external", "download_url": url}), encoding="utf-8")
        result = CliRunner().invoke(cli, ["artifacts", "add-version", str(v2), "mobs-info-github", "invalid", "mod.jar", str(reference)])
        assert result.exit_code != 0 and ("HTTP(S) download URL" in result.output or "port" in result.output.lower())
        assert not CatalogStore(v2).load().mods_by_id()["mobs-info-github"].has_version("invalid")
    for tag, url in (("port", "https://example.test:8443/mod.jar"), ("ipv6", "https://[::1]:65535/mod.jar")):
        reference.write_text(json_text({"type": "external", "download_url": url}), encoding="utf-8")
        result = CliRunner().invoke(cli, ["artifacts", "add-version", str(v2), "mobs-info-github", tag, "mod.jar", str(reference)])
        assert result.exit_code == 0, result.output
        version = CatalogStore(v2).load().mods_by_id()["mobs-info-github"].get_version(tag)
        assert version is not None and version.origin is not None and version.origin.download_url == url


def test_mirror_approval_verifies_and_stores_the_same_provider_response(staged, monkeypatch, jar_bytes):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    args = ["artifacts", "mirror", str(v2), "mobs-info-github", "1", "curseforge", "7", "9"]
    assert CliRunner().invoke(cli, args).exit_code == 0
    store = CatalogStore(v2)
    assets = store.load()
    version = assets.mods_by_id()["mobs-info-github"].versions[0]
    version.sha256 = "a" * 64
    store.save(assets)

    payload = jar_bytes(b"different bytes")
    sha1 = hashlib.sha1(payload).hexdigest()
    sha256 = hashlib.sha256(payload).hexdigest()
    metadata_calls = []

    def respond(request):
        if request.url.host == "api.curseforge.com":
            metadata_calls.append(request.url.path)
            assert len(metadata_calls) == 1
            return Response(200, json={"data": {"modId": 7, "id": 9, "downloadUrl": "https://cdn.test/mod.jar", "hashes": [{"algo": 1, "value": sha1}]}})
        return Response(200, content=payload)

    monkeypatch.setenv("CURSEFORGE_API_KEY", "fixture")
    monkeypatch.setattr(artifacts, "AsyncClient", lambda: AsyncClient(transport=MockTransport(respond)))
    operation = ["artifacts", "verify", str(v2), "mobs-info-github", "1", "curseforge", "--approve", "Different build"]
    result = CliRunner().invoke(cli, operation, input="y\n")
    assert result.exit_code == 0, result.output
    mirror = store.load().mods_by_id()["mobs-info-github"].versions[0].platform_files.curseforge
    assert metadata_calls == ["/v1/mods/7/files/9"]
    assert mirror and mirror.digests == {"sha1": sha1}
    assert mirror.approved_difference and mirror.approved_difference.sha256 == sha256
    before = store.paths("mobs-info-github")[1].read_bytes()
    reset = ["artifacts", "reset-mirror", str(v2), "mobs-info-github", "1", "curseforge"]
    assert CliRunner().invoke(cli, reset, input="n\n").exit_code != 0
    assert store.paths("mobs-info-github")[1].read_bytes() == before
    payload = jar_bytes(b"republished mirror")
    sha1 = hashlib.sha1(payload).hexdigest()
    metadata_calls.clear()
    assert "sha1 changed" in CliRunner().invoke(cli, operation, input="y\n").output
    result = CliRunner().invoke(cli, reset, input="y\n")
    assert result.exit_code == 0, result.output
    version = store.load().mods_by_id()["mobs-info-github"].versions[0]
    cleared = version.platform_files.curseforge
    assert cleared and (cleared.project_id, cleared.file_id) == (7, 9)
    assert not cleared.digests and cleared.approved_difference is None and version.sha256 == "a" * 64
    metadata_calls.clear()
    result = CliRunner().invoke(cli, operation, input="y\n")
    assert result.exit_code == 0, result.output
    renewed = store.load().mods_by_id()["mobs-info-github"].versions[0].platform_files.curseforge
    assert renewed and renewed.approved_difference and renewed.approved_difference.sha256 == hashlib.sha256(payload).hexdigest()


def test_native_republication_requires_an_existing_verified_baseline(staged):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    store = CatalogStore(v2)
    before = store.paths("mobs-info-curse")[1].read_bytes()
    args = ["artifacts", "accept-republication", str(v2), "mobs-info-curse", "1"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code != 0 and "no verified SHA-256" in result.output
    result = CliRunner().invoke(cli, [*args, "--reference", "other-file.json"])
    assert result.exit_code != 0 and "No such option" in result.output
    assert store.paths("mobs-info-curse")[1].read_bytes() == before


@pytest.mark.parametrize(
    "outcome",
    [
        "accept",
        "decline",
        "mismatch",
        "missing digest",
        "missing ID",
        "unchanged",
        "missing baseline",
        "renamed",
        "renamed declined",
        "local name",
        "local name declined",
        "browser name",
        "browser wrong repo",
        "browser wrong tag",
        "browser wrong host",
    ],
)
def test_github_republication_checks_exact_asset_bytes_before_confirmation(staged, monkeypatch, outcome, jar_bytes):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    store = CatalogStore(v2)
    history = store.paths("mobs-info-github")[1]
    payload = jar_bytes(b"replacement bytes")
    digest = hashlib.sha256(payload).hexdigest()
    if outcome in {"missing ID", "unchanged", "missing baseline", "renamed", "renamed declined", "local name", "local name declined"}:
        assets = store.load()
        old = assets.mods_by_id()["mobs-info-github"].versions[0]
        assert isinstance(old.origin, GitHubOrigin)
        old.origin.asset_id = None
        filename = "old.jar" if outcome.startswith("renamed") else "replacement.jar"
        if outcome.startswith("local name"):
            filename = "%5Freplacement.jar"
            old.filename = "replacement.jar"
        old.origin.download_url = f"https://github.com/third/One/releases/download/1/{filename}"
        old.sha256 = digest if outcome == "unchanged" else "a" * 64 if outcome == "missing ID" else None
        store.save(assets)
    if outcome.startswith("browser"):
        assets = store.load()
        old = assets.mods_by_id()["mobs-info-github"].versions[0]
        assert isinstance(old.origin, GitHubOrigin)
        old.origin.asset_id = 42
        old.origin.download_url = "https://api.github.com/repos/third/One/releases/assets/42"
        host = "example.test" if outcome == "browser wrong host" else "github.com"
        repo = "third/Other" if outcome == "browser wrong repo" else "third/One"
        tag = "2" if outcome == "browser wrong tag" else "1"
        old.origin.browser_download_url = f"https://{host}/{repo}/releases/download/{tag}/%5Freplacement.jar"
        old.filename = "replacement.jar"
        store.save(assets)
    before = history.read_bytes()
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert request.url.host == "api.github.com"
        if request.url.path.endswith("/tags/1"):
            asset = {"id": 43, "name": "replacement.jar", "created_at": None, "url": str(request.url), "browser_download_url": None}
            if outcome != "missing digest":
                asset["digest"] = f"sha256:{digest}"
            return Response(200, json={"tag_name": "1", "prerelease": False, "assets": [asset]})
        assert request.url.path == "/repos/third/One/releases/assets/43"
        assert request.headers["Accept"] == "application/octet-stream"
        return Response(200, content=b"unexpected bytes" if outcome == "mismatch" else payload)

    monkeypatch.setattr(artifact_service, "get_github_token", lambda: None)
    monkeypatch.setattr(artifacts, "AsyncClient", lambda: AsyncClient(transport=MockTransport(respond)))
    args = ["artifacts", "accept-republication", str(v2), "mobs-info-github", "1"]
    result = CliRunner().invoke(
        cli, args, input="n\n" if outcome in {"decline", "renamed declined", "local name declined"} or outcome.startswith("browser wrong") else "y\n"
    )
    assert calls[0] == "/repos/third/One/releases/tags/1"
    assert len(calls) == (1 if outcome == "missing digest" else 2), result.output
    assert ("Replace the JAR" in result.output) == (
        outcome in {"accept", "decline", "missing ID", "renamed", "renamed declined", "local name", "local name declined"} or outcome.startswith("browser")
    )
    if outcome.startswith("local name") or outcome == "browser name":
        old_details, new_details = result.output.split("\nNew:", 1)
        assert "Remote filename: _replacement.jar" in old_details
        assert "Local filename: replacement.jar" in old_details
        assert ("'asset_id': 42" if outcome == "browser name" else "'asset_id': 'not recorded'") in old_details
        assert "SHA-256: not recorded" in old_details
        assert "None" not in old_details
        assert "'asset_id': 43" in new_details and f"SHA-256: {digest}" in new_details and "Filename: replacement.jar" in new_details
    elif outcome in {"accept", "decline"} or outcome.startswith("browser wrong"):
        assert "Remote filename: not recorded" in result.output
    if outcome in {"accept", "missing ID", "renamed", "local name", "browser name"}:
        assert result.exit_code == 0, result.output
        version = store.load().mods_by_id()["mobs-info-github"].versions[0]
        assert version.sha256 == digest and isinstance(version.origin, GitHubOrigin) and version.origin.asset_id == 43
    else:
        assert result.exit_code != 0
        assert history.read_bytes() == before
        if outcome == "mismatch":
            assert "does not match its metadata" in result.output
        elif outcome == "unchanged":
            assert "has not changed" in result.output
        elif outcome == "missing baseline":
            assert "use artifacts verify" in result.output


@pytest.mark.parametrize("has_release", [True, False])
def test_add_github_mod_persists_v2_history(staged, monkeypatch, has_release):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    monkeypatch.setattr(asset_service, "ROOT_DIR", v2)
    repo = AttributeDict(name="Example", full_name="third/Example", html_url="https://github.com/third/Example", private=False)
    gh_client = Mock(get_repo=AsyncMock(return_value=repo), get_license_from_repo=AsyncMock(return_value=None), get_maven=AsyncMock(return_value=None))

    async def releases(url):
        assert url == "https://api.github.com/repos/third/Example/releases"
        if has_release:
            yield {
                "tag_name": "1",
                "body": "",
                "prerelease": False,
                "assets": [
                    {
                        "id": 42,
                        "name": "example.jar",
                        "created_at": None,
                        "url": f"{url}/assets/42",
                        "browser_download_url": None,
                    }
                ],
            }

    service = asset_service.AssetService(gh_client, Mock(getiter=releases), "GTNewHorizons")
    assert asyncio.run(service.add_github_mod("third/Example")) is not None
    reloaded = CatalogStore(v2).load().mods_by_id()["example"]
    assert reloaded.auto_update is not None and reloaded.auto_update.repo == "third/Example"
    assert [version.version_tag for version in reloaded.versions] == (["1"] if has_release else [])
    has_release = True
    context = Mock(assets=service.assets, asset_service=service)
    host = Mock(data=context, catalog_mod=Mock(return_value=("example", reloaded)), ids_by_name=Mock(return_value={"Example": "example"}))
    monkeypatch.setattr(gui2, "AppContext", lambda _: context)
    monkeypatch.setattr(gui2, "askyesno", lambda *args, **kwargs: True)
    asyncio.run(gui2.GUI2.refresh(host, "mod"))
    assert [version.version_tag for version in CatalogStore(v2).load().get_mod("Example").versions] == ["1"]


def test_manifest_conversion_comparison_and_channel_side(staged, tmp_path):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    assets = CatalogStore(v2).load()
    checkout = tmp_path / "checkout"
    daily = MANIFESTS / "daily.json"
    experimental = MANIFESTS / "experimental.json"
    (checkout / MANIFESTS).mkdir(parents=True)
    data = {"version": "daily", "config": "1", "github_mods": {"Mobs-Info": {"version": "1", "side": "CLIENT"}}, "external_mods": {"Mobs Info": "1"}}
    for path in (daily, experimental):
        (checkout / path).write_text(json_text(data | {"version": path.stem}), encoding="utf-8")
    snapshot = (checkout / experimental).read_bytes()
    output = tmp_path / "output"
    stage_manifests(v2, checkout, output, (daily,))
    assert not (output / experimental).exists() and (checkout / experimental).read_bytes() == snapshot
    converted = read_object(output / daily)
    assert converted["mods"]["mobs-info-github"] == {"version_tag": "1", "side": "CLIENT"}
    assert converted["visible"] is True
    legacy, current = parse_manifest(data), parse_manifest(converted)
    assert ComparisonService(assets).generate_changelog(current, legacy) == {}

    assets.get_mod("Mobs-Info").side = Side.SERVER
    assert current.mods is not None
    del current.mods["mobs-info-curse"]
    service = UpdateService(assets, ReleaseService(GTNHModpack(), assets), AsyncMock())
    generated, _ = asyncio.run(service.update_release("daily", current, update_available=False))
    assert generated.mods is not None
    assert set(generated.mods) == {"mobs-info-github"} and generated.mods["mobs-info-github"].side == Side.CLIENT
    assert "mobs-info-curse" in parse_manifest(read_object(checkout / experimental)).selections(assets)[0]

    (checkout / daily).write_text(json_text(data | {"external_mods": {"Missing Mod": "42"}}), encoding="utf-8")
    dest = tmp_path / "failed"
    with pytest.raises(ValueError, match="Missing Mod"):
        stage_manifests(v2, checkout, dest, (daily, experimental))
    assert not dest.exists()


def test_rolling_keeps_a_selected_manual_origin_without_pinning_the_tracked_origin(staged):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    assets = CatalogStore(v2).load()
    mod = assets.mods_by_id()["mobs-info-github"]
    mod.add_version(GTNHVersion(version_tag="2", origin=ExternalOrigin(download_url="https://example.test/manual.jar")))
    mod.add_version(GTNHVersion(version_tag="3", origin=GitHubOrigin(repo="third/One", asset_id=99)))
    source = {"version": "daily", "schema_version": 2, "visible": True, "config": "1"}
    service = UpdateService(assets, ReleaseService(GTNHModpack(), assets), AsyncMock())
    for selected, expected in (("1", "3"), ("2", "2")):
        release = parse_manifest(source | {"mods": {"mobs-info-github": {"version_tag": selected, "side": "CLIENT"}}})
        generated, _ = asyncio.run(service.update_release("daily", release, update_available=False))
        assert generated.mods is not None and generated.mods["mobs-info-github"].version_tag == expected


@pytest.mark.parametrize(
    ("version", "side", "message"),
    [
        (None, "CLIENT", "github_mods"),
        (True, "CLIENT", "Unsupported manifest schema"),
        (3, "CLIENT", "Unsupported manifest schema"),
        (2, "NONE", "NONE is not an included selection"),
    ],
)
def test_invalid_manifest_does_not_fall_back(version, side, message):
    data = {"version": "daily", "config": "1", "visible": True, "mods": {"a": {"side": side, "version_tag": "1"}}}
    if version is not None:
        data["schema_version"] = version
    with pytest.raises(ValueError, match=message):
        parse_manifest(data)


@pytest.mark.parametrize(
    ("mods", "message"),
    [
        (None, "version"),
        ([], "mods object"),
        ([["a", {"side": "CLIENT", "version_tag": "1"}]], "mods object"),
        ({"example": [["version_tag", "1"], ["side", "CLIENT"]]}, "mod selection object"),
        ({"example": [["version_tag", "1"], ["version_tag", "2"], ["side", "CLIENT"]]}, "mod selection object"),
    ],
)
def test_manifest_requires_real_v2_release_name_and_mod_map(mods, message):
    base = {"schema_version": 2, "visible": True, "config": "1", "mods": {}}
    with pytest.raises(ValueError, match=message):
        parse_manifest(base if mods is None else base | {"version": "daily", "mods": mods})
    assert parse_manifest(base | {"version": "daily"}).mods == {}


def test_cutover_only_converts_tracked_files(staged, tmp_path):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    root, output = tmp_path / "checkout", tmp_path / "output"
    folder = root / MANIFESTS
    folder.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    source = {"version": "2.8.4", "config": "1", "github_mods": {"Mobs-Info": "missing-tag"}, "external_mods": {}}
    for name in ("2.8.4", "extra"):
        (folder / f"{name}.json").write_text(json_text(source | {"version": name}), encoding="utf-8")
    (root / "gtnh-modpack.json").write_text(json_text({"releases": ["2.8.4", "2.9.0-RC-2-CF"]}), encoding="utf-8")
    git = ["git", "-C", str(root), "-c", "user.email=fixture@example.test", "-c", "user.name=Fixture"]
    subprocess.run([*git, "add", (MANIFESTS / "2.8.4.json").as_posix(), "gtnh-modpack.json"], check=True)
    subprocess.run([*git, "commit", "-qm", "Pin the migration inputs"], check=True)
    (folder / "2.8.4.json").write_text("{}", encoding="utf-8")
    (root / "gtnh-modpack.json").write_text("{}", encoding="utf-8")
    subprocess.run([*git, "add", (MANIFESTS / "extra.json").as_posix()], check=True)
    result = stage_manifests(v2, root, output, (), cutover=True)
    assert result["source_commit"] == subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    assert "missing-tag" in result["missing_tags"][0]
    assert read_object(output / MANIFESTS / "2.8.4.json")["visible"] is True
    assert not (output / MANIFESTS / "extra.json").exists()
    assert read_object(output / "gtnh-modpack.json")["releases"] == ["2.8.4"]


def test_manual_catalog_command_reports_staging_not_installation(staged):
    v1, v2 = staged
    result = CliRunner().invoke(cli, ["v1-to-v2", str(v1), str(v2)])
    assert result.exit_code == 0, result.output
    assert "nothing installed in the checkout" in result.output and '"installed": false' in result.output
    assert str(v2) in result.stderr
    assert CatalogStore(v1).schema()["schema_version"] == 1
    assert CatalogStore(v2).schema()["schema_version"] == 2


def test_legacy_manifest_is_rewritten_only_on_save(staged, tmp_path, monkeypatch):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    assets = CatalogStore(v2).load()
    monkeypatch.setattr(gtnh_release, "RELEASE_MANIFEST_DIR", tmp_path)
    manifest = tmp_path / "daily.json"
    original = json_text({"version": "daily", "config": "1", "github_mods": {"Mobs-Info": "1"}, "external_mods": {}}).encode()
    manifest.write_bytes(original)
    release = gtnh_release.load_release("daily", tmp_path)
    assert release is not None and release.mods is None
    assert manifest.read_bytes() == original
    assert gtnh_release.save_release(release, assets, update=True)
    converted = read_object(manifest)
    assert converted["schema_version"] == 2
    assert converted["mods"] == {"mobs-info-github": {"version_tag": "1", "side": "BOTH"}}


@pytest.mark.parametrize("manifest_state", ["valid", "missing mod", "malformed"])
@pytest.mark.parametrize("failure", [None, "write error"])
@pytest.mark.parametrize("source_schema", [0, 1])
def test_migrate_installs_only_catalog_data(staged, tmp_path, monkeypatch, failure, source_schema, manifest_state):
    root = tmp_path / "checkout"
    path = MANIFESTS / "daily.json"
    (root / MANIFESTS).mkdir(parents=True)
    legacy = root / "gtnh-assets.json"
    shutil.copyfile(staged[0].parent / "v0.json", legacy)
    index = root / "gtnh-modpack.json"
    index.write_text(json_text({"releases": ["daily", "2.9.0-RC-2-CF"]}), encoding="utf-8")
    manifest = root / path
    name = "Unknown Mod" if manifest_state == "missing mod" else "Mobs-Info"
    manifest.write_text(
        json_text({"version": "daily", "config": "1", "github_mods": {name: "missing-tag"}, "external_mods": {}}),
        encoding="utf-8",
    )
    git = ["git", "-C", str(root), "-c", "user.email=fixture@example.test", "-c", "user.name=Fixture"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "config", "core.autocrlf", "false"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "Commit the migration inputs"], check=True)
    if source_schema == 1:
        legacy.unlink()
        for name in ("catalog", "automated-builds-metadata"):
            shutil.copytree(staged[0] / name, root / name)
    untracked = root / MANIFESTS / "untracked.json"
    untracked.write_bytes(b"not a release\n")
    if manifest_state == "malformed":
        manifest.write_bytes(b"local changes\n")
    if failure == "write error":
        rename = Path.rename

        def fail_install(self, target):
            if target == root / "automated-builds-metadata" and self.parent.name == "2":
                raise OSError("Simulated install error")
            return rename(self, target)

        monkeypatch.setattr(Path, "rename", fail_install)

    def snapshot():
        return {file: file.read_bytes() for file in root.rglob("*") if file.is_file() and ".git" not in file.relative_to(root).parts}

    before = snapshot()
    monkeypatch.chdir(root)
    result = CliRunner().invoke(cli, ["migrate"])
    assert not list(root.glob(".migration-*"))
    assert untracked.read_bytes() == before[untracked]
    assert manifest.read_bytes() == before[manifest]
    assert index.read_bytes() == before[index]
    if failure:
        assert result.exit_code != 0 and "Simulated install error" in result.output
        assert snapshot() == before
    else:
        assert result.exit_code == 0, result.output
        assert '"installed": true' in result.output and '"manifests_changed": false' in result.output
        assert f'"source_schema": {source_schema}' in result.output
        assert not legacy.exists()
        assert CatalogStore(root).schema()["schema_version"] == 2
        assert read_object(root / "automated-builds-metadata/daily.json") == {"latest": 4, "latest_successful": 3}
        after = snapshot()
        repeat = CliRunner().invoke(cli, ["migrate"])
        assert repeat.exit_code == 0 and '"changed": false' in repeat.output
        assert snapshot() == after


@pytest.mark.parametrize("change", [None, "config", "tag", "side", "unknown mod"])
def test_daily_skip_compares_v1_and_v2_selections(staged, monkeypatch, change):
    v1, v2 = staged
    v1_to_v2(v1, v2)
    (v2 / MANIFESTS).mkdir(parents=True)
    legacy = {"version": "previous_daily", "config": "1", "github_mods": {"Mobs-Info": "1"}, "external_mods": {}}
    current = {
        "schema_version": 2,
        "version": "daily",
        "config": "2" if change == "config" else "1",
        "visible": True,
        "mods": {
            "unknown" if change == "unknown mod" else "mobs-info-github": {
                "version_tag": "2" if change == "tag" else "1",
                "side": "SERVER" if change == "side" else "BOTH",
            }
        },
    }
    for release in (legacy, current):
        (v2 / MANIFESTS / f"{release['version']}.json").write_text(json_text(release), encoding="utf-8")

    path = Path(__file__).resolve().parents[1] / ".github/workflows/daily-modpack-build.yml"
    jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
    check = next(step for step in jobs["build"]["steps"] if step.get("id") == "release-changes")
    assert "!inputs.force_new_build" in check["if"]
    assert all("unchanged != 'true'" in jobs[name]["if"] for name in ("test", "accept", "notify-status"))
    assert "!inputs.dry-run" in jobs["cancel-unchanged"]["if"]
    output = v2 / "output"
    monkeypatch.chdir(v2)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    code = compile(check["run"], str(path), "exec")
    if change == "unknown mod":
        with pytest.raises(ValueError, match="catalog ID 'unknown' not found"):
            exec(code, {})
    else:
        exec(code, {})
    assert output.exists() == (change is None)
    if output.exists():
        assert output.read_text(encoding="utf-8") == "unchanged=true\n"


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is installed on the GitHub Actions runner")
def test_workflow_summary_reads_v1_and_v2():
    script = Path(__file__).resolve().parents[1] / "scripts" / "manifest_summary.jq"
    for data, expected in (
        ('{"github_mods":{"First":{"version":"1","side":"CLIENT"}},"external_mods":{"Second":"2"}}', "| Second | 2 | default |"),
        ('{"schema_version":2,"mods":{"first":{"version_tag":"3","side":"SERVER"}}}', "| first | 3 | SERVER |"),
    ):
        output = subprocess.check_output(["jq", "-r", "-f", str(script)], input=data, text=True)
        assert expected in output
