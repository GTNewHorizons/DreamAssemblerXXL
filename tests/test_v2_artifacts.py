import asyncio
import errno
import hashlib
import threading
from io import BytesIO, TextIOWrapper
from json import loads
from lzma import LZMAError
from unittest.mock import AsyncMock, Mock
from zipfile import ZIP_BZIP2, ZIP_LZMA, ZipFile

import pytest
import structlog
from httpx import AsyncClient, ConnectError, MockTransport, Response

from daxxl.assembler.downloader import get_asset_version_cache_location
from daxxl.assembler.platforms import curse
from daxxl.assembler.platforms.curse import CurseAssembler
from daxxl.cli import assemble_custom, assemble_release
from daxxl.defs import Side
from daxxl.gtnh_logger import get_logger
from daxxl.models.artifact import (
    ApprovedDifference,
    CurseForgeFile,
    CurseForgeOrigin,
    ExternalMirror,
    ExternalOrigin,
    GitHubOrigin,
    GitHubTracking,
    ModrinthFileReference,
    ModrinthOrigin,
    PlatformFiles,
)
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_modpack import GTNHModpack
from daxxl.models.gtnh_release import GTNHRelease, Selection
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.mod_info import GTNHModInfo
from daxxl.services import artifact_service, download_service
from daxxl.services.artifact_service import ArtifactService, IntegrityError, RepublicationError, UnverifiedOriginChange
from daxxl.services.asset_service import AssetService


def test_release_download_waits_for_all_tasks_before_reporting_failure(tmp_path, monkeypatch):
    config = {"name": "Config", "repo_url": "https://example.test", "latest_version": "1", "versions": [{"version_tag": "1"}]}
    assets = AvailableAssets.parse_obj(
        {"config": config, "translations": config, "mods": [GTNHModInfo(name="Mod", latest_version="1", versions=[GTNHVersion(version_tag="1")])]}
    )
    assets.add_mod(GTNHModInfo(name="Good", latest_version="1", versions=[GTNHVersion(version_tag="1")]))
    release = GTNHRelease(version="A", config="1", mods={key: Selection(version_tag="1", side=Side.CLIENT) for key in assets.mods_by_id()})

    async def run():
        started, finish = asyncio.Event(), asyncio.Event()
        save = Mock()
        service = download_service.DownloadService(Mock(), assets, save=save)
        completed = []

        async def download(asset, *args, **kwargs):
            if asset.name == "Mod":
                await started.wait()
                raise PermissionError("locked curse.zip.part")
            if asset.name == "Good":
                kwargs["pending_hashes"].append((asset.name, asset.versions[0], "a" * 64))
                return tmp_path / "good.jar"
            started.set()
            await finish.wait()
            completed.append(asset.name)
            return tmp_path / "config.zip"

        monkeypatch.setattr(service, "download_asset", download)
        task = asyncio.create_task(service.download_release(release, ignore_translations=True))
        await started.wait()
        try:
            done, _ = await asyncio.wait({task}, timeout=0.01)
            assert not done
        finally:
            finish.set()
            with pytest.raises(download_service.ReleaseDownloadError, match="locked curse.zip.part") as error:
                await task
        assert completed == ["Config"] and ("mod", "1") in error.value.blockers
        assert error.value.verified_hashes == {("good", "1"): "a" * 64}
        assert assets.get_mod("Good").versions[0].sha256 is None
        save.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252", "ascii"])
