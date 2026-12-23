import hashlib
import os
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from httpx import AsyncClient

from daxxl.models.artifact import (
    Algorithm,
    CurseForgeFile,
    CurseForgeOrigin,
    GitHubOrigin,
    ModrinthFileReference,
    ModrinthOrigin,
    Platform,
    URLs,
    valid_digest,
)
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.utils import get_github_token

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


def platform_reference(version: GTNHVersion, platform: Platform) -> PlatformReference | None:
    origin = version.origin
    if platform == "curseforge":
        return origin if isinstance(origin, CurseForgeOrigin) else version.platform_files.curseforge
    return origin if isinstance(origin, ModrinthOrigin) else version.platform_files.modrinth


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
        reference: PlatformReference | GitHubOrigin,
        *,
        metadata: tuple[str | None, dict[Algorithm, str]] | None = None,
    ) -> str:
        url, digests = metadata if metadata is not None else await self.metadata(reference)
        if not url or urlsplit(url).scheme != "https":
            raise IntegrityError("Provider has no authorized HTTPS download URL for the exact file")
        hashes = {name: hashlib.new(name, usedforsecurity=False) for name in {*digests, "sha256"}}
        headers = github_headers(url) if isinstance(reference, GitHubOrigin) else {"Cache-Control": "no-cache"}
        async with self.client.stream("GET", url, follow_redirects=True, headers=headers) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                for digest in hashes.values():
                    digest.update(chunk)
        if any(hashes[name].hexdigest() != expected for name, expected in digests.items()):
            raise IntegrityError("Platform download does not match its metadata")
        return hashes["sha256"].hexdigest()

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
        if version.sha256 is not None and observed == version.sha256:
            return reference
        raise IntegrityError(f"{platform} reference differs or is unverified in the catalog (observed SHA-256: {observed})")
