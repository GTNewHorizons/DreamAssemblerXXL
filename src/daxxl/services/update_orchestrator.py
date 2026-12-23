import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from colorama import Fore

from daxxl.defs import RED_CROSS, ModSource
from daxxl.exceptions import RepoNotFoundException
from daxxl.gtnh_logger import get_logger
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.versionable import Versionable, full_version_refresh
from daxxl.services.artifact_service import RepublicationError, UnverifiedOriginChange
from daxxl.services.asset_service import AssetService
from daxxl.services.github_client import GitHubClient
from daxxl.utils import AttributeDict, wait_for_file_io

log = get_logger(__name__)

AssetUpdateFailure = tuple[str | None, str]


class AssetUpdateError(ValueError):
    def __init__(self, errors: list[AssetUpdateFailure], *, write_error: ValueError | OSError | None = None) -> None:
        self.errors = errors
        self.write_error = write_error
        outcome = "Catalog refresh failed; no updates saved:" if write_error is None else "Catalog refresh failed while saving:"
        super().__init__(outcome + "\n" + "\n".join(message for _, message in errors))


class AssetUpdateOrchestrator:
    def __init__(self, gh_client: GitHubClient, asset_service: AssetService, assets: AvailableAssets) -> None:
        self.gh_client = gh_client
        self.asset_service = asset_service
        self.assets = assets

    @staticmethod
    async def _run_safely(name: str, coro: "Coroutine[Any, Any, bool]", errors: list[AssetUpdateFailure], mod_name: str | None = None) -> bool:
        """
        Await `coro`, recording an error message tagged with `name` in `errors` instead of
        letting the exception propagate out of the batch of concurrently-checked assets.

        :param name: asset name
        :param coro: the update coroutine to run
        :param errors: shared list of (mod name or None, message) failures
        :param mod_name: catalog mod identity, absent for config and translations
        :return: the coroutine's result, or False if it raised
        """
        try:
            return await coro
        except Exception as error:
            message = f"Failed to update {name}: {error}"
            errors.append((mod_name, message))
            try:
                log.error(f"{RED_CROSS} {Fore.RED}{message}{Fore.RESET}")
            except UnicodeEncodeError:
                log.error(message.encode("ascii", "backslashreplace").decode())
            if isinstance(error, (RepublicationError, UnverifiedOriginChange)):
                raise
            return False

    async def update_all(
        self,
        mods_to_update: list[str] | None = None,
        progress_callback: Callable[[float, str], None] | None = None,
        global_progress_callback: Callable[[str], None] | None = None,
        release_version: str | None = None,
    ) -> list[AssetUpdateFailure]:
        """
        :return: (mod name or None, message) failures, empty if all succeeded
        """
        before = await asyncio.to_thread(lambda: self.assets.copy(deep=True, exclude={"_modmap"}))
        try:
            updated, errors = await self.update_available_assets(
                mods_to_update,
                progress_callback=progress_callback,
                global_progress_callback=global_progress_callback,
                release_version=release_version,
            )
            if updated:
                try:
                    await wait_for_file_io(asyncio.to_thread(self.asset_service.save_assets))
                except (ValueError, OSError) as error:
                    if errors:
                        raise AssetUpdateError([*errors, (None, str(error))], write_error=error) from error
                    raise
        except BaseException:
            self.assets.mods[:] = before.mods
            self.assets.config = before.config
            self.assets.translations = before.translations
            self.assets._catalog_revision = before._catalog_revision
            self.assets.refresh_modmap()
            raise
        return errors

    async def _refresh_translations(self, repo: AttributeDict | None) -> bool:
        """
        Rebuild the translation versions from scratch, as their release tags can't be version checked.

        The existing versions are only discarded once the rebuild succeeds, so a failed refresh
        can't end up saved to the asset manifest as an empty translation list.

        :param repo: the translations repo, or None if it wasn't among the org's repos
        :raises RepoNotFoundException: if `repo` is None
        :return: True if the translations were updated
        """
        if repo is None:
            raise RepoNotFoundException(f"no repo named {self.assets.translations.name} in the {self.gh_client.org} org")

        with full_version_refresh(self.assets.translations):
            return await self.asset_service.update_translations_from_repo(self.assets.translations, repo)

    async def update_available_assets(
        self,
        assets_to_update: list[str] | None = None,
        progress_callback: Callable[[float, str], None] | None = None,
        global_progress_callback: Callable[[str], None] | None = None,
        release_version: str | None = None,
    ) -> tuple[bool, list[AssetUpdateFailure]]:

        if global_progress_callback is not None:
            global_progress_callback("Downloading data from Github")

        v2 = any("auto_update" in mod.__fields_set__ for mod in self.assets.mods)
        all_repos = {} if v2 else await self.gh_client.get_all_repos()
        lookup_failed = False

        async def update_repo_asset(asset: Versionable) -> bool:
            nonlocal lookup_failed
            try:
                repo = await self.gh_client.get_repo(asset.name) if v2 else all_repos.get(asset.name)
                if repo is None:
                    raise RepoNotFoundException(f"no repo named {asset.name} in the {self.gh_client.org} org")
            except Exception:
                lookup_failed = True
                raise
            if asset is self.assets.translations:
                return await self._refresh_translations(repo)
            return await self.asset_service.update_versionable_from_repo(asset, repo, release_version)

        errors: list[AssetUpdateFailure] = []
        tasks = []
        to_update_from_repos: list[Versionable] = [
            mod for mod in self.assets.mods if mod.auto_update is not None or (not v2 and mod.source == ModSource.github)
        ]
        to_update_from_repos.append(self.assets.config)

        delta_progress: float = 100 / len(to_update_from_repos)
        if global_progress_callback is not None:
            global_progress_callback("Updating assets")

        for asset in to_update_from_repos:
            if assets_to_update and asset.name not in assets_to_update:
                if progress_callback is not None:
                    progress_callback(delta_progress, "")
                continue  # skipped mod is part of the process so we update the progress

            if progress_callback is not None:
                progress_callback(delta_progress, f"updating {asset.name}")

            if v2 and asset is not self.assets.config:
                from daxxl.models.mod_info import GTNHModInfo

                assert isinstance(asset, GTNHModInfo)
                tasks.append(self._run_safely(asset.name, self.asset_service.update_tracked_mod(asset, release_version), errors, asset.name))
                continue
            tasks.append(self._run_safely(asset.name, update_repo_asset(asset), errors, None if asset is self.assets.config else asset.name))

        # update translation manually because version check cannot work on this repo given the nature of the releases
        tasks.append(self._run_safely(self.assets.translations.name, update_repo_asset(self.assets.translations), errors))

        gathered = await asyncio.gather(*tasks, return_exceptions=True)
        for result in gathered:
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result
        if any(isinstance(result, Exception) for result in gathered) or (v2 and release_version is not None and lookup_failed):
            raise AssetUpdateError(errors)
        return any(gathered), errors