@pytest.mark.parametrize("failed", [False, True])
def test_console_encoding_preserves_download_results(tmp_path, monkeypatch, jar_bytes, encoding, failed):
    monkeypatch.setattr("daxxl.assembler.downloader.CACHE_DIR", tmp_path)
    config = {
        "name": "Config",
        "repo_url": "https://example.test",
        "latest_version": "1",
        "versions": [{"version_tag": "1", "filename": "config.zip", "download_url": "https://example.test/config.zip"}],
    }
    translations = config | {
        "name": "Translations",
        "versions": [{"version_tag": "1", "filename": "translations.zip", "download_url": "https://example.test/translations.zip"}],
    }
    assets = AvailableAssets.parse_obj({"config": config, "translations": translations, "mods": []})
    release = GTNHRelease(version="A", config="1", mods={})
    payload = jar_bytes()
    requests, progress, errors = [], [], []

    def respond(request):
        requests.append(request.url.path)
        return Response(404 if failed and request.url.path == "/config.zip" else 200, content=payload)

    async def run():
        async with AsyncClient(transport=MockTransport(respond)) as client:
            service = download_service.DownloadService(client, assets)
            for _ in range(2):
                result = service.download_release(
                    release, download_callback=lambda _, message: progress.append(message), error_callback=errors.append, refresh_translations=False
                )
                if failed:
                    with pytest.raises(download_service.ReleaseDownloadError, match="Failed to download") as error:
                        await result
                    assert "UnicodeEncodeError" not in str(error.value)
                else:
                    paths = await result
                    assert len(paths) == 2 and all(path.read_bytes() == payload for path in paths)

    configuration = structlog.get_config()
    with TextIOWrapper(BytesIO(), encoding=encoding) as stream:
        try:
            structlog.reset_defaults()
            with monkeypatch.context() as patch:
                patch.setattr("sys.stdout", stream)
                patch.setattr(download_service, "log", get_logger(__name__))
                asyncio.run(run())
            output = stream.buffer.getvalue().decode(encoding)
        finally:
            structlog.configure(**configuration)
    assert ("✅" if encoding == "utf-8" else r"\u2705") in output and "Download successful" in output
    assert requests.count("/config.zip") == 2 and requests.count("/translations.zip") == 1
    assert len(progress) == (2 if failed else 4) and len(errors) == (2 if failed else 0)
    assert not list(tmp_path.rglob("*.part"))


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
def test_jar_verification_keeps_the_loop_free_and_finishes_before_cleanup(tmp_path, monkeypatch, jar_bytes, cached, cancel):
    target = tmp_path / "mod.jar"
    payload = jar_bytes()
    if cached:
        target.write_bytes(payload)
    version = GTNHVersion(
        version_tag="1",
        filename="mod.jar",
        sha256=hashlib.sha256(payload).hexdigest(),
        origin=ExternalOrigin(download_url="https://example.test/mod.jar"),
    )
    mod = GTNHModInfo(name="mod", latest_version="1", versions=[version])
    monkeypatch.setattr(download_service, "get_asset_version_cache_location", lambda *args: target)

    async def run():
        loop = asyncio.get_running_loop()
        ui_thread = threading.get_ident()
        started = asyncio.Event()
        finish = threading.Event()
        working = []
        completed = []
        verify = download_service.verify_jar

        def verify_in_worker(path):
            assert threading.get_ident() != ui_thread
            with path.open("rb"):
                working.append(path)
                loop.call_soon_threadsafe(started.set)
                assert finish.wait(5), "The loop did not release verification"
                verify(path)
                completed.append(path)

        monkeypatch.setattr(download_service, "verify_jar", verify_in_worker)
        async with AsyncClient(transport=MockTransport(lambda request: Response(200, content=payload))) as client:
            service = download_service.DownloadService(client, AvailableAssets.construct(mods=[mod]))
            task = asyncio.create_task(service.download_asset(mod))
            try:
                await asyncio.wait_for(started.wait(), 5)
                if cancel:
                    task.cancel()
                    await asyncio.sleep(0)
                assert not task.done() and working[0].is_file()
                assert (working[0] == target) == cached
            finally:
                finish.set()
                if cancel:
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    assert await task == target
            assert completed == working
            assert not list(tmp_path.rglob("*.part"))
            assert target.exists() == (cached or not cancel)
            if target.exists():
                assert target.read_bytes() == payload

    asyncio.run(run())


