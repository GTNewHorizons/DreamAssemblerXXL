import asyncio
import hashlib
from io import BytesIO
from json import loads
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pytest
from httpx import AsyncClient, MockTransport, Response

from daxxl.assembler.platforms.curse import CurseAssembler
from daxxl.cli import assemble_custom, assemble_release
from daxxl.defs import Side
from daxxl.models.artifact import (
    ApprovedDifference,
    CurseForgeFile,
    CurseForgeOrigin,
    ExternalOrigin,
    GitHubOrigin,
    GitHubTracking,
    ModrinthFileReference,
    PlatformFiles,
)
from daxxl.models.gtnh_modpack import GTNHModpack
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.mod_info import GTNHModInfo
from daxxl.services import artifact_service, download_service
from daxxl.services.artifact_service import ArtifactService, IntegrityError, RepublicationError, UnverifiedOriginChange
from daxxl.services.asset_service import AssetService


def test_cli_assembly_verifies_before_using_cache_and_custom_only_builds_its_outputs(monkeypatch):
    release = Mock()
    context = Mock()
    context.release_service.get_release.return_value = release
    context.downloader.download_release = AsyncMock(side_effect=IntegrityError("wrong cached JAR"))
    assembler = Mock(assemble_zip=AsyncMock(), assemble_prism=AsyncMock())
    create = Mock(return_value=assembler)
    monkeypatch.setattr(assemble_release, "AppContext", Mock(return_value=context))
    monkeypatch.setattr(assemble_release, "ReleaseAssemblerController", create)
    monkeypatch.setattr(assemble_custom, "AppContext", Mock(return_value=context))
    release_callback = assemble_release.assemble_release.callback
    custom_callback = assemble_custom.assemble_custom.callback
    assert release_callback is not None and custom_callback is not None
    with pytest.raises(IntegrityError, match="wrong cached JAR"):
        asyncio.run(release_callback(Side.CLIENT, "2.9.1", False))
    create.assert_not_called()
    context.downloader.download_release.assert_awaited_once_with(release)
    context.downloader.download_release.reset_mock(side_effect=True)
    asyncio.run(custom_callback("2.9.1"))
    context.downloader.download_release.assert_awaited_once_with(release)
    assert [args.args[0] for args in assembler.assemble_zip.await_args_list] == [Side.SERVER, Side.SERVER_JAVA9]
    assert [args.args[0] for args in assembler.assemble_prism.await_args_list] == [Side.CLIENT, Side.CLIENT_JAVA9]
    assert [call[0] for call in assembler.method_calls] == ["assemble_zip", "assemble_zip", "assemble_prism", "assemble_prism"]


def test_corrupt_cache_is_removed_and_never_replaced_with_invalid_bytes(tmp_path, monkeypatch):
    target = tmp_path / "mod.jar"
    monkeypatch.setattr(download_service, "get_asset_version_cache_location", lambda *_: target)
    digest = hashlib.sha256(b"valid").hexdigest()
    version = GTNHVersion(version_tag="1", filename=target.name, origin=ExternalOrigin(download_url="https://example.test/mod"), sha256=digest)
    mod = GTNHModInfo(name="mod", latest_version="1", versions=[version])
    payload = b"valid"
    calls = []

    def respond(request):
        assert not target.exists()
        calls.append(str(request.url))
        return Response(200, content=payload)

    async def download():
        async with AsyncClient(transport=MockTransport(respond)) as client:
            service = download_service.DownloadService(client, Mock())
            return await service.download_asset(mod)

    target.write_bytes(b"corrupt")
    assert asyncio.run(download()) == target and target.read_bytes() == b"valid"
    assert len(calls) == 1
    target.write_bytes(b"corrupt")
    payload = b"invalid"
    assert asyncio.run(download()) is None
    assert len(calls) == 3 and not target.exists() and mod.versions[0].sha256 == digest


