import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from httpx import AsyncClient, MockTransport, Response

from daxxl.defs import VersionableType
from daxxl.models.artifact import GitHubOrigin, GitHubTracking
from daxxl.models.gtnh_version import GTNHVersion, get_asset, version_from_release
from daxxl.models.mod_info import GTNHModInfo
from daxxl.services.artifact_service import ArtifactService, RepublicationError
from daxxl.services.asset_service import AssetService
from daxxl.utils import AttributeDict


def github_release(tag, names):
    return AttributeDict(
        tag_name=tag,
        body="",
        prerelease=tag.endswith("-dev"),
        assets=[
            {
                "id": index,
                "name": name,
                "created_at": None,
                "url": f"https://api.github.com/repos/owner/Mod/releases/assets/{index}",
                "browser_download_url": f"https://github.com/owner/Mod/releases/download/{tag}/{name}",
                "digest": "sha256:" + "a" * 64,
            }
            for index, name in enumerate(names, 1)
        ],
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("tag", "filename", "excluded"),
    [
        ("2.1.3-beta", "holoinventory-1.7.10-2.1.3-beta-GTNH.jar", ["holoinventory-1.7.10-2.1.3-beta-GTNH-src.jar"]),
        ("1.17", "Avaritia-1.17.jar", ["Avaritia-1.17-deobf.jar"]),
        ("1.8.9.14-GTNH", "TConstruct-1.7.10-1.8.9.14-GTNH.jar", ["TConstruct-1.7.10-1.8.9.14-GTNHdeobf.jar"]),
        ("1.8.9.15-GTNH", "TConstruct-1.7.10-1.8.9-GTNH.build15.jar", ["TConstruct-1.7.10-1.8.9-GTNH.build15-lib.jar"]),
        ("1.4.17", "guidenh-1.4.17.jar", ["guidenh-1.4.17-dev-preshadow.jar", "guidenh-1.4.17-predowngrade.jar"]),
        ("1.13.9-GTNH", "OpenBlocks-1.13.9-GTNH.jar", ["OpenBlocks-1.13.9-GTNH-api-predowngrade.jar", "OpenBlocks-1.13.9-GTNH-api.jar"]),
        ("1-dev", "mod-1-dev.jar", ["mod-1-dev-dev.jar", "mod-1-dev-dev-preshadow.jar", "mod-1-dev-sources.jar"]),
    ],
)
def test_runtime_jar_selection_ignores_build_artifacts_and_preserves_extras(tag, filename, excluded, reverse):
    extras = ["mod-forgePatches.jar", "mod-multimc.zip", "mod-curse.zip", "version.json"]
    release = github_release(tag, [*excluded, filename, *extras])
    if reverse:
        release.assets.reverse()
    version = version_from_release(release, VersionableType.mod, repo="owner/Mod")
    assert version is not None and version.filename == filename
    assert isinstance(version.origin, GitHubOrigin)
    assert version.origin.asset_id == len(excluded) + 1
    assert {asset.filename for asset in version.extra_assets} == set(extras)


def test_release_with_only_build_artifacts_has_no_primary_jar():
    release = github_release("1", ["mod-1-dev-preshadow.jar", "mod-1-predowngrade.jar", "mod-1-src.jar", "version.json"])
    primary, extras = get_asset(release, VersionableType.mod, reject_ambiguous=True)
    assert primary is None and [asset.name for asset in extras] == ["version.json"]