@pytest.mark.parametrize("recorded_hash", [False, True])
@pytest.mark.parametrize("same_tag", [False, True])
def test_concurrent_downloads_return_their_verified_bytes(tmp_path, monkeypatch, jar_bytes, recorded_hash, same_tag):
    monkeypatch.setattr("daxxl.assembler.downloader.CACHE_DIR", tmp_path)
    payloads = [jar_bytes(b"first"), jar_bytes(b"second")]
    digests = [hashlib.sha256(payload).hexdigest() for payload in payloads]
    mods = [
        GTNHModInfo(
            name="mod",
            latest_version="1",
            versions=[
                GTNHVersion(
                    version_tag="1" if same_tag else str(index + 1),
                    filename="same.jar",
                    sha256=digests[index] if recorded_hash else None,
                    origin=ExternalOrigin(download_url=f"https://example.test/{index}"),
                )
            ],
        )
        for index in range(2)
    ]

    async def run():
        loop = asyncio.get_running_loop()
        checked = [asyncio.Event(), asyncio.Event()]
        finish = [threading.Event(), threading.Event()]
        file_hashes = download_service.file_hashes

        def verify(path, algorithms):
            hashes = file_hashes(path, algorithms)
            index = digests.index(hashes["sha256"])
            loop.call_soon_threadsafe(checked[index].set)
            assert finish[index].wait(5), "The loop did not release verification"
            return hashes

        monkeypatch.setattr(download_service, "file_hashes", verify)
        async with AsyncClient(transport=MockTransport(lambda request: Response(200, content=payloads[int(request.url.path[1:])]))) as client:
            services = [download_service.DownloadService(client, AvailableAssets.construct(mods=[mod])) for mod in mods]
            tasks = []
            try:
                for index in range(2):
                    tasks.append(asyncio.create_task(services[index].download_asset(mods[index], mods[index].versions[0].version_tag)))
                    await asyncio.wait_for(checked[index].wait(), 5)
                finish[0].set()
                first = await tasks[0]
                assert first is not None and first.read_bytes() == payloads[0]
                finish[1].set()
                second = await tasks[1]
                assert second is not None and first != second and first.name == second.name == "same.jar"
                for mod, path, payload in zip(mods, (first, second), payloads):
                    assert path == get_asset_version_cache_location(mod, mod.versions[0])
                    assert path.read_bytes() == payload
            finally:
                for event in finish:
                    event.set()
                await asyncio.gather(*tasks, return_exceptions=True)
            assert not list(tmp_path.rglob("*.part"))

    asyncio.run(run())


def test_concurrent_transfers_clean_up_only_their_own_temporary(tmp_path):
    async def run():
        loop = asyncio.get_running_loop()
        started = [asyncio.Event(), asyncio.Event()]
        finish = [threading.Event(), threading.Event()]
        paths = []

        def verify(index, path):
            paths.append(path)
            loop.call_soon_threadsafe(started[index].set)
            assert finish[index].wait(5), "The loop did not release verification"

        async with AsyncClient(transport=MockTransport(lambda request: Response(200, content=b"same asset"))) as client:
            service = download_service.DownloadService(client, Mock())
            target = tmp_path / "asset.zip"
            tasks = []
            try:
                for index in range(2):
                    tasks.append(asyncio.create_task(service._download_file("https://example.test/asset", target, {}, lambda path, i=index: verify(i, path))))
                    await asyncio.wait_for(started[index].wait(), 5)
                assert paths[0] != paths[1]
                finish[0].set()
                await tasks[0]
                assert paths[1].is_file()
                finish[1].set()
                await tasks[1]
                assert target.read_bytes() == b"same asset"
            finally:
                for event in finish:
                    event.set()
                await asyncio.gather(*tasks, return_exceptions=True)
            assert not list(tmp_path.rglob("*.part"))

    asyncio.run(run())


@pytest.mark.parametrize(
    ("url", "valid"),
    [
        ("https://mirror.test/mod.jar", True),
        ("https://mirror.test:8443/mod%20name.jar", True),
        ("https://[::1]:443/mod.jar", True),
        ("http://mirror.test/mod.jar", False),
        ("https://user:secret@mirror.test/mod.jar", False),
        ("https:///mod.jar", False),
        ("https://example.test:abc/file.jar", False),
        ("https://example.test:99999/file.jar", False),
        ("https://example.test:-1/file.jar", False),
        ("https://bad host/a.jar", False),
        ("https://bad\thost/a.jar", False),
        ("https://:443/a.jar", False),
    ],
)
def test_external_mirror_requires_a_direct_https_url_without_credentials(url, valid):
    if valid:
        assert ExternalMirror(url=url).url == url
    else:
        with pytest.raises(ValueError):
            ExternalMirror(url=url)


