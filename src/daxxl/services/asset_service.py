import asyncio
import json
from collections.abc import Callable
from pathlib import Path

from colorama import Fore, Style
from gidgethub.httpx import GitHubAPI

from daxxl.defs import DevRelease

try:
    from packaging.version import LegacyVersion
except ImportError:
    from packaging_legacy.version import LegacyVersion

from daxxl.defs import (
    BLACKLISTED_REPOS_FILE,
    OTHER,
    ROOT_DIR,
    UNKNOWN,
    UNKNOWN_VERSION,
    ModSource,
    Side,
)
from daxxl.github.uri import GitHubURI
from daxxl.gtnh_logger import get_logger
from daxxl.models.artifact import GitHubOrigin, GitHubTracking, github_repo
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_config import GTNHConfig
from daxxl.models.gtnh_version import version_from_release
from daxxl.models.mod_info import GTNHModInfo
from daxxl.models.versionable import Versionable, full_version_refresh, version_is_newer, version_is_older, version_sort_key
from daxxl.services.artifact_service import RepublicationError, UnverifiedOriginChange
from daxxl.services.catalog_store import CURRENT_SCHEMA_VERSION, CatalogStore
from daxxl.services.github_client import GitHubClient
from daxxl.utils import AttributeDict, wait_for_file_io

log = get_logger(__name__)