@pytest.mark.parametrize("reference", ["id", "api URL", "browser URL"])
def test_refresh_preserves_recorded_jar_in_multi_mod_release_and_checks_its_digest(reference):
    release = github_release("1", ["mod-1.jar", "addon-1.jar", "version.json"])
    selected = release.assets[1]
    fields = {"asset_id": selected["id"]} if reference == "id" else {"download_url": selected["url" if reference == "api URL" else "browser_download_url"]}
    old = GTNHVersion(version_tag="1", filename=selected["name"], origin=GitHubOrigin(repo="owner/Mod", **fields), sha256="a" * 64)
    mod = GTNHModInfo(name="Mod", latest_version="1", auto_update=GitHubTracking(repo="owner/Mod"), versions=[old])
    service = object.__new__(AssetService)
    service.gh = Mock()

    async def releases(url):
        yield github_release("2", ["mod-2-dev-preshadow.jar", "mod-2.jar"])
        yield release

    service.gh.getiter = releases
    original = old.copy(deep=True)
    assert asyncio.run(service.update_tracked_mod(mod))
    assert mod.get_version("1") == original
    added = mod.get_version("2")
    assert added is not None and added.filename == "mod-2.jar"
    before = mod.copy(deep=True)
    selected["digest"] = "sha256:" + "b" * 64
    with pytest.raises(RepublicationError):
        asyncio.run(service.update_tracked_mod(mod))
    assert mod == before


@pytest.mark.parametrize("reference", ["id", "api URL", "browser URL"])
def test_recorded_deobf_cannot_override_production_filter_or_silently_change_origin(reference):
    release = github_release("1", ["mod-1.jar", "mod-1deobf.jar"])
    selected = release.assets[1]
    fields = {"asset_id": selected["id"]} if reference == "id" else {"download_url": selected["url" if reference == "api URL" else "browser_download_url"]}
    origin = GitHubOrigin(repo="owner/Mod", **fields)
    old = GTNHVersion(version_tag="1", filename=selected["name"], origin=origin, sha256="b" * 64)
    candidate = version_from_release(release, VersionableType.mod, repo="owner/Mod", recorded_origin=origin)
    assert candidate is not None and candidate.filename == "mod-1.jar"
    mod = GTNHModInfo(name="Mod", latest_version="1", auto_update=GitHubTracking(repo="owner/Mod"), versions=[old])
    original = mod.copy(deep=True)
    service = object.__new__(AssetService)
    service.gh = Mock()

    async def releases(url):
        yield release

    service.gh.getiter = releases
    with pytest.raises(RepublicationError):
        asyncio.run(service.update_tracked_mod(mod))
    assert mod == original
    release.assets.pop(0)
    assert version_from_release(release, VersionableType.mod, repo="owner/Mod", recorded_origin=origin) is None


@pytest.mark.parametrize("recorded", [False, True])
def test_multiple_runtime_jars_without_matching_identity_remain_ambiguous(recorded):
    release = github_release("1", ["mod-1.jar", "addon-1.jar"])
    origin = GitHubOrigin(repo="owner/Mod", asset_id=99, download_url=release.assets[1]["browser_download_url"]) if recorded else None
    with pytest.raises(ValueError, match="Ambiguous primary JAR"):
        version_from_release(release, VersionableType.mod, repo="owner/Mod", recorded_origin=origin)


@pytest.mark.parametrize("recorded_filename", ["addon-1.jar", "mod-1deobf.jar"])
def test_republication_checks_the_selected_production_jar(monkeypatch, recorded_filename):
    release = github_release("1", ["mod-1.jar", recorded_filename, "version.json"])
    old = GTNHVersion(version_tag="1", origin=GitHubOrigin(repo="owner/Mod", asset_id=2), filename=recorded_filename, sha256="b" * 64)
    original = old.copy(deep=True)
    mod = GTNHModInfo(name="Mod", latest_version="1", versions=[old])
    monkeypatch.setattr("daxxl.services.artifact_service.get_github_token", lambda: None)
    observed = AsyncMock(return_value="a" * 64)

    async def run():
        async with AsyncClient(transport=MockTransport(lambda request: Response(200, json=release))) as client:
            service = ArtifactService(client)
            monkeypatch.setattr(service, "observed_platform_hash", observed)
            return await service.republication(mod, old)

    candidate, _ = asyncio.run(run())
    expected_id, expected_filename = (2, recorded_filename) if recorded_filename == "addon-1.jar" else (1, "mod-1.jar")
    assert isinstance(candidate.origin, GitHubOrigin) and candidate.origin.asset_id == expected_id
    assert candidate.filename == expected_filename and candidate.sha256 == "a" * 64
    assert [asset.filename for asset in candidate.extra_assets] == ["version.json"]
    observed.assert_awaited_once()
    assert old == original