def test_external_mirror_checks_bytes_without_replacing_the_origin(jar_bytes):
    payload = jar_bytes(b"reference JAR")
    expected = hashlib.sha256(payload).hexdigest()
    version = GTNHVersion(
        version_tag="1",
        origin=ExternalOrigin(download_url="https://origin.test/mod.jar"),
        external_mirror=ExternalMirror(url="https://mirror.test/mod.jar"),
    )
    calls = []
    redirect = False

    def respond(request):
        calls.append(str(request.url))
        assert "authorization" not in request.headers
        if redirect:
            return Response(302, headers={"Location": "http://elsewhere.test/mod.jar"})
        return Response(200, content=payload)

    async def run():
        async with AsyncClient(transport=MockTransport(respond)) as client:
            return await ArtifactService(client).verify_external_mirror(version)

    with pytest.raises(ValueError, match="SHA-256 is known"):
        asyncio.run(run())
    assert not calls
    version.sha256 = expected
    assert asyncio.run(run()) is True
    assert version.external_mirror is not None and version.external_mirror.sha256 == expected
    payload = jar_bytes(b"different JAR")
    assert asyncio.run(run()) is False
    assert version.external_mirror.sha256 == hashlib.sha256(payload).hexdigest()
    payload = b"<html>Download file here</html>"
    with pytest.raises(IntegrityError, match="readable ZIP"):
        asyncio.run(run())
    redirect = True
    with pytest.raises(IntegrityError, match="redirects are not followed"):
        asyncio.run(run())
    assert calls == ["https://mirror.test/mod.jar"] * 4
    assert version.jar_url == "https://origin.test/mod.jar" and version.sha256 == expected
    assert not version.platform_files.__fields_set__ and not version.required_mirrors
    for url in ("https://mirror.test:99999/mod.jar", "https://mirror.test/mod pack.jar"):
        version.external_mirror = ExternalMirror.construct(url=url)
        with pytest.raises(ValueError, match="Invalid external mirror URL"):
            asyncio.run(run())
    assert len(calls) == 4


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


@pytest.mark.parametrize(
    "outcome",
    [
        "accepted",
        "declined",
        "headless",
        "offline",
        "reachable",
        "origin digest",
        "missing URL",
        "missing URL with modern cache",
        "removed during confirmation",
        "unknown digest",
        "wrong cache",
        "invalid JAR",
        "republished",
        "conflicting digest",
    ],
)
def test_legacy_cache_recovery_requires_a_current_reference_and_confirmation(tmp_path, monkeypatch, jar_bytes, outcome):
    monkeypatch.setattr("daxxl.assembler.downloader.CACHE_DIR", tmp_path)
    monkeypatch.setattr(download_service, "DOWNLOAD_ATTEMPTS", 1)
    payload = jar_bytes(b"recorded JAR")
    digest = hashlib.sha256(payload).hexdigest()
    origin = ExternalOrigin(download_url=None if outcome.startswith("missing URL") else "https://example.test/mod.jar")
    if outcome in {"origin digest", "conflicting digest"}:
        origin.digests = {"sha256": digest if outcome == "origin digest" else "a" * 64}
    version = GTNHVersion(version_tag="1", filename="mod.jar", origin=origin, sha256=None if outcome in {"origin digest", "unknown digest"} else digest)
    mod = GTNHModInfo(name="mod", latest_version="1", versions=[version])
    legacy = get_asset_version_cache_location(mod, version.copy(update={"origin": None}))
    contents = b"not a JAR" if outcome == "invalid JAR" else jar_bytes(b"another JAR") if outcome == "wrong cache" else payload
    legacy.write_bytes(contents)
    destination = get_asset_version_cache_location(mod, version.copy(update={"sha256": digest}))
    if outcome == "missing URL with modern cache":
        destination.write_bytes(payload)
    requests, warnings, errors = [], [], []
    save = Mock()

    def respond(request):
        requests.append(str(request.url))
        if outcome == "offline":
            raise ConnectError("fixture origin unavailable", request=request)
        if outcome == "reachable":
            return Response(200, content=payload)
        if outcome == "republished" and len(requests) == 1:
            return Response(200, content=jar_bytes(b"republished JAR"))
        return Response(404)

    async def confirm(message):
        assert origin.download_url in message and digest in message and str(legacy) in message
        assert "republished" in message and not destination.exists()
        if outcome == "removed during confirmation":
            current = mod.versions[0].origin
            assert current is not None
            current.download_url = None
        return outcome != "declined"

    decision = AsyncMock(side_effect=confirm)

    async def run():
        async with AsyncClient(transport=MockTransport(respond)) as client:
            service = download_service.DownloadService(client, AvailableAssets.construct(mods=[mod]), save=save, warning_callback=warnings.append)
            if outcome != "headless":
                service.confirm_legacy_cache = decision
            return await service.download_asset(mod, error_callback=errors.append)

    result = asyncio.run(run())
    accepted = outcome in {"accepted", "offline", "origin digest", "reachable"}
    assert (result == destination) == accepted
    assert destination.exists() == (accepted or outcome == "missing URL with modern cache")
    if accepted:
        assert result is not None and result.read_bytes() == payload
        assert mod.versions[0].sha256 == digest
    assert legacy.read_bytes() == contents
    assert decision.await_count == int(outcome in {"accepted", "declined", "offline", "origin digest", "removed during confirmation"})
    assert bool(errors) != accepted
    assert save.call_count == int(outcome == "origin digest")
    assert any("operator confirmation" in message for message in warnings) == (outcome in {"accepted", "offline", "origin digest", "headless"})
    if outcome.startswith("missing URL") or outcome == "conflicting digest":
        assert not requests
    if outcome == "republished":
        assert len(requests) == 2 and "does not match" in errors[0]
    assert not list(tmp_path.rglob("*.part"))
    assert sorted(path for path in tmp_path.rglob("*") if path.is_file()) == sorted([legacy, *([destination] if destination.exists() else [])])