class AssetService:
    def __init__(self, gh_client: GitHubClient, gh: GitHubAPI, org: str) -> None:
        self.gh_client = gh_client
        self.gh = gh
        self.org = org
        self.uri = GitHubURI(org)
        self.store = CatalogStore(ROOT_DIR)
        self.assets = self.load_assets()

    @property
    def repo_blacklist_path(self) -> Path:
        return ROOT_DIR / BLACKLISTED_REPOS_FILE

    def load_assets(self) -> AvailableAssets:
        return self.store.load()

    def save_assets(self) -> None:
        self.store.save(self.assets)

    def add_mod(self, mod: GTNHModInfo) -> None:
        if self.store.schema()["schema_version"] == CURRENT_SCHEMA_VERSION:
            self.store.save_mod(mod, assets=self.assets)
            self.assets.add_mod(mod)
            return
        candidate = self.assets.copy(update={"mods": self.assets.mods.copy()}, exclude={"_modmap"})
        candidate.add_mod(mod)
        self.store.save(candidate)
        self.assets.mods[:] = candidate.mods
        self.assets.refresh_modmap()

    def load_blacklisted_repos(self) -> set[str]:
        with open(self.repo_blacklist_path) as f:
            return set(json.loads(f.read()))

    async def add_github_mod(self, name: str) -> GTNHModInfo | None:
        """
        Attempts to add a mod from a github repo
        :param name: Name of the github repo
        :return: The ModInfo, if any, that was created
        """
        log.info(f"Trying to add `{name}`.")

        new_repo = await self.gh_client.get_repo(name)
        if self.assets.has_mod(new_repo.name):
            log.debug(f"Mod `{name}` already exists.")
            return None

        new_mod = await self.mod_from_repo(new_repo)
        candidate = self.assets.copy(update={"mods": [*self.assets.mods, new_mod]}, exclude={"_modmap"})
        revision = candidate._catalog_revision
        if self.store.schema()["schema_version"] == CURRENT_SCHEMA_VERSION:
            await wait_for_file_io(asyncio.to_thread(self.store.save_mod, new_mod, assets=candidate))
        else:
            await wait_for_file_io(asyncio.to_thread(self.store.save, candidate))
        self.assets.add_mod(new_mod)
        if revision is not None and candidate._catalog_revision is not None and self.assets._catalog_revision is not None:
            self.assets._catalog_revision = self.assets._catalog_revision | {
                key: value for key, value in candidate._catalog_revision.items() if revision.get(key) != value
            }

        log.info(f"Successfully added {name}!")
        return new_mod

    async def delete_mod(self, name: str) -> bool:
        """
        Attempts to delete a mod from the assets.

        :param name: the name of the repository/mod
        :return: true if the repo has been deleted from assets
        """
        log.info(f"Trying to delete `{name}`.")

        if not self.assets.has_mod(name):
            log.warn(f"Mod `{name}` is not present in the assets.")
            return False

        candidate = self.assets.copy(update={"mods": [mod for mod in self.assets.mods if mod.name != name]}, exclude={"_modmap"})
        await wait_for_file_io(asyncio.to_thread(self.store.save, candidate))
        self.assets.mods[:] = candidate.mods
        self.assets._catalog_revision = candidate._catalog_revision
        self.assets.refresh_modmap()

        log.info(f"Successfully deleted {name}!")
        return True

    async def regen_github_assets(self, callback: Callable[[float, str], None] | None = None) -> list[str]:
        log.debug("refreshing all the github mods")
        repo_names = [mod.name for mod in self.assets.mods if mod.auto_update or ("auto_update" not in mod.__fields_set__ and mod.source == ModSource.github)]
        if not repo_names:
            log.warn(f"{Fore.YELLOW}No github mods in the assets, nothing to refresh{Fore.RESET}")
            return []

        delta_progress: float = 100 / len(repo_names)
        skipped = []
        for repo_name in repo_names:
            if not await self.regen_github_repo_asset(repo_name, callback=callback, delta_progress=delta_progress):
                skipped.append(repo_name)
        return skipped

    async def regen_github_repo_asset(
        self,
        repo_name: str,
        callback: Callable[[float, str], None] | None = None,
        delta_progress: float | None = None,
    ) -> bool:

        if callback is not None and delta_progress is not None:
            callback(delta_progress, f"regenerating assets for {repo_name}")
        if not self.assets.has_mod(repo_name):
            await self.add_github_mod(repo_name)
            return True
        current = self.assets._modmap[repo_name]
        if "auto_update" in current.__fields_set__:
            if current.auto_update is None:
                return False
            original = current.copy(deep=True)
            refreshed = original.copy(deep=True)
            changed = await self.update_tracked_mod(refreshed)
            if changed:
                candidate = self.assets.copy(exclude={"_modmap"})
                revision = candidate._catalog_revision
                await wait_for_file_io(asyncio.to_thread(self.store.save_mod, refreshed, original=original, assets=candidate))
                # Publish the record and its revision together, after the worker finishes.
                self.assets.update_mod(refreshed)
                if revision is not None and candidate._catalog_revision is not None and self.assets._catalog_revision is not None:
                    self.assets._catalog_revision = self.assets._catalog_revision | {
                        key: value for key, value in candidate._catalog_revision.items() if revision.get(key) != value
                    }
            return True
        repo = await self.gh_client.get_repo(repo_name)
        refreshed = current.copy(deep=True)
        refreshed.versions = []
        refreshed.latest_version = UNKNOWN_VERSION
        refreshed.side = Side.BOTH
        await self.update_github_mod_from_repo(refreshed, repo, refresh=True)
        await self.update_versions_from_repo(refreshed, repo)
        if not refreshed.versions and current.versions:
            log.warn(f"No versions found for {repo_name}; existing history kept")
            return False
        refreshed.side = current.side
        self.assets.update_mod(refreshed)
        await wait_for_file_io(asyncio.to_thread(self.save_assets))
        return True

    async def regen_config_assets(self) -> None:
        config = self.assets.config.copy(deep=True)
        config.archived_versions = []
        with full_version_refresh(config, latest_version_floor="0.0.0"):
            await self.update_versionable_from_repo(config, await self.gh_client.get_repo(config.name))
        config.archived_versions = [version.version_tag for version in self.assets.config.versions if not config.has_version(version.version_tag)]
        for version in self.assets.config.versions:
            if not config.has_version(version.version_tag):
                config.add_version(version)
        candidate = self.assets.copy(update={"config": config}, exclude={"_modmap"})
        await wait_for_file_io(asyncio.to_thread(self.store.save, candidate))
        self.assets.config = config
        self.assets._catalog_revision = candidate._catalog_revision

    async def regen_translation_assets(self) -> None:
        translations = self.assets.translations.copy(deep=True)
        with full_version_refresh(translations):
            await self.update_translations_from_repo(translations, await self.gh_client.get_repo(translations.name))
        candidate = self.assets.copy(update={"translations": translations}, exclude={"_modmap"})
        await wait_for_file_io(asyncio.to_thread(self.store.save, candidate))
        self.assets.translations = translations
        self.assets._catalog_revision = candidate._catalog_revision

    async def mod_from_repo(self, repo: AttributeDict, side: Side = Side.BOTH) -> GTNHModInfo:
        mod = GTNHModInfo(
            name=repo.name,
            license=await self.gh_client.get_license_from_repo(repo),
            repo_url=repo.html_url,
            maven=await self.gh_client.get_maven(repo.name),
            side=side,
            latest_version=UNKNOWN_VERSION,
            private=repo.private,
        )

        if self.store.schema()["schema_version"] == CURRENT_SCHEMA_VERSION:
            mod.auto_update = GitHubTracking(repo=repo.get("full_name") or github_repo(repo.html_url) or f"{self.org}/{repo.name}")
            mod.legacy_section = "github_mods"
            await self.update_tracked_mod(mod)
            return mod
        await self.update_versions_from_repo(mod, repo)

        return mod

    async def update_tracked_mod(self, mod: GTNHModInfo, release_version: str | None = None) -> bool:
        if mod.auto_update is None:
            return False
        repo = mod.auto_update.repo
        releases = self.gh.getiter(f"https://api.github.com/repos/{repo}/releases")
        existing = {version.version_tag: version for version in mod.versions}
        additions = []
        discovered_hashes = []
        for release in [AttributeDict(item) async for item in releases]:
            if release_version == DevRelease.DAILY.value and release.tag_name.endswith("-pre"):
                continue
            old = existing.get(release.tag_name)
            if old is not None and (not isinstance(old.origin, GitHubOrigin) or old.origin.repo.casefold() != repo.casefold()):
                continue
            candidate = version_from_release(
                release,
                mod.versionable_type,
                repo=repo,
                recorded_origin=old.origin if old is not None and isinstance(old.origin, GitHubOrigin) else None,
            )
            if candidate is None:
                continue
            if old is None:
                candidate.required_mirrors = mod.expected_mirror_platforms.copy()
                additions.append(candidate)
                continue
            assert isinstance(old.origin, GitHubOrigin) and isinstance(candidate.origin, GitHubOrigin)
            previous_hash = old.sha256 or old.origin.digests.get("sha256")
            previous_id = old.origin.asset_id
            changed_id = previous_id is not None and previous_id != candidate.origin.asset_id
            if changed_id and candidate.sha256 is None:
                raise UnverifiedOriginChange(
                    f"{mod.name} {old.version_tag}: asset ID changed from {previous_id} to {candidate.origin.asset_id}, "
                    "but GitHub supplied no SHA-256 for the replacement"
                )
            if changed_id or (previous_hash and candidate.sha256 and previous_hash != candidate.sha256):
                raise RepublicationError(
                    f"{mod.name} {old.version_tag}: origin changed from asset {previous_id} ({previous_hash}) "
                    f"to {candidate.origin.asset_id} ({candidate.sha256}); review the republication explicitly"
                )
            if previous_id == candidate.origin.asset_id and candidate.sha256 and old.sha256 is None:
                discovered_hashes.append((old, candidate.sha256))
        for candidate in additions:
            mod.add_version(candidate)
        for version, digest in discovered_hashes:
            version.sha256 = digest
            if version.origin is not None:
                version.origin.digests = version.origin.digests | {"sha256": digest}
        return bool(additions or discovered_hashes)

    async def update_versionable_from_repo(self, versionable: Versionable, repo: AttributeDict, release_version: str | None = None) -> bool:
        """
        Attempt to update a versionable asset from a github repository.
        :param versionable: The asset to check for update
        :param repo: The repo corresponding to the asset
        :return: True if the asset, or any releases were updated; False otherwise
        """
        if isinstance(versionable, GTNHConfig):
            return await self.update_versions_from_repo(versionable, repo, release_version=release_version)
        version_updated = False
        versionable_updated = False
        version_outdated = False
        log.debug(f"Checking {Fore.CYAN}{versionable.name}:{Fore.YELLOW}{versionable.latest_version}{Fore.RESET} for updates")

        if release_version == DevRelease.DAILY.value:
            if isinstance(versionable, GTNHModInfo):
                await self.update_github_mod_from_repo(versionable, repo)
            await self.update_versions_from_repo(versionable, repo, release_version=release_version)

            latest = versionable.get_latest_version(exclude_pre=True)
            versionable.latest_version = latest.version_tag if latest is not None else UNKNOWN_VERSION

            return True

        latest_release = await self.gh_client.get_latest_github_release(repo)

        latest_version = latest_release.tag_name if latest_release else UNKNOWN_VERSION

        if version_is_newer(latest_version, versionable.latest_version):
            # Candidate update found
            version_updated = True
            log.debug(f"Found candidate newer version for mod {Fore.CYAN}{versionable.name}:{Fore.YELLOW}{latest_version}{Fore.RESET}")
        elif version_is_older(latest_version, versionable.latest_version):
            log.warn(
                f"Latest release by date for mod {Fore.CYAN}{versionable.name}:{Fore.RED}{latest_version}"
                f"{Fore.RESET} is LOWER than the current latest release per DreamAssembler: "
                f"{Fore.RED}{versionable.latest_version}{Fore.RESET}"
            )
            version_outdated = True
            versionable.needs_attention = True

        if isinstance(versionable, GTNHModInfo):
            versionable_updated |= await self.update_github_mod_from_repo(versionable, repo)

        # Versionable
        if version_updated or not versionable.versions:
            versionable_updated |= await self.update_versions_from_repo(versionable, repo, release_version=release_version)

        if versionable_updated:
            versionable.needs_attention = False
            log.debug(f"Updated {Fore.CYAN}{versionable.name}{Fore.RESET}!")

        return versionable_updated or version_outdated  # If outdated we've flagged it and want to save the asset

    async def update_github_mod_from_repo(self, mod: GTNHModInfo, repo: AttributeDict, *, refresh: bool = False) -> bool:
        """
        Additional updates only applicable to a mod
        :param mod: The mod to check for update
        :param repo: The repo corresonding to the mod
        :return: True if the mod, or any releases were updated
        """
        mod_updated = False
        if refresh or mod.license in [UNKNOWN, OTHER]:
            mod_license = await self.gh_client.get_license_from_repo(repo)
            if mod_license is not None and mod.license != mod_license:
                log.info(f"Updated License: {mod_license}")
                mod.license = mod_license
                mod_updated = True

        if refresh or mod.repo_url is None:
            repo_url = repo.get("html_url")
            if repo_url and mod.repo_url != repo_url:
                mod.repo_url = repo_url
                log.info(f"Updated Repo URL: {mod.repo_url}")
                mod_updated = True

        if mod.maven is None:
            maven = await self.gh_client.get_maven(mod.name)
            if maven:
                mod.maven = maven
                log.debug(f"Updated Maven: {mod.maven}")
                mod_updated = True

        if mod.private != repo.get("private"):
            mod.private = bool(repo.get("private"))
            log.info(f"Updated Private Repo Status: {mod.private}")
            mod_updated = True

        return mod_updated

    async def update_translations_from_repo(self, versionable: Versionable, repo: AttributeDict) -> bool:
        log.debug(f"Checking {Fore.CYAN}{versionable.name}{Fore.RESET} for updates")

        await self.update_versions_from_repo(versionable, repo, for_translation=True)

        versionable.needs_attention = False
        log.debug(f"Updated {Fore.CYAN}{versionable.name}{Fore.RESET}!")

        return True

    async def update_versions_from_repo(
        self, asset: Versionable, repo: AttributeDict, for_translation: bool = False, release_version: str | None = None
    ) -> bool:
        # dont update mods with a side of NONE
        if isinstance(asset, GTNHModInfo):
            if asset.side == Side.NONE:
                return False

        releases = [AttributeDict(r) async for r in self.gh.getiter(self.uri.releases(repo.name))]
        if for_translation:
            releases = [r for r in releases if r.tag_name.endswith("-latest")]

        if isinstance(asset, GTNHConfig):
            versions = [version for release in releases if (version := version_from_release(release, asset.versionable_type)) is not None]
            available = {version.version_tag for version in versions}
            archived = [version.version_tag for version in asset.versions if version.version_tag not in available]
            changed = archived != asset.archived_versions
            previous_latest = asset.latest_version
            asset.archived_versions = archived
            for version in versions:
                if asset.get_version(version.version_tag) != version:
                    asset.add_version(version)
                    changed = True
            latest = asset.get_latest_version(exclude_pre=release_version == DevRelease.DAILY.value)
            asset.latest_version = latest.version_tag if latest else UNKNOWN_VERSION
            return changed or previous_latest != asset.latest_version

        # Sorted releases, newest version first
        sorted_releases: list[AttributeDict] = sorted(releases, key=lambda r: LegacyVersion(r.tag_name), reverse=True)

        if release_version == DevRelease.DAILY.value:
            sorted_releases = [r for r in sorted_releases if not r.tag_name.endswith("-pre")]
            # if latest version is a -pre release, reset to latest valid release
            if asset.latest_version.endswith("-pre"):
                if sorted_releases:
                    asset.latest_version = sorted_releases[0].tag_name
                else:
                    asset.latest_version = "0.0.0-pre"

        old_latest_version = asset.latest_version
        version_updated = False

        asset.versions = sorted(asset.versions, key=version_sort_key)

        for release in sorted_releases:
            if asset.has_version(release.tag_name):
                if for_translation:
                    # Just skip it if we find a duplicate translation release, don't bail entirely
                    continue
                if release.tag_name == old_latest_version:
                    # Hit the old latest version, no more newer releases
                    break

            version = version_from_release(release, asset.versionable_type)
            if not version:
                continue

            if for_translation:
                log.info(f"Updating version for `{Fore.CYAN}{asset.name}{Fore.RESET}` -> {Fore.GREEN}{version.version_tag}{Style.RESET_ALL}")
                asset.latest_version = version.version_tag
            elif version_is_newer(version.version_tag, asset.latest_version):
                log.info(
                    f"Updating latest version for `{Fore.CYAN}{asset.name}{Fore.RESET}` "
                    f"{Style.DIM}{Fore.GREEN}{asset.latest_version}{Style.RESET_ALL} -> "
                    f"{Fore.GREEN}{version.version_tag}{Style.RESET_ALL}"
                )
                asset.latest_version = version.version_tag

            if not asset.has_version(release.tag_name):
                log.debug(f"Adding version {Fore.GREEN}`{version.version_tag}`{Style.RESET_ALL} for asset `{Fore.CYAN}{asset.name}{Fore.RESET}`")
                asset.add_version(version)

            version_updated = True

        return version_updated

    def set_mod_side(self, mod_name: str, side: Side) -> bool:
        if self.assets.has_mod(mod_name):
            mod: GTNHModInfo = self.assets.get_mod(mod_name)
        else:
            log.error(f"Release `{Fore.RED}{mod_name} is not a github mod{Fore.RESET}")
            return False

        if mod.side == side:
            log.warn(f"{Fore.YELLOW}{mod.name}'s side is already set to {side}{Fore.RESET}")
            return False

        updated = mod.copy(update={"side": side})
        candidate = self.assets.copy(update={"mods": [updated if entry is mod else entry for entry in self.assets.mods]}, exclude={"_modmap"})
        self.store.save(candidate)
        self.assets.update_mod(updated)
        self.assets._catalog_revision = candidate._catalog_revision

        log.info(f"{Fore.GREEN}Side of {mod.name} has been set to {side}{Fore.RESET}")
        return True

    async def get_missing_repos(self, blacklisted_repos: set[str]) -> set[str]:
        """
        Return the list of mod repositories that are on github, not blacklisted, and not included in github_mods
        :param all_repos: A dictionary of [repo_name, Repository]
        :return: Set of repo names missing
        """
        all_repo_names = set((await self.gh_client.get_all_repos()).keys())
        all_github_mod_names = set(self.assets._modmap.keys())
        return all_repo_names - all_github_mod_names - blacklisted_repos

    def get_missing_mavens(self) -> set[str]:
        """
        Return the list of github mods that are missing a maven
        :return: Set of repo anmes missing mavens
        """
        all_github_mod_names = set(k for k, v in self.assets._modmap.items() if v.maven is None)
        return all_github_mod_names
