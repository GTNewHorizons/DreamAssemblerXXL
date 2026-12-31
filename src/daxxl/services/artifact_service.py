import asyncio
import hashlib
import os
from collections.abc import Callable
from lzma import LZMAError
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import cast
from urllib.parse import quote, unquote, urlsplit
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from httpx import AsyncClient
from pydantic import parse_obj_as

from daxxl.models.artifact import (
    Algorithm,
    ApprovedDifference,
    CurseForgeFile,
    CurseForgeOrigin,
    ExternalOrigin,
    GitHubOrigin,
    ModrinthFileReference,
    ModrinthOrigin,
    Origin,
    Platform,
    URLs,
    valid_digest,
)
from daxxl.models.gtnh_version import GTNHVersion, version_from_release
from daxxl.models.mod_info import GTNHModInfo
from daxxl.utils import AttributeDict, get_github_token, wait_for_file_io

PlatformReference = CurseForgeFile | CurseForgeOrigin | ModrinthFileReference | ModrinthOrigin


class IntegrityError(ValueError):
    pass


class RepublicationError(ValueError):
    pass


class UnverifiedOriginChange(IntegrityError):
    pass


def get_curseforge_api_key() -> str | None:
    key = os.environ.get("CURSEFORGE_API_KEY", "").strip()
    if not key:
        try:
            key = (Path.home() / ".curseforge_api_key").read_text(encoding="utf-8-sig").strip()
        except FileNotFoundError:
            return None
        except UnicodeError:
            raise IntegrityError("~/.curseforge_api_key must be a UTF-8 text file") from None
    if key and (not key.isascii() or not key.isprintable() or " " in key):
        raise IntegrityError("CurseForge API key must be a single printable ASCII token")
    return key or None


def github_headers(url: str, *, json: bool = False) -> dict[str, str]:
    accept = "application/vnd.github+json" if json else "application/octet-stream"
    headers = {"Accept": accept, "Cache-Control": "no-cache"}
    parsed = urlsplit(url)
    if parsed.scheme == "https" and parsed.netloc == "api.github.com" and (token := get_github_token()):
        headers["Authorization"] = f"token {token}"
    return headers


def file_hashes(path: Path, algorithms: set[Algorithm]) -> dict[Algorithm, str]:
    digests = {name: hashlib.new(name, usedforsecurity=False) for name in algorithms}
    with path.open("rb") as file:
        while chunk := file.read(128 * 1024):
            for digest in digests.values():
                digest.update(chunk)
    return {name: digest.hexdigest() for name, digest in digests.items()}


def verify_jar(file: Path | SpooledTemporaryFile[bytes]) -> None:
    try:
        with ZipFile(file) as archive:
            if not any(not entry.is_dir() for entry in archive.infolist()):
                raise BadZipFile("JAR contains no files")
            try:
                corrupt = archive.testzip()
            except OSError as error:
                if error.errno is None and str(error) == "Invalid data stream":
                    raise BadZipFile(str(error)) from error
                raise
            if corrupt:
                raise BadZipFile(f"Corrupt entry: {corrupt}")
    except (BadZipFile, EOFError, LZMAError, RuntimeError, ZlibError) as error:
        raise IntegrityError(f"JAR is not a readable ZIP archive: {error}") from error


def platform_reference(version: GTNHVersion, platform: Platform) -> PlatformReference | None:
    origin = version.origin
    if platform == "curseforge":
        return origin if isinstance(origin, CurseForgeOrigin) else version.platform_files.curseforge
    return origin if isinstance(origin, ModrinthOrigin) else version.platform_files.modrinth


def declare_origin(data: dict) -> Origin:
    if "digests" in data:
        raise ValueError("Do not enter hashes; use artifacts verify or let DAXXL compute them")
    origin = parse_obj_as(cast(type[Origin], Origin), data)
    if isinstance(origin, GitHubOrigin) and not origin.asset_id:
        raise ValueError("GitHub origin requires an exact asset ID")
    if isinstance(origin, CurseForgeOrigin) and (not origin.project_id or not origin.file_id):
        raise ValueError("CurseForge origin requires project and file IDs")
    if isinstance(origin, ModrinthOrigin) and not (origin.project_id and origin.version_id and origin.filename):
        raise ValueError("Modrinth origin requires project, version and filename")
    if isinstance(origin, ExternalOrigin):
        parsed = urlsplit(origin.download_url or "")
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or any(char.isspace() for char in parsed.netloc):
            raise ValueError("External origin requires a direct HTTP(S) download URL with a host")
        _ = parsed.port  # Access validates the port's syntax and range.
    return origin