@pytest.mark.parametrize("outcome", ["verified", "first verification", "wrong identity", "changed digest", "no authorized URL"])
def test_legacy_cache_recovery_preserves_native_provider_checks(tmp_path, monkeypatch, jar_bytes, outcome):
    monkeypatch.setattr("daxxl.assembler.downloader.CACHE_DIR", tmp_path)
    payload = jar_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    origin = ModrinthOrigin(project_id="p", version_id="v", filename="mod.jar", download_url="https://example.test/mod.jar", digests={"sha256": digest})
    version = GTNHVersion(version_tag="1", filename="mod.jar", origin=origin, sha256=None if outcome == "first verification" else digest)
    mod = GTNHModInfo(name="mod", latest_version="1", versions=[version])
    legacy = get_asset_version_cache_location(mod, version.copy(update={"origin": None}))
    legacy.write_bytes(payload)
    destination = get_asset_version_cache_location(mod, version)
    confirm = AsyncMock(return_value=True)
    errors = []

    async def run():
        async with AsyncClient(transport=MockTransport(lambda request: Response(404))) as client:
            service = download_service.DownloadService(client, AvailableAssets.construct(mods=[mod]))
            service.confirm_legacy_cache = confirm
            url = None if outcome == "no authorized URL" else origin.download_url
            hashes = {"sha1": "a" * 40 if outcome == "changed digest" else hashlib.sha1(payload).hexdigest()}
            metadata = AsyncMock(return_value=(url, hashes))
            if outcome == "wrong identity":
                metadata.side_effect = IntegrityError("Modrinth returned a different version")
            monkeypatch.setattr(service.artifacts, "metadata", metadata)
            return await service.download_asset(mod, error_callback=errors.append)

    result = asyncio.run(run())
    assert (result == destination) == (outcome == "verified")
    assert destination.exists() == (outcome == "verified")
    assert confirm.await_count == int(outcome == "verified")
    assert bool(errors) == (outcome != "verified")
    assert legacy.read_bytes() == payload