@pytest.mark.parametrize("outcome", ["match", "cached match", "mismatch", "no digest", "bad digest", "wrong asset", "api failure", "legacy URL"])
def test_github_first_download_checks_the_exact_asset(tmp_path, monkeypatch, outcome):
    target = tmp_path / "mod.jar"
    monkeypatch.setattr(download_service, "get_asset_version_cache_location", lambda *_: target)
    monkeypatch.setattr(artifact_service, "get_github_token", lambda: None)
    payload = b"provider file"
    digest = hashlib.sha256(payload).hexdigest()
    origin = GitHubOrigin(
        repo="vendor/Repo",
        asset_id=None if outcome == "legacy URL" else 42,
        download_url="https://github.com/vendor/Repo/releases/download/1/mod%20file.jar",
    )
    mod = GTNHModInfo(name="mod", latest_version="1", versions=[GTNHVersion(version_tag="1", filename=target.name, origin=origin)])
    requests = []
    save = Mock()
    asset_path = "/repos/vendor/Repo/releases/assets/42"
    tag_path = "/repos/vendor/Repo/releases/tags/1"
    if outcome == "cached match":
        target.write_bytes(payload)
    elif outcome == "no digest":
        target.write_bytes(b"unknown cache entry")

    def respond(request):
        path, accept = request.url.path, request.headers["accept"]
        requests.append((path, accept))
        assert request.url.host == "api.github.com"
        if path == tag_path:
            assert outcome == "legacy URL"
            return Response(200, json={"tag_name": "1", "assets": [{"id": 42, "name": "mod file.jar"}, {"id": 41, "name": "other.jar"}]})
        assert path == asset_path
        if accept == "application/vnd.github+json":
            if outcome == "api failure":
                return Response(403)
            metadata: dict[str, int | str] = {"id": 100 if outcome == "wrong asset" else 42}
            if outcome != "no digest":
                metadata["digest"] = "" if outcome == "bad digest" else f"sha256:{digest}"
            return Response(200, json=metadata)
        assert accept == "application/octet-stream"
        return Response(200, content=b"wrong file" if outcome == "mismatch" else payload)

    async def download():
        async with AsyncClient(transport=MockTransport(respond)) as client:
            return await download_service.DownloadService(client, Mock(), save=save).download_asset(mod)

    result = asyncio.run(download())
    json_accept = "application/vnd.github+json"
    expected_requests = [(asset_path, json_accept)]
    if outcome == "legacy URL":
        expected_requests.insert(0, (tag_path, json_accept))
    rejected = outcome in {"bad digest", "wrong asset", "api failure"}
    downloads = 0 if rejected or outcome == "cached match" else 2 if outcome == "mismatch" else 1
    assert requests == expected_requests + [(asset_path, "application/octet-stream")] * downloads
    if rejected or outcome == "mismatch":
        assert result is None and not target.exists() and mod.versions[0].sha256 is None
        save.assert_not_called()
    else:
        assert result == target and target.read_bytes() == payload and mod.versions[0].sha256 == digest
        save.assert_called_once_with()


def test_curseforge_first_download_resolves_the_exact_file(tmp_path, monkeypatch):
    target = tmp_path / "mod.jar"
    monkeypatch.setattr(download_service, "get_asset_version_cache_location", lambda *_: target)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CURSEFORGE_API_KEY", raising=False)
    payload = b"provider-file"
    origin = CurseForgeOrigin(project_id=7, file_id=9, download_url="https://old.test/mod.jar")
    mod = GTNHModInfo(name="mod", latest_version="1", versions=[GTNHVersion(version_tag="1", filename=target.name, origin=origin)])
    requested = []

    def respond(request):
        requested.append(request.url.host)
        if request.url.host == "api.curseforge.com":
            assert request.url.path == "/v1/mods/7/files/9" and request.headers["x-api-key"] == "fixture"
            return Response(
                200,
                json={
                    "data": {
                        "modId": 7,
                        "id": 9,
                        "downloadUrl": "https://cdn.test/mod.jar",
                        "hashes": [
                            {"algo": 1, "value": hashlib.sha1(payload).hexdigest()},
                        ],
                    }
                },
            )
        assert request.url.host == "cdn.test" and "x-api-key" not in request.headers
        return Response(200, content=payload)

    async def download():
        async with AsyncClient(transport=MockTransport(respond)) as client:
            return await download_service.DownloadService(client, Mock()).download_asset(mod)

    assert asyncio.run(download()) is None
    assert not requested and mod.versions[0].sha256 is None
    monkeypatch.setenv("CURSEFORGE_API_KEY", "fixture")
    assert asyncio.run(download()) == target
    assert target.read_bytes() == payload and mod.versions[0].sha256 == hashlib.sha256(payload).hexdigest()
    monkeypatch.delenv("CURSEFORGE_API_KEY")
    assert asyncio.run(download()) == target
    assert requested == ["api.curseforge.com", "cdn.test"]