def add_manual_version(mod: GTNHModInfo, tag: str, filename: str, origin: Origin) -> None:
    if mod.has_version(tag):
        raise ValueError(f"Tag already exists: {tag}")
    if not tag.strip() or not filename.lower().endswith(".jar") or "/" in filename or "\\" in filename:
        raise ValueError("Provide a tag and a JAR filename, not a path")
    mod.add_version(GTNHVersion(version_tag=tag, filename=filename, origin=origin))


def set_mirror(version: GTNHVersion, platform: Platform, project: str, file: str, filename: str | None) -> None:
    if version.origin is None or version.origin.type == platform:
        raise ValueError("A mirror requires a different reference origin")
    if not project or not file:
        raise ValueError("Provide an exact project and file or version ID")
    if platform == "curseforge":
        replacement = CurseForgeFile(project_id=int(project), file_id=int(file))
        fields = {"project_id", "file_id"}
    else:
        if not filename:
            raise ValueError("A Modrinth file requires --filename")
        replacement = ModrinthFileReference(project_id=project, version_id=file, filename=filename)
        fields = {"project_id", "version_id", "filename"}
    previous = getattr(version.platform_files, platform)
    if previous is not None and previous.dict(include=fields) == replacement.dict(include=fields):
        return
    setattr(version.platform_files, platform, replacement)
    version.__fields_set__.add("platform_files")


def reset_mirror(version: GTNHVersion, platform: Platform) -> None:
    reference = getattr(version.platform_files, platform)
    if reference is None or version.origin is None or version.origin.type == platform:
        raise ValueError("Select an existing mirror, not the origin")
    reference.digests = {}
    reference.approved_difference = None