@pytest.mark.parametrize(
    "origin",
    [
        GitHubOrigin(repo="owner/mod", asset_id=42),
        CurseForgeOrigin(project_id=7, file_id=9),
        ModrinthOrigin(project_id="p", version_id="v", filename="mod.jar"),
    ],
)
def test_modern_cache_reuses_verified_provider_ids_without_a_url(tmp_path, monkeypatch, jar_bytes, origin):
    monkeypatch.setattr("daxxl.assembler.downloader.CACHE_DIR", tmp_path)
    monkeypatch.setattr(download_service, "DOWNLOAD_ATTEMPTS", 1)
    monkeypatch.setattr(artifact_service, "get_github_token", lambda: None)
    monkeypatch.setenv("CURSEFORGE_API_KEY", "fixture")
    payload = jar_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    mod = GTNHModInfo(name="mod", latest_version="1", versions=[GTNHVersion(version_tag="1", filename="mod.jar", origin=origin)])
    requests, errors = [], []
    offline = False

    def respond(request):
        requests.append(request)
        if offline:
            raise ConnectError("fixture offline", request=request)
        if request.url.host == "api.github.com" and request.headers["accept"] == "application/vnd.github+json":
            return Response(200, json={"id": 42, "digest": f"sha256:{digest}"})
        if request.url.host == "api.curseforge.com":
            return Response(200, json={"data": {"modId": 7, "id": 9, "downloadUrl": "https://cdn.test/mod.jar", "hashes": []}})
        if request.url.host == "api.modrinth.com":
            return Response(
                200,
                json={
                    "id": "v",
                    "project_id": "p",
                    "files": [
                        {
                            "filename": "mod.jar",
                            "url": "https://cdn.test/mod.jar",
                            "hashes": {"sha1": hashlib.sha1(payload).hexdigest(), "sha512": hashlib.sha512(payload).hexdigest()},
                        }
                    ],
                },
            )
        return Response(200, content=payload)

    async def download(force=False):
        async with AsyncClient(transport=MockTransport(respond)) as client:
            return await download_service.DownloadService(client, AvailableAssets.construct(mods=[mod])).download_asset(
                mod, force_redownload=force, error_callback=errors.append
            )

    target = asyncio.run(download())
    assert target is not None and target.read_bytes() == payload and len(requests) == 2
    version = mod.versions[0]
    assert version.sha256 == digest and version.origin is not None and version.origin.download_url is None
    offline = True
    requests.clear()
    assert asyncio.run(download()) == target and not requests and not errors
    assert asyncio.run(download(force=True)) is None and requests and target.read_bytes() == payload
    requests.clear()
    version.origin.digests["sha256"] = "a" * 64
    assert asyncio.run(download()) is None and not requests and "conflicts" in errors[-1]
    version.origin.digests.clear()
    version.sha256 = None
    assert asyncio.run(download()) is None and requests and target.read_bytes() == payload
    version.sha256 = digest
    if isinstance(version.origin, GitHubOrigin):
        version.origin.asset_id = None
    else:
        version.origin.project_id = None
    requests.clear()
    assert asyncio.run(download()) is None and not requests and target.read_bytes() == payload