def test_reads_exact_platform_file_and_approval_does_not_transfer(monkeypatch):
    monkeypatch.setenv("CURSEFORGE_API_KEY", "fixture")
    payload = b"native"
    ref = CurseForgeFile(project_id=7, file_id=9)
    mr = ModrinthFileReference(project_id="p", version_id="v", filename="mod.jar")
    version = GTNHVersion(
        version_tag="1",
        sha256=hashlib.sha256(b"reference").hexdigest(),
        platform_files=PlatformFiles(curseforge=ref, modrinth=mr),
    )

    def respond(request):
        if request.url.host == "api.curseforge.com":
            assert request.url.path == "/v1/mods/7/files/9" and request.headers["x-api-key"] == "fixture"
            return Response(
                200,
                json={
                    "data": {
                        "modId": 7,
                        "id": 9,
                        "downloadUrl": "https://cdn.test/mod",
                        "hashes": [
                            {"algo": 1, "value": hashlib.sha1(payload).hexdigest()},
                        ],
                    }
                },
            )
        if request.url.host == "api.modrinth.com":
            assert request.url.path == "/v2/version/v"
            return Response(
                200,
                json={
                    "project_id": "p",
                    "id": "v",
                    "files": [
                        {"filename": "other.jar", "url": "https://cdn.test/wrong", "hashes": {}},
                        {
                            "filename": "mod.jar",
                            "url": "https://cdn.test/mod",
                            "hashes": {
                                "sha1": hashlib.sha1(payload).hexdigest(),
                                "sha512": hashlib.sha512(payload).hexdigest(),
                            },
                        },
                    ],
                },
            )
        assert request.url.path == "/mod" and "x-api-key" not in request.headers
        return Response(200, content=payload)

    async def run():
        nonlocal payload
        async with AsyncClient(transport=MockTransport(respond)) as client:
            service = ArtifactService(client)
            for target in ("curseforge", "modrinth"):
                with pytest.raises(IntegrityError, match="differs"):
                    await service.export_reference(version, target)
            assert version.platform_files.curseforge is not None
            version.platform_files.curseforge.approved_difference = ApprovedDifference(sha256=hashlib.sha256(payload).hexdigest(), reason="Separate build")
            assert await service.export_reference(version, "curseforge") == version.platform_files.curseforge
            payload = b"updated"
            with pytest.raises(IntegrityError, match="approved file changed"):
                await service.export_reference(version, "curseforge")
            assert await service.export_reference(GTNHVersion(version_tag="1", required_mirrors=["modrinth"]), "curseforge") is None
            with pytest.raises(IntegrityError, match="reference missing"):
                await service.export_reference(GTNHVersion(version_tag="1", required_mirrors=["modrinth"]), "modrinth")

    asyncio.run(run())


