import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from colorama import Fore
from httpx import AsyncClient, HTTPStatusError, TransportError

from daxxl.assembler.downloader import get_asset_version_cache_location
from daxxl.defs import GREEN_CHECK, RED_CROSS, Side
from daxxl.exceptions import NoModAssetFound
from daxxl.gtnh_logger import get_logger
from daxxl.models.artifact import CurseForgeOrigin, GitHubOrigin, ModrinthOrigin
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_release import GTNHRelease
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.versionable import Versionable
from daxxl.services.artifact_service import ArtifactService, IntegrityError, file_hashes, get_curseforge_api_key, github_headers
from daxxl.utils import get_github_token

log = get_logger(__name__)

DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_RETRY_DELAY_SECONDS = 5


def is_retryable(error: Exception) -> bool:
    """
    Whether a failed download attempt is worth repeating.

    :param error: the error raised by the attempt
    :return: True for connection level failures and server side errors, False for the 4xx
        responses that would just fail again
    """
    if isinstance(error, HTTPStatusError):
        return error.response.status_code == 429 or error.response.status_code >= 500
    return True  # TransportError: timeouts, resets, DNS failures


class DownloadService:
    def __init__(self, client: AsyncClient, assets: AvailableAssets, save: Callable[[], None] | None = None) -> None:
        self.client = client
        self.assets = assets
        self.save = save
        self.artifacts = ArtifactService(client)

    async def download_version_json(self, asset: Versionable, version: GTNHVersion) -> Path:
        """Refresh the selected release's profile, even when its tag has not changed."""
        destination = get_asset_version_cache_location(asset, version, "version.json")
        extra = next((item for item in version.extra_assets if item.filename == "version.json"), None)
        api_url = extra.download_url if extra is not None else None
        browser_url = extra.browser_download_url if extra is not None else None
        if not browser_url and version.jar_page:
            browser_url = urljoin(version.jar_page, "version.json")
        # The tagged URL survives replacement of a GitHub asset with a new ID.
        url = (api_url or browser_url) if asset.private else (browser_url or api_url)
        if url is None:
            raise NoModAssetFound(f"No release URL for {asset.name} {version.version_tag} version.json. Refresh the asset catalog.")
        headers = {"Accept": "application/octet-stream", "Cache-Control": "no-cache"}
        if urlsplit(url).hostname == "api.github.com":
            headers["Authorization"] = f"token {get_github_token()}"
        log.info(f"Downloading {asset.name} {version.version_tag} release asset version.json")
        await self._download_file(url, destination, headers)
        return destination

    async def _download_file(
        self,
        download_url: str,
        destination: Path,
        headers: dict[str, str],
        verify: Callable[[Path], None] | None = None,
    ) -> None:
        """
        Stream `download_url` into `destination`, retrying transient failures.

        The body is written to a `.part` file that is only moved into place once it has been
        fully received, so a failed attempt can never leave a truncated asset in the cache.

        :param download_url: the url to fetch
        :param destination: the cache path to write the asset to
        :param headers: the headers to send with the request
        :raises HTTPStatusError: on a non-retryable http error, or one that kept failing
        :raises TransportError: if every attempt failed at the connection level
        :return: None
        """
        temporary = destination.with_name(f"{destination.name}.part")
        try:
            for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
                try:
                    async with self.client.stream(url=download_url, headers=headers, method="GET", follow_redirects=True) as response:
                        response.raise_for_status()
                        with open(temporary, "wb") as f:
                            async for chunk in response.aiter_bytes(chunk_size=8192):
                                f.write(chunk)
                    if verify is not None:
                        verify(temporary)
                    temporary.replace(destination)
                    return
                except (HTTPStatusError, TransportError) as error:
                    if attempt == DOWNLOAD_ATTEMPTS or not is_retryable(error):
                        raise
                    log.warn(
                        f"{Fore.YELLOW}Attempt {attempt}/{DOWNLOAD_ATTEMPTS} to download {destination.name} failed ({error}), "
                        f"retrying in {DOWNLOAD_RETRY_DELAY_SECONDS}s{Fore.RESET}"
                    )
                    await asyncio.sleep(DOWNLOAD_RETRY_DELAY_SECONDS)
        finally:
            temporary.unlink(missing_ok=True)

    async def _verified_jar(self, asset: Versionable, version: GTNHVersion, path: Path, force: bool) -> str:
        origin = version.origin
        assert origin is not None
        url = origin.download_url
        github = isinstance(origin, GitHubOrigin)
        if github and origin.asset_id is not None:
            url = f"https://api.github.com/repos/{origin.repo}/releases/assets/{origin.asset_id}"
        curseforge = isinstance(origin, CurseForgeOrigin)
        modrinth = isinstance(origin, ModrinthOrigin)
        expected = origin.digests.copy()
        if version.sha256:
            expected["sha256"] = version.sha256
        if github and "sha256" not in expected:
            url, digests = await self.artifacts.metadata(origin)
            expected.update(digests)

        observed = ""

        def verify(file: Path) -> None:
            nonlocal observed
            digests = file_hashes(file, {*expected, "sha256"})
            if any(digests[name] != value for name, value in expected.items()):
                raise IntegrityError(f"{asset.name} {version.version_tag}: JAR does not match its expected digest")
            observed = digests["sha256"]

        if path.is_file() and expected and (not github or "sha256" in expected) and (not (curseforge or modrinth) or version.sha256):
            try:
                verify(path)
            except IntegrityError:
                log.warn(f"{asset.name} {version.version_tag}: corrupt cache entry; deleting and redownloading from the recorded origin")
                path.unlink()
            else:
                if not force:
                    return observed

        # A legacy URL alone cannot establish the identity of the first CurseForge download.
        resolve = modrinth or not url or (curseforge and (not version.sha256 or bool(get_curseforge_api_key())))
        expected_url, remote = await self.artifacts.metadata(origin) if resolve else (url, {})
        if resolve and (curseforge or modrinth) and (not expected_url or urlsplit(expected_url).scheme != "https"):
            raise IntegrityError(f"{asset.name} {version.version_tag}: provider has no authorized HTTPS download for this file")
        for algorithm, digest in remote.items():
            if algorithm in expected and expected[algorithm] != digest:
                raise IntegrityError(f"{asset.name} {version.version_tag}: origin metadata no longer matches the catalog")
            expected[algorithm] = digest
        if not expected_url or urlsplit(expected_url).scheme not in {"https", "http"}:
            raise IntegrityError(f"{asset.name} {version.version_tag}: no recorded JAR download URL")
        for attempt in range(2):
            try:
                await self._download_file(expected_url, path, github_headers(expected_url), verify)
                return observed
            except IntegrityError:
                if attempt:
                    raise
                log.warn(f"{asset.name} {version.version_tag}: invalid download; retrying the recorded origin")
        raise AssertionError("Unreachable download retry")

    def _record_hashes(self, hashes: list[tuple[GTNHVersion, str]]) -> None:
        for version, digest in hashes:
            version.sha256 = digest
        if hashes and self.save is not None:
            try:
                self.save()
            except Exception:
                for version, _ in hashes:
                    version.sha256 = None
                raise

    async def download_asset(
        self,
        asset: Versionable,
        asset_version: str | None = None,
        is_github: bool = False,
        download_callback: Callable[[str], None] | None = None,
        error_callback: Callable[[str], None] | None = None,
        force_redownload: bool = False,
        pending_hashes: list[tuple[GTNHVersion, str]] | None = None,
    ) -> Path | None:
        if asset_version is None:
            asset_version = asset.latest_version

        asset_type = "Github" if is_github else "External"
        version = asset.get_version(asset_version)
        if not version or not version.filename or (version.origin is None and not version.download_url):
            log.error(
                f"{RED_CROSS} {Fore.RED}Version `{Fore.YELLOW}{asset_version}{Fore.RED}` not found for {asset_type} Asset "
                f"`{Fore.CYAN}{asset.name}{Fore.RED}`{Fore.RESET}"
            )
            if error_callback:
                error_callback(f"Version `{asset_version}` not found for {asset_type} Asset `{asset.name}`")
            return None

        private_repo = f" {Fore.MAGENTA}<PRIVATE REPO>{Fore.RESET}" if asset.private else ""

        log.debug(f"Downloading {asset_type} Asset `{Fore.CYAN}{asset.name}:{Fore.YELLOW}{asset_version}{Fore.RESET}` from {version.jar_page}{private_repo}")

        main_path = get_asset_version_cache_location(asset, version)
        digest = None
        if version.origin is not None:
            try:
                digest = await self._verified_jar(asset, version, main_path, force_redownload)
            except (HTTPStatusError, TransportError, OSError, ValueError, KeyError, TypeError) as error:
                message = f"Failed to verify {asset.name} {asset_version}: {error}"
                log.error(message)
                if error_callback:
                    error_callback(message)
                return None
            if download_callback:
                download_callback(main_path.name)
        files_to_download = [(main_path, version.download_url)] if version.origin is None and version.download_url else []
        for extra_asset in version.extra_assets:
            # Technic fetches the profile separately from the tag, not from a potentially stale asset ID.
            if extra_asset.download_url is not None and not (asset.name == "lwjgl3ify" and extra_asset.filename == "version.json"):
                files_to_download.append((get_asset_version_cache_location(asset, version, extra_asset.filename), extra_asset.download_url))

        for mod_filename, download_url in files_to_download:
            if os.path.exists(mod_filename) and not force_redownload:
                log.debug(f"{Fore.YELLOW}Skipping re-redownload of {mod_filename}{Fore.RESET}")
                if download_callback:
                    download_callback(str(mod_filename.name))
                continue

            try:
                await self._download_file(download_url, mod_filename, github_headers(download_url))
            except (HTTPStatusError, TransportError) as error:
                message = f"Failed to download `{asset_version}` of {asset_type} asset {mod_filename.name}: {error}"
                log.error(f"{RED_CROSS} {Fore.RED}{message}{Fore.RESET}")
                if error_callback:
                    error_callback(message)
                return None

            log.info(f"{GREEN_CHECK} Download successful `{mod_filename}`")
            if download_callback:
                download_callback(str(mod_filename.name))

        if digest is not None and version.sha256 is None:
            if pending_hashes is None:
                self._record_hashes([(version, digest)])
            else:
                pending_hashes.append((version, digest))
        return main_path

    async def download_release(
        self,
        release: GTNHRelease,
        download_callback: Callable[[float, str], None] | None = None,
        error_callback: Callable[[str], None] | None = None,
        ignore_translations: bool = False,
    ) -> list[Path]:
        """
        method to download all the mods required for a release of the pack

        :param release: Release to download
        :param download_callback: Callable that takes a float and a string in parameters. (mainly the method to update
                                  the progress bar that takes a progress step per call and the label used to display
                                  infos to the user)
        :param error_callback: Callable that takes a string in parameters indicating error messages
        :return: a list holding all the paths to the clientside mods and a list holding all the paths to the serverside
                mod.
        """
        release.validate_release(self.assets)
        log.debug(f"Downloading mods for Release `{Fore.LIGHTYELLOW_EX}{release.version}{Fore.RESET}`")
        errors: list[str] = []
        pending_hashes: list[tuple[GTNHVersion, str]] = []

        def report_error(message: str) -> None:
            errors.append(message)
            if error_callback:
                error_callback(message)

        # computation of the progress per mod for the progressbar
        selected, _ = release.selections(self.assets)
        delta_progress = 100 / (len(selected) + len(self.assets.translations.versions) + 1)

        # Download Mods
        downloaders = []

        def mod_callback(name):
            return download_callback(delta_progress, f"mod {name} downloaded!") if download_callback else None

        for mod, mod_version in selected.values():
            if mod_version.side != Side.NONE:
                downloaders.append(
                    self.download_asset(
                        mod,
                        mod_version.version,
                        is_github=mod.is_github(),
                        download_callback=mod_callback,
                        error_callback=report_error,
                        pending_hashes=pending_hashes,
                    )
                )

        def config_callback(name):
            return download_callback(delta_progress, f"config for release {release.version} downloaded!") if download_callback else None

        # download the modpack configs
        downloaders.append(
            self.download_asset(
                self.assets.config,
                release.config,
                is_github=True,
                download_callback=config_callback,
                error_callback=report_error,
            )
        )

        if not ignore_translations:
            # download the translations for the pack
            def translation_callback(name):
                return (
                    download_callback(delta_progress, f"localisation for {release.version.replace('-latest', '')} downloaded!") if download_callback else None
                )

            for language in self.assets.translations.versions:
                downloaders.append(
                    self.download_asset(
                        asset=self.assets.translations,
                        asset_version=language.version_tag,
                        is_github=True,
                        download_callback=translation_callback,
                        error_callback=report_error,
                        force_redownload=True,
                    )
                )

        downloaded: list[Path] = [d for d in await asyncio.gather(*downloaders) if d is not None]

        if errors:
            raise NoModAssetFound("Asset download failed:\n- " + "\n- ".join(errors))
        self._record_hashes(pending_hashes)

        return downloaded