def test_corrupt_cache_is_removed_and_never_replaced_with_invalid_bytes(tmp_path, monkeypatch, jar_bytes):
    target = tmp_path / "mod.jar"
    monkeypatch.setattr(download_service, "get_asset_version_cache_location", lambda *_: target)
    valid = jar_bytes(b"valid")
    digest = hashlib.sha256(valid).hexdigest()
    version = GTNHVersion(version_tag="1", filename=target.name, origin=ExternalOrigin(download_url="https://example.test/mod"), sha256=digest)
    mod = GTNHModInfo(name="mod", latest_version="1", versions=[version])
    payload = valid
    calls = []
    warnings = []

    def respond(request):
        assert not target.exists()
        calls.append(str(request.url))
        return Response(200, content=payload)

    async def download():
        async with AsyncClient(transport=MockTransport(respond)) as client:
            service = download_service.DownloadService(client, AvailableAssets.construct(mods=[mod]), warning_callback=warnings.append)
            return await service.download_asset(mod)

    target.write_bytes(b"corrupt")
    assert asyncio.run(download()) == target and target.read_bytes() == valid
    assert len(calls) == 1
    for error in (OSError(errno.EIO, "disk read failed"), PermissionError("locked"), OSError("read failed")):
        with monkeypatch.context() as patch:
            patch.setattr(ZipFile, "testzip", Mock(side_effect=error))
            assert asyncio.run(download()) is None
        assert target.read_bytes() == valid and len(calls) == 1 and mod.versions[0].sha256 == digest
    target.write_bytes(b"corrupt")
    payload = b"invalid"
    assert asyncio.run(download()) is None
    assert len(calls) == 3 and not target.exists() and mod.versions[0].sha256 == digest
    assert len(warnings) == 3 and "corrupt cache entry" in warnings[0] and "invalid download" in warnings[-1]
    mod.versions[0].sha256 = None
    empty, directories = BytesIO(), BytesIO()
    with ZipFile(empty, "w"):
        pass
    with ZipFile(directories, "w") as archive:
        archive.writestr("META-INF/", b"")
    for payload in (b"<html>Download file here</html>", empty.getvalue(), directories.getvalue()):
        assert asyncio.run(download()) is None
        assert not target.exists() and mod.versions[0].sha256 is None
    payload = valid.replace(b"valid", b"wrong")
    assert asyncio.run(download()) is None
    assert not target.exists() and mod.versions[0].sha256 is None
    with ZipFile(target, "w", compression=ZIP_BZIP2) as archive:
        archive.writestr("fixture.txt", b"compressed content")
    target.write_bytes(target.read_bytes().replace(b"BZh", b"BAD", 1))
    payload = valid
    mod.versions[0].sha256 = digest
    assert asyncio.run(download()) == target and target.read_bytes() == valid
    with ZipFile(target, "w", compression=ZIP_LZMA) as archive:
        archive.writestr("fixture.txt", b"compressed content")
        entry = archive.getinfo("fixture.txt")
    data = bytearray(target.read_bytes())
    properties = entry.header_offset + 30 + len(entry.filename) + len(entry.extra) + 4
    data[properties : properties + 5] = b"\xff" * 5
    target.write_bytes(data)
    with ZipFile(target) as archive, pytest.raises(LZMAError):
        archive.testzip()
    before = len(calls)
    assert asyncio.run(download()) == target and target.read_bytes() == valid
    assert len(calls) == before + 1


@pytest.mark.parametrize("outcome", ["match", "cached match", "mismatch", "no digest", "bad digest", "wrong asset", "api failure", "legacy URL"])
def test_github_first_download_checks_the_exact_asset(tmp_path, monkeypatch, outcome, jar_bytes):
    target = tmp_path / "mod.jar"
    monkeypatch.setattr(download_service, "get_asset_version_cache_location", lambda *_: target)
    monkeypatch.setattr(artifact_service, "get_github_token", lambda: None)
    payload = jar_bytes(b"provider file")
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
            return await download_service.DownloadService(client, AvailableAssets.construct(mods=[mod]), save=save).download_asset(mod)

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


def test_curseforge_first_download_resolves_the_exact_file(tmp_path, monkeypatch, jar_bytes):
    target = tmp_path / "mod.jar"
    monkeypatch.setattr(download_service, "get_asset_version_cache_location", lambda *_: target)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CURSEFORGE_API_KEY", raising=False)
    payload = jar_bytes(b"provider-file")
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
            return await download_service.DownloadService(client, AvailableAssets.construct(mods=[mod])).download_asset(mod)

    assert asyncio.run(download()) is None
    assert not requested and mod.versions[0].sha256 is None
    monkeypatch.setenv("CURSEFORGE_API_KEY", "fixture")
    assert asyncio.run(download()) == target
    assert target.read_bytes() == payload and mod.versions[0].sha256 == hashlib.sha256(payload).hexdigest()
    monkeypatch.delenv("CURSEFORGE_API_KEY")
    assert asyncio.run(download()) == target
    assert requested == ["api.curseforge.com", "cdn.test"]