def test_tracking_third_party_checks_republication_without_replacing_any_rows():
    repo = "vendor/Repo"
    service = object.__new__(AssetService)
    service.gh = Mock()
    existing = GTNHVersion(version_tag="1", origin=GitHubOrigin(repo=repo, asset_id=10), sha256="a" * 64)
    manual = GTNHVersion(version_tag="2", origin=ExternalOrigin(download_url="https://example.test/manual.jar"))
    mod = GTNHModInfo(
        name="Mod",
        latest_version="2",
        auto_update=GitHubTracking(repo=repo),
        expected_mirror_platforms=["curseforge"],
        versions=[existing, manual],
    )
    expected_manual = manual.copy(deep=True)
    first = 10
    digest = "sha256:" + "a" * 64
    ambiguous = False

    async def releases(url):
        assert url == f"https://api.github.com/repos/{repo}/releases"
        for tag, asset_id in (("3", 30), ("2", 20), ("1", first)):
            asset = {
                "id": asset_id,
                "name": f"{tag}.jar",
                "created_at": None,
                "url": f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}",
                "browser_download_url": f"https://github.com/{repo}/releases/download/{tag}/mod.jar",
                "digest": digest,
            }
            yield {"tag_name": tag, "body": "", "prerelease": False, "assets": [asset, asset | {"name": "other.jar"}] if ambiguous else [asset]}

    service.gh.getiter = releases
    first = 11
    with pytest.raises(RepublicationError):
        asyncio.run(service.update_tracked_mod(mod))
    assert [v.version_tag for v in mod.versions] == ["1", "2"]
    digest = None
    with pytest.raises(UnverifiedOriginChange, match="supplied no SHA-256"):
        asyncio.run(service.update_tracked_mod(mod))
    assert [v.version_tag for v in mod.versions] == ["1", "2"]
    digest = "sha256:" + "a" * 64
    first = 10
    ambiguous = True
    with pytest.raises(ValueError, match="Ambiguous"):
        asyncio.run(service.update_tracked_mod(mod))
    ambiguous = False
    assert asyncio.run(service.update_tracked_mod(mod))
    assert mod.versions[-1].required_mirrors == ["curseforge"]
    assert mod.versions[1] == expected_manual
    assert mod.versions[0].required_mirrors == []


def test_curseforge_uses_only_verified_ids_and_leaves_old_archive_on_blockers(tmp_path, monkeypatch):
    output = tmp_path / "pack.zip"
    output.write_bytes(b"old archive")
    native = CurseForgeFile(project_id=7, file_id=9)
    assets = [
        (GTNHModInfo(name=name, latest_version="1"), GTNHVersion(version_tag="1", origin=ExternalOrigin(download_url=f"https://example.test/{name}.jar")))
        for name in ("native", "local")
    ]
    artifacts = Mock()
    artifacts.export_reference = AsyncMock(side_effect=[native, None])
    downloader = Mock(artifacts=artifacts, download_asset=AsyncMock(return_value=tmp_path / "local.jar"))
    context = Mock(downloader=downloader, mod_pack=GTNHModpack())
    release = Mock(version="2.9.1")
    assembler = CurseAssembler(context, release)
    monkeypatch.setattr(assembler, "get_mods", lambda side: assets)
    monkeypatch.setattr(assembler, "get_archive_path", lambda side: output)
    monkeypatch.setattr(assembler, "load_lwjgl3ify_files", lambda side: ({}, {}))

    asyncio.run(assembler.check_platform_files(Side.CLIENT_JAVA9))
    with ZipFile(BytesIO(), "w") as archive:
        assembler.generate_meta_data(Side.CLIENT_JAVA9, archive, {})
        assert loads(archive.read("manifest.json"))["files"] == [{"projectID": 7, "fileID": 9, "required": True, "isLocked": False}]
    assert [mod.name for mod, _ in assembler.get_override_mods(Side.CLIENT_JAVA9)] == ["local"]

    artifacts.export_reference.side_effect = [IntegrityError("first missing"), IntegrityError("second differs")]
    with pytest.raises(ValueError, match=r"(?s)native 1: first missing.*local 1: second differs"):
        asyncio.run(assembler.assemble(Side.CLIENT_JAVA9))
    assert output.read_bytes() == b"old archive"