class ArtifactService:
    def __init__(self, client: AsyncClient) -> None:
        self.client = client

    async def metadata(self, reference: URLs) -> tuple[str | None, dict[Algorithm, str]]:
        if isinstance(reference, GitHubOrigin):
            asset_id = reference.asset_id
            if asset_id is None:
                legacy = urlsplit(reference.download_url or "")
                prefix = f"/{reference.repo}/releases/download/"
                if legacy.scheme != "https" or legacy.netloc != "github.com" or not legacy.path.casefold().startswith(prefix.casefold()):
                    raise IntegrityError("GitHub origin has no exact asset ID or release download URL")
                tag, _, filename = legacy.path[len(prefix) :].rpartition("/")
                if not tag or not filename:
                    raise IntegrityError("GitHub release download URL is missing a tag or filename")
                tag, filename = unquote(tag), unquote(filename)
                url = f"https://api.github.com/repos/{reference.repo}/releases/tags/{quote(tag, safe='')}"
                response = await self.client.get(url, headers=github_headers(url, json=True))
                response.raise_for_status()
                release = response.json()
                matches = [asset["id"] for asset in release["assets"] if asset["name"] == filename]
                if release["tag_name"] != tag or len(matches) != 1 or type(matches[0]) is not int or matches[0] <= 0:
                    raise IntegrityError("GitHub release download URL did not match an exact asset")
                asset_id = matches[0]
            url = f"https://api.github.com/repos/{reference.repo}/releases/assets/{asset_id}"
            response = await self.client.get(url, headers=github_headers(url, json=True))
            response.raise_for_status()
            data = response.json()
            if type(data["id"]) is not int or data["id"] != asset_id:
                raise IntegrityError("GitHub returned a different asset")
            digest = data.get("digest")
            if digest is None:
                return url, {}
            if not isinstance(digest, str):
                raise IntegrityError("GitHub returned an invalid asset digest")
            return url, {"sha256": valid_digest(digest.removeprefix("sha256:"), "sha256")}
        if isinstance(reference, (CurseForgeFile, CurseForgeOrigin)):
            if not reference.project_id or not reference.file_id:
                raise IntegrityError("Missing explicit CurseForge project or file ID")
            if not (key := get_curseforge_api_key()):
                raise IntegrityError("Put the CurseForge API key in ~/.curseforge_api_key or set CURSEFORGE_API_KEY")
            url = f"https://api.curseforge.com/v1/mods/{reference.project_id}/files/{reference.file_id}"
            response = await self.client.get(url, headers={"x-api-key": key})
            response.raise_for_status()
            data = response.json()["data"]
            if data["id"] != reference.file_id or data["modId"] != reference.project_id:
                raise IntegrityError("CurseForge returned a different file")
            hashes: dict[Algorithm, str] = {}
            for item in data.get("hashes", []):
                algorithm: Algorithm
                if item["algo"] == 1:
                    algorithm = "sha1"
                elif item["algo"] == 2:
                    algorithm = "md5"
                else:
                    continue
                hashes[algorithm] = valid_digest(item["value"], algorithm)
            return data.get("downloadUrl"), hashes
        if isinstance(reference, (ModrinthFileReference, ModrinthOrigin)):
            if not reference.project_id or not reference.version_id or not reference.filename:
                raise IntegrityError("Missing explicit Modrinth project, version or filename")
            url = f"https://api.modrinth.com/v2/version/{quote(reference.version_id, safe='')}"
            response = await self.client.get(url)
            response.raise_for_status()
            data = response.json()
            if data["id"] != reference.version_id or data["project_id"] != reference.project_id:
                raise IntegrityError("Modrinth returned a different version")
            files = [file for file in data["files"] if file["filename"] == reference.filename]
            if len(files) != 1:
                raise IntegrityError("Modrinth file reference is not unique")
            file = files[0]
            return file["url"], {name: valid_digest(file["hashes"][name], name) for name in ("sha1", "sha512")}
        return reference.download_url, {}

    async def observed_platform_hash(
        self,
        reference: PlatformReference | GitHubOrigin | ExternalOrigin,
        *,
        metadata: tuple[str | None, dict[Algorithm, str]] | None = None,
    ) -> str:
        url, digests = metadata if metadata is not None else await self.metadata(reference)
        if not url or urlsplit(url).scheme != "https":
            raise IntegrityError("Provider has no authorized HTTPS download URL for the exact file")
        hashes = {name: hashlib.new(name, usedforsecurity=False) for name in {*digests, "sha256"}}
        headers = github_headers(url) if isinstance(reference, GitHubOrigin) else {"Cache-Control": "no-cache"}
        with SpooledTemporaryFile(max_size=8 * 1024 * 1024) as downloaded:
            async with self.client.stream("GET", url, follow_redirects=not isinstance(reference, ExternalOrigin), headers=headers) as response:
                if isinstance(reference, ExternalOrigin) and response.is_redirect:
                    raise IntegrityError("Use a direct external mirror URL; redirects are not followed")
                response.raise_for_status()
                async for chunk in response.aiter_bytes(chunk_size=128 * 1024):
                    for digest in hashes.values():
                        digest.update(chunk)
                    await wait_for_file_io(asyncio.to_thread(downloaded.write, chunk))
            if any(hashes[name].hexdigest() != expected for name, expected in digests.items()):
                raise IntegrityError("Platform download does not match its metadata")
            await wait_for_file_io(asyncio.to_thread(verify_jar, downloaded))
        return hashes["sha256"].hexdigest()

    async def verify_external_mirror(self, version: GTNHVersion) -> bool:
        mirror = version.external_mirror
        if mirror is None:
            raise ValueError("Set an external mirror URL first")
        if error := mirror.url_error:
            raise ValueError(f"Invalid external mirror URL: {error}. Correct or remove it before verification.")
        if version.sha256 is None:
            raise ValueError("Verify the original JAR first so its SHA-256 is known")
        mirror.sha256 = await self.observed_platform_hash(ExternalOrigin(download_url=mirror.url))
        return mirror.sha256 == version.sha256

    async def export_reference(self, version: GTNHVersion, platform: Platform) -> PlatformReference | None:
        reference = platform_reference(version, platform)
        if reference is None:
            if platform in version.required_mirrors:
                raise IntegrityError(f"{platform} reference missing or unverified in the catalog")
            return None
        observed = await self.observed_platform_hash(reference)
        approval = getattr(reference, "approved_difference", None)
        if approval is not None:
            if observed != approval.sha256:
                raise IntegrityError(f"{platform} approved file changed (observed SHA-256: {observed})")
            return reference
        if version.sha256 is None:
            raise IntegrityError(f"{platform} reference not compared: origin JAR SHA-256 is unavailable")
        if observed == version.sha256:
            return reference
        raise IntegrityError(f"{platform} reference differs from the origin JAR (observed SHA-256: {observed})")

    async def verify_reference(
        self, version: GTNHVersion, platform: Platform | None, reason: str | None = None, confirm: Callable[[str], bool] | None = None
    ) -> bool:
        origin = version.origin
        reference = origin if platform is None else platform_reference(version, platform)
        if origin is None or reference is None:
            raise ValueError("Reference missing or unverified in the catalog")
        metadata = await self.metadata(reference)
        _, digests = metadata
        for algorithm, digest in digests.items():
            stored = reference.digests.get(algorithm)
            reference_hash = version.sha256 if reference is origin and algorithm == "sha256" else None
            if stored not in {None, digest} or reference_hash not in {None, digest}:
                raise ValueError(f"{algorithm} changed; review the origin or update the mirror reference explicitly")
        if reason is not None:
            if reference is origin or not isinstance(reference, (CurseForgeFile, ModrinthFileReference)):
                raise ValueError("Only a distinct platform file can be approved")
            if version.sha256 is None:
                raise ValueError("Verify the reference JAR through a build first")
            observed = await self.observed_platform_hash(reference, metadata=metadata)
            if observed == version.sha256:
                raise ValueError("The reference already matches; no difference to approve")
            approval = ApprovedDifference(sha256=observed, reason=reason)
            if confirm is None or not confirm(f"Approve {platform} SHA-256 {observed} instead of {version.sha256} for tag {version.version_tag}?"):
                return False
            reference.approved_difference = approval
        reference.digests = reference.digests | digests
        if reference is origin and "sha256" in digests:
            version.sha256 = digests["sha256"]
        return True

    async def republication(self, mod: GTNHModInfo, old: GTNHVersion) -> tuple[GTNHVersion, str]:
        origin = old.origin
        if not isinstance(origin, (GitHubOrigin, CurseForgeOrigin, ModrinthOrigin)):
            raise ValueError("Expected a recorded GitHub, CurseForge or Modrinth origin")
        tag = old.version_tag
        old_hash = old.sha256 or origin.digests.get("sha256")
        if isinstance(origin, (CurseForgeOrigin, ModrinthOrigin)):
            if old_hash is None:
                raise ValueError("There is no verified SHA-256 to establish a change under this exact platform reference")
            replacement = origin.copy(deep=True)
            download, digests = await self.metadata(replacement)
            if not digests:
                raise ValueError("The provider supplies no digest for the replacement")
            sha256 = await self.observed_platform_hash(replacement, metadata=(download, digests))
            replacement.download_url = download
            replacement.digests = digests
            filename = replacement.filename if isinstance(replacement, ModrinthOrigin) else unquote(urlsplit(download or "").path.rsplit("/", 1)[-1])
            candidate = GTNHVersion(version_tag=tag, origin=replacement, filename=filename, sha256=sha256)
        else:
            url = f"https://api.github.com/repos/{origin.repo}/releases/tags/{quote(tag, safe='')}"
            response = await self.client.get(url, headers=github_headers(url, json=True))
            response.raise_for_status()
            release = AttributeDict(response.json())
            if release.tag_name != tag:
                raise ValueError("GitHub returned a different tag")
            candidate = version_from_release(release, mod.versionable_type, repo=origin.repo, recorded_origin=origin)
            if candidate is None or not isinstance(candidate.origin, GitHubOrigin) or candidate.origin.asset_id is None or not candidate.sha256:
                raise ValueError("The replacement was not uniquely identified and verified")
            if candidate.origin.asset_id != origin.asset_id or old_hash not in (None, candidate.sha256):
                asset_url = f"https://api.github.com/repos/{origin.repo}/releases/assets/{candidate.origin.asset_id}"
                await self.observed_platform_hash(candidate.origin, metadata=(asset_url, {"sha256": candidate.sha256}))
        if candidate.origin is None or not candidate.sha256 or not candidate.filename:
            raise ValueError("The replacement was not uniquely identified and verified")
        old_ref = origin.dict(exclude={"digests", "browser_download_url", "download_url"})
        new_ref = candidate.origin.dict(exclude={"digests", "browser_download_url", "download_url"})
        same_reference = old_ref == new_ref
        if isinstance(origin, GitHubOrigin) and origin.asset_id is None:
            legacy = urlsplit(origin.download_url or "")
            same_reference = (
                legacy.scheme == "https"
                and legacy.netloc == "github.com"
                and unquote(legacy.path) == f"/{origin.repo}/releases/download/{tag}/{candidate.filename}"
            )
        if same_reference and old_hash is None:
            raise ValueError("The reference is unchanged; use artifacts verify to record its first digest")
        if same_reference and old_hash == candidate.sha256:
            raise ValueError("The exact origin reference has not changed")
        old_file = f"Filename: {old.filename or 'not recorded'}"
        if isinstance(origin, GitHubOrigin):
            remote = None
            prefix = f"/{origin.repo}/releases/download/{tag}/"
            for url in (origin.download_url, origin.browser_download_url):
                legacy = urlsplit(url or "")
                path = unquote(legacy.path)
                if legacy.scheme == "https" and legacy.netloc == "github.com" and path.startswith(prefix):
                    remote = path[len(prefix) :]
                    if remote and "/" not in remote:
                        break
                    remote = None
            old_file = f"Remote filename: {remote or 'not recorded'}"
            if old.filename and old.filename != remote:
                old_file += f" · Local filename: {old.filename}"
        old_ref = {name: value if value is not None else "not recorded" for name, value in old_ref.items()}
        new_ref = {name: value if value is not None else "not recorded" for name, value in new_ref.items()}
        return candidate, (
            f"Old: {old_ref} · SHA-256: {old_hash or 'not recorded'} · {old_file}\n"
            f"New: {new_ref} · SHA-256: {candidate.sha256} · Filename: {candidate.filename}"
        )