def test_reads_exact_platform_file_and_approval_does_not_transfer(monkeypatch, jar_bytes):
    monkeypatch.setenv("CURSEFORGE_API_KEY", "fixture")
    payload = jar_bytes(b"native")
    ref = CurseForgeFile(project_id=7, file_id=9)
    mr = ModrinthFileReference(project_id="p", version_id="v", filename="mod.jar")
    version = GTNHVersion(
        version_tag="1",
        origin=ExternalOrigin(download_url="https://example.test/mod.jar"),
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
            payload = jar_bytes(b"updated")
            with pytest.raises(IntegrityError, match="approved file changed"):
                await service.export_reference(version, "curseforge")
            assert await service.export_reference(GTNHVersion(version_tag="1", required_mirrors=["modrinth"]), "curseforge") is None
            with pytest.raises(IntegrityError, match="reference missing"):
                await service.export_reference(GTNHVersion(version_tag="1", required_mirrors=["modrinth"]), "modrinth")

    asyncio.run(run())
    for platform, project, file in (("curseforge", "7", "9"), ("modrinth", "p", "v")):
        reference = getattr(version.platform_files, platform)
        reference.approved_difference = ApprovedDifference(sha256="b" * 64, reason="Separate build")
        reference.digests = {"sha256": "b" * 64}
        before = version.copy(deep=True)
        artifact_service.set_mirror(version, platform, project, file, "mod.jar")
        assert version == before
        artifact_service.set_mirror(version, platform, project, "10", "mod.jar")
        replacement = getattr(version.platform_files, platform)
        assert replacement.approved_difference is None and not replacement.digests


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

    assert not asyncio.run(assembler.find_platform_blockers(Side.CLIENT_JAVA9))
    with ZipFile(BytesIO(), "w") as archive:
        assembler.generate_meta_data(Side.CLIENT_JAVA9, archive, {})
        assert loads(archive.read("manifest.json"))["files"] == [{"projectID": 7, "fileID": 9, "required": True, "isLocked": False}]
    assert [mod.name for mod, _ in assembler.get_override_mods(Side.CLIENT_JAVA9)] == ["local"]

    async def compare(version, platform):
        assert version.sha256 == "a" * 64
        return native

    artifacts.export_reference.side_effect = compare
    hashes = {(mod.name, version.version_tag): "a" * 64 for mod, version in assets}
    assert not asyncio.run(assembler.find_platform_blockers(Side.CLIENT_JAVA9, verify_overrides=False, verified_hashes=hashes))
    assert all(version.sha256 is None for _, version in assets)

    artifacts.export_reference.side_effect = [IntegrityError("first missing"), IntegrityError("second differs")]
    with pytest.raises(ValueError, match=r"(?s)native 1: first missing.*local 1: second differs"):
        asyncio.run(assembler.assemble(Side.CLIENT_JAVA9))
    assert output.read_bytes() == b"old archive"
    auxiliary = tmp_path / "lwjgl3ify-curse.zip"
    auxiliary.write_bytes(b"corrupt")
    mod = assets[0][0].copy(update={"name": "lwjgl3ify"})
    monkeypatch.setattr(assembler, "get_mods", lambda side: [(mod, assets[0][1])])
    monkeypatch.setattr(curse, "get_asset_version_cache_location", lambda *args: auxiliary)
    with pytest.raises(ValueError, match="corrupt cache entry removed"):
        CurseAssembler.load_lwjgl3ify_files(assembler, Side.CLIENT_JAVA9)
    assert not auxiliary.exists() and output.read_bytes() == b"old archive"
    with ZipFile(auxiliary, "w", compression=ZIP_BZIP2) as archive:
        archive.writestr("manifest-additions.json", '{"minecraft":{"javaVersion":25,"patches":[]}}')
    auxiliary.write_bytes(auxiliary.read_bytes().replace(b"BZh", b"BAD", 1))
    with pytest.raises(ValueError, match="corrupt cache entry removed"):
        CurseAssembler.load_lwjgl3ify_files(assembler, Side.CLIENT_JAVA9)
    assert not auxiliary.exists() and output.read_bytes() == b"old archive"
    with ZipFile(auxiliary, "w") as archive:
        archive.writestr("manifest-additions.json", "{}")
    with monkeypatch.context() as patch:
        patch.setattr(ZipFile, "read", Mock(side_effect=PermissionError(13, "Access denied")))
        before = auxiliary.read_bytes()
        with pytest.raises(ValueError, match="Access denied"):
            CurseAssembler.load_lwjgl3ify_files(assembler, Side.CLIENT_JAVA9)
        assert auxiliary.read_bytes() == before
    with pytest.raises(ValueError, match="must define"):
        CurseAssembler.load_lwjgl3ify_files(assembler, Side.CLIENT_JAVA9)
    assert auxiliary.exists()
