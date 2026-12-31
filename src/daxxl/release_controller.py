import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from colorama import Fore

from daxxl.app_context import AppContext
from daxxl.assembler.assembler_controller import ReleaseAssemblerController, write_release_changelog
from daxxl.assembler.platforms.technic import TechnicAssembler
from daxxl.defs import Archive, DevRelease, Side
from daxxl.exceptions import InvalidReleaseException, ReleaseNotFoundException, SideAlreadySetException
from daxxl.gtnh_logger import get_logger
from daxxl.models.gtnh_config import GTNHConfig
from daxxl.models.gtnh_release import GTNHRelease
from daxxl.models.mod_info import GTNHModInfo
from daxxl.models.mod_version_info import ModVersionInfo
from daxxl.utils import wait_for_file_io

logger = get_logger(__name__)

# archives built for a full release, in build order
FULL_RELEASE_ARCHIVES: list[tuple[Side, Archive]] = [
    (Side.CLIENT, Archive.ZIP),
    (Side.CLIENT, Archive.PRISM),
    (Side.CLIENT, Archive.TECHNIC),
    (Side.CLIENT_JAVA9, Archive.CURSEFORGE),
    (Side.CLIENT, Archive.MODRINTH),
    (Side.CLIENT_JAVA9, Archive.MOBILE),
    (Side.CLIENT_JAVA9, Archive.PRISM),
    (Side.SERVER_JAVA9, Archive.ZIP),
    (Side.SERVER, Archive.ZIP),
]

# archives built for a beta/RC release, in build order
BETA_RELEASE_ARCHIVES: list[tuple[Side, Archive]] = [
    (Side.CLIENT, Archive.ZIP),
    (Side.SERVER, Archive.ZIP),
    (Side.SERVER_JAVA9, Archive.ZIP),
    (Side.CLIENT, Archive.PRISM),
    (Side.CLIENT_JAVA9, Archive.PRISM),
    (Side.CLIENT_JAVA9, Archive.MOBILE),
]


def _noop(*_: Any) -> None:
    pass


class ReleaseController:
    """
    UI-agnostic controller holding the release state and business operations of the GUI.

    It never touches Tkinter: progress reporting goes through the callbacks passed to the
    constructor, and user-facing outcomes are reported by raising typed exceptions
    (see daxxl.exceptions) or returning results the UI layer can render.
    """

    def __init__(
        self,
        progress_callback: Callable[[float, str], None] = _noop,
        global_callback: Callable[[float, str], None] = _noop,
        global_reset_callback: Callable[[], None] = _noop,
        current_task_reset_callback: Callable[[], None] = _noop,
        confirm_legacy_cache: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        """
        Constructor of the ReleaseController class.

        :param progress_callback: callback updating the current task progress bar
        :param global_callback: callback updating the global progress bar
        :param global_reset_callback: callback resetting the global progress bar
        :param current_task_reset_callback: callback resetting the current task progress bar
        """
        self.delta_progress_callback = progress_callback
        self.global_callback = global_callback
        self.global_reset_callback = global_reset_callback
        self.current_task_reset_callback = current_task_reset_callback
        self.confirm_legacy_cache = confirm_legacy_cache

        self._client: httpx.AsyncClient | None = None
        self._context: AppContext | None = None

        self.github_mods: dict[str, ModVersionInfo] = {}  # name <-> version of github mods mappings for the current release
        self.gtnh_config: str = ""  # modpack asset version
        self.external_mods: dict[str, ModVersionInfo] = {}  # name <-> version of external mods mappings for the current release
        self.version: str = ""  # modpack release name
        self.last_version: str | None = None  # last version of the release
        self._loaded_release: GTNHRelease | None = None

        self.delta_progress: float = 0  # progression between 2 tasks (in %) for the global progress bar
        self._assembler_controller: ReleaseAssemblerController | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        """
        Internal getter for the httpx client instance, creating it if it doesn't exist.

        :return: the httpx client instance
        """
        if self._client is None:
            self._client = httpx.AsyncClient(http2=True)
        return self._client

    async def get_context(self) -> AppContext:
        """
        Getter for the context instance, creating it if it doesn't exist.

        :return: the context instance
        """
        if self._context is None:
            self._context = AppContext(await self._get_client())
            self._context.downloader.confirm_legacy_cache = self.confirm_legacy_cache
        return self._context

    async def close(self) -> None:
        """
        Release the http client resources.

        :return: None
        """
        self._assembler_controller = None
        if self._client is not None:
            await self._client.aclose()

    def add_github_mod(self, name: str, version: str) -> None:
        """
        add a mod to inmemory github modlist.

        :param name: mod name
        :param version: mod version
        :return: None
        """
        self.github_mods[name] = ModVersionInfo(version=version)

    def delete_github_mod(self, name: str) -> None:
        """
        remove a mod from inmemory github modlist.

        :param name: mod name
        :return: None
        """
        self.github_mods.pop(name, None)

    def add_external_mod(self, name: str, version: str) -> None:
        """
        add a mod to inmemory external modlist.

        :param name: mod name
        :param version: mod version
        :return: None
        """
        self.external_mods[name] = ModVersionInfo(version=version)

    def delete_external_mod(self, name: str) -> None:
        """
        remove a mod from inmemory external modlist.

        :param name: mod name
        :return: None
        """
        self.external_mods.pop(name, None)

    def get_github_mods(self) -> dict[str, ModVersionInfo]:
        """
        Getter for self.github_mods.

        :return: self.github_mods
        """
        return self.github_mods

    def get_external_mods(self) -> dict[str, ModVersionInfo]:
        """
        Getter for self.external_mods.

        :return: self.external_mods
        """
        return self.external_mods

    def set_github_mod_version(self, github_mod_name: str, mod_version: str) -> None:
        """
        Callback used when a github mod version is selected.

        :param github_mod_name: mod name
        :param mod_version: mod version
        :return: None
        """
        if github_mod_name in self.github_mods:
            self.github_mods[github_mod_name].version = mod_version

    def set_external_mod_version(self, external_mod_name: str, mod_version: str) -> None:
        """
        Callback used when an external mod version is selected.

        :param external_mod_name: mod name
        :param mod_version: mod version
        :return: None
        """
        if external_mod_name in self.external_mods:
            self.external_mods[external_mod_name].version = mod_version

    def set_modpack_version(self, modpack_version: str) -> None:
        """
        Callback used when a modpack version is selected.

        :param modpack_version: modpack version
        :return: None
        """
        self.gtnh_config = modpack_version

    def _set_mod_side(
        self,
        mods: dict[str, ModVersionInfo],
        mod_name: str,
        side: Side,
        get_default_version: Callable[[], str],
    ) -> None:
        """
        Change the side of a mod in the given dict (github_mods or external_mods),
        creating the entry if it does not exist or deleting the entry if side is Side.NONE.

        :param mods: the given dict (github_mods or external_mods)
        :param mod_name: mod name
        :param side: new Side
        :param get_default_version: callback giving the default value if the entry does not exist in the dict
        :raises SideAlreadySetException: if the mod is already on the given side
        :return: None
        """
        previous_side = mods[mod_name].side if mod_name in mods else Side.NONE
        if previous_side == side:
            raise SideAlreadySetException(f"{mod_name}'s side is already set to {side}")

        if side == Side.NONE:
            del mods[mod_name]
        elif previous_side == Side.NONE:
            mods[mod_name] = ModVersionInfo(version=get_default_version(), side=side)
        else:
            mods[mod_name].side = side

    def set_github_mod_side(self, mod_name: str, side: Side, get_default_version: Callable[[], str]) -> None:
        """
        Method used to set the side of a github mod.

        :param mod_name: the mod name
        :param side: side of the pack, None if use default
        :param get_default_version: callback giving the version to use when the mod is not in the release yet
        :raises SideAlreadySetException: if the mod is already on the given side
        :return: None
        """
        self._set_mod_side(self.github_mods, mod_name, side, get_default_version)

    def set_external_mod_side(self, mod_name: str, side: Side, get_default_version: Callable[[], str]) -> None:
        """
        Method used to set the side of an external mod.

        :param mod_name: the mod name
        :param side: side of the pack
        :param get_default_version: callback giving the version to use when the mod is not in the release yet
        :raises SideAlreadySetException: if the mod is already on the given side
        :return: None
        """
        self._set_mod_side(self.external_mods, mod_name, side, get_default_version)

    async def set_mod_side_default(self, mod_name: str, side: Side) -> bool:
        """
        Set the mod side to the given side no matter what is its source (github or external).

        :param mod_name: mod name
        :param side: the default side to apply
        :raises SideAlreadySetException: if the mod is already on the given side
        :return: False if the side couldn't be set
        """
        context: AppContext = await self.get_context()
        previous_side: Side = context.assets.get_mod(mod_name).side
        if previous_side == side:
            raise SideAlreadySetException(f"{mod_name}'s side is already set on {side}")

        return await wait_for_file_io(asyncio.to_thread(context.asset_service.set_mod_side, mod_name, side))

    async def add_exclusion(self, side: Side, exclusion: str) -> bool:
        """
        Method used to add an file exclusion to the corresponding side's exclusion list.

        :param side: side of the modpack
        :param exclusion: the string corresponding to the file exclusion
        :return: True if the exclusion was added, False if it was already present
        """
        context: AppContext = await self.get_context()
        return context.persistence.update_exclusion(context.mod_pack, side, exclusion, remove=False)

    async def delete_exclusion(self, side: Side, exclusion: str) -> bool:
        """
        Method used to remove a file exclusion from the corresponding side's exclusion list.

        :param side: side of the modpack
        :param exclusion: the string corresponding to the file exclusion
        :return: True if the exclusion was removed, False if it wasn't present
        """
        context: AppContext = await self.get_context()
        return context.persistence.update_exclusion(context.mod_pack, side, exclusion, remove=True)

    async def get_modpack_exclusions(self, side: Side) -> list[str]:
        """
        Method used to gather the file exclusion list of the modpack corresponding to the provided side.

        :param side: side of the pack
        :return: list of strings corresponding to the file exclusions
        """
        context: AppContext = await self.get_context()
        if side == Side.CLIENT:
            return sorted([exclusion for exclusion in context.mod_pack.client_exclusions])
        elif side == Side.SERVER:
            return sorted([exclusion for exclusion in context.mod_pack.server_exclusions])
        else:
            raise ValueError(f"side {side} is an invalid side")

    async def get_repos(self) -> list[str]:
        """
        Method to grab all the repo names known.

        :return: a list of github mod names
        """
        context: AppContext = await self.get_context()
        return [x.name for x in context.assets.mods if x.is_github()]

    async def get_external_modlist(self) -> list[str]:
        """
        Method to get all the external mods from the assets.

        :return: a list of string with all the external mods available
        """
        context: AppContext = await self.get_context()
        return [mod.name for mod in context.assets.mods if not mod.is_github()]

    async def get_modpack_versions(self) -> list[str]:
        """
        Method used to gather all the version of the GT-New-Horizons-Modpack repo.

        :return: a list of all the versions available.
        """
        context: AppContext = await self.get_context()
        modpack_config: GTNHConfig = context.assets.config
        return [version.version_tag for version in modpack_config.versions]

    async def get_releases(self) -> list[GTNHRelease]:
        """
        Method used to return a list of known releases with valid metadata.
        The list is sorted in ascending order (from oldest to the latest).

        :return: a sorted list of all the gtnh releases available
        """
        context: AppContext = await self.get_context()

        releases: list[GTNHRelease] = []

        # if there is any release, chose last
        if len(context.mod_pack.releases) > 0:
            # the releases field is actually a set of the release names
            for release_name in context.mod_pack.releases:
                try:
                    release = context.release_service.get_release(release_name)
                except (OSError, ValueError) as error:
                    logger.warn(f"Skipping unreadable manifest {release_name!r}: {error}")
                    continue

                # discarding all the None releases, as it means the json data couldn't be loaded
                if release is not None and release.visible:
                    releases.append(release)

            # sorting releases by date. Some manifests store last_updated as offset-naive and others as
            # offset-aware; normalize naive timestamps to UTC so they can be compared with each other.
            def _sort_key(release_object: GTNHRelease) -> datetime:
                last_updated = release_object.last_updated
                if last_updated.tzinfo is None:
                    return last_updated.replace(tzinfo=UTC)
                return last_updated

            releases = sorted(releases, key=_sort_key)

        return releases

    async def load_gtnh_version(self, release: GTNHRelease | str) -> GTNHRelease:
        """
        Load in memory a pack release.

        :param release: either a release object or a release name
        :raises ReleaseNotFoundException: if the release name is unknown
        :return: the release object loaded in memory
        """
        release_object: GTNHRelease | None

        if isinstance(release, str):
            context: AppContext = await self.get_context()
            release_object = context.release_service.get_release(release)
        else:
            release_object = release

        if release_object is None:
            raise ReleaseNotFoundException(f"modpack version {release} doesn't exist")

        context = await self.get_context()
        selections, errors = release_object.selections(context.assets)
        if errors:
            raise InvalidReleaseException("\n".join(errors))
        self.github_mods = {mod.name: info for mod, info in selections.values() if mod.is_github() and info.side != Side.NONE}
        self.gtnh_config = release_object.config
        self.external_mods = {mod.name: info for mod, info in selections.values() if not mod.is_github() and info.side != Side.NONE}
        self.version = release_object.version
        self.last_version = release_object.last_version
        self._loaded_release = release_object
        self._assembler_controller = None
        logger.info(f"Loaded pack version {Fore.CYAN}{release_object.version}{Fore.RESET} in memory.")
        return release_object

    async def add_gtnh_version(self, release_name: str, previous_version: str) -> bool:
        """
        Add a new modpack version and load it in memory.

        :param release_name: the name of the release
        :param previous_version: the previous modpack version
        :return: True if the release was added
        """
        context: AppContext = await self.get_context()
        if previous_version == release_name or context.release_service.get_release(previous_version) is None:
            raise ReleaseNotFoundException(f"Previous release {previous_version!r} does not exist or is the release being edited")
        loaded = self._loaded_release if self.version == release_name else None
        release: GTNHRelease = GTNHRelease(
            version=release_name,
            config=self.gtnh_config,
            github_mods={
                mod_name: ModVersionInfo(version=info.version, side=info.side if info.side else context.assets.get_mod(mod_name).side)
                for mod_name, info in self.github_mods.items()
            },
            external_mods={
                mod_name: ModVersionInfo(version=info.version, side=info.side if info.side else context.assets.get_mod(mod_name).side)
                for mod_name, info in self.external_mods.items()
            },
            last_version=previous_version,
            visible=loaded.visible if loaded is not None else True,
        )

        is_release_added = await wait_for_file_io(
            asyncio.to_thread(
                context.release_service.add_release, release, update=loaded is not None, revision=loaded._revision if loaded is not None else None
            )
        )

        if is_release_added:
            await self.load_gtnh_version(release)

        return is_release_added

    async def release_for_deletion(self, release_name: str) -> GTNHRelease:
        if self._loaded_release is not None and self._loaded_release.version == release_name:
            return self._loaded_release
        release = (await self.get_context()).release_service.get_release(release_name)
        if release is None:
            raise ReleaseNotFoundException(f"Release {release_name!r} is no longer available")
        return release

    async def delete_gtnh_version(self, release: GTNHRelease) -> str | None:
        """
        Delete a modpack version, loading the latest remaining release if the deleted one was loaded.

        :param release: the release snapshot confirmed by the operator
        :return: a warning if deletion succeeded but the next release could not be loaded
        """
        context: AppContext = await self.get_context()
        release_name = release.version
        was_loaded = self.version == release_name
        await wait_for_file_io(asyncio.to_thread(context.release_service.delete_release, release_name, revision=release._revision))

        if was_loaded:
            self.github_mods.clear()
            self.external_mods.clear()
            self.gtnh_config = ""
            self.version = ""
            self.last_version = None
            self._loaded_release = None
            self._assembler_controller = None
            releases: list[GTNHRelease] = await self.get_releases()
            if releases:
                try:
                    await self.load_gtnh_version(releases[-1])
                except InvalidReleaseException as error:
                    return f"Deleted {release_name}. No release is active: {error}"
        return None

    async def update_assets(self) -> tuple[list[GTNHModInfo], list[str]]:
        """
        Update all the available assets.

        :return: a tuple consisting of the List of mods needing attention after the update and the list of error
         messages for individual assets that failed to update.
        """
        self.global_reset_callback()
        self.current_task_reset_callback()

        context: AppContext = await self.get_context()
        global_delta_progress: float = 100 / (1 + 1)  # 1 for the syncing of the mods, 1 for update checks
        update_errors = await context.update_orchestrator.update_all(
            progress_callback=self.delta_progress_callback,
            global_progress_callback=lambda msg: self.global_callback(global_delta_progress, msg),
        )

        return [mod for mod in context.assets.mods if mod.needs_attention], [message for _, message in update_errors]

    async def update_rolling_release(self, release_type: DevRelease) -> tuple[list[GTNHModInfo], list[str]]:
        """
        update dev release (experimental/daily)

        :param release_type: "experimental" or "daily"
        :raises ReleaseNotFoundException: if the dev release doesn't exist yet
        :return: a tuple of (mods needing attention after the update, error messages for
            individual assets that failed to update - the rest of the batch still completes)
        """
        self.current_task_reset_callback()
        self.global_reset_callback()

        context: AppContext = await self.get_context()

        # 1 for the data download on github, 1 for the asset updates and 1 for the release update
        global_delta_progress: float = 100 / (1 + 1 + 1)
        _, update_errors = await context.update_service.update_rolling_release(
            release_type,
            update_available=True,
            progress_callback=self.delta_progress_callback,
            reset_progress_callback=self.current_task_reset_callback,
            global_progress_callback=lambda msg: self.global_callback(global_delta_progress, msg),
        )

        return [mod for mod in context.assets.mods if mod.needs_attention], update_errors

    def _current_release(self) -> GTNHRelease:
        return GTNHRelease(
            version=self.version,
            config=self.gtnh_config,
            github_mods=self.github_mods,
            external_mods=self.external_mods,
            last_version=self.last_version,
        ).copy(deep=True)

    async def technic_publication_requirements(self) -> tuple[dict[str, str], dict[str, str]]:
        context = await asyncio.to_thread(AppContext, await self._get_client())
        release = self._current_release()
        release.validate_release(context.assets)
        return TechnicAssembler(context, release).get_publication_requirements()

    async def pre_assembling(self) -> ReleaseAssemblerController:
        """
        Method to downloads the mods before constructing the ReleaseAssembler object.

        :return: the ReleaseAssembler object constructed
        """
        release = self._current_release()
        self.global_reset_callback()
        self.current_task_reset_callback()
        context: AppContext = await self.get_context()
        logger.info(f"version: {self.version}")
        self.global_callback(self.delta_progress, "Downloading assets")
        await context.downloader.download_release(release, download_callback=self.delta_progress_callback)
        self.current_task_reset_callback()

        self._assembler_controller = ReleaseAssemblerController(
            context,
            release,
            task_callback=self.delta_progress_callback,
            global_callback=self.global_callback,
            current_task_reset_callback=self.current_task_reset_callback,
        )
        return self._assembler_controller

    async def generate_changelog(self) -> None:
        """
        Generate the changelog between the loaded release and its previous version.

        :return: None
        """
        if not self.version:
            raise ReleaseNotFoundException("Load a release before generating a changelog.")
        release = self._current_release()
        self.global_reset_callback()
        self.current_task_reset_callback()
        write_release_changelog(await self.get_context(), release)
        self.global_callback(100, f"Generate changelog from {release.last_version} to {release.version}")

    async def assemble_release(self, side: Side, archive_type: Archive) -> None:
        """
        Assemble the archive corresponding to the provided side and archive type.

        :return: None
        """
        self.delta_progress = 50
        release_assembler: ReleaseAssemblerController = await self.pre_assembling()

        self.global_callback(self.delta_progress, f"Assembling {side.value} {archive_type.value} archive")

        assembler_dict: dict[Archive, Callable[[Side, bool], Awaitable[None]]] = {
            Archive.ZIP: release_assembler.assemble_zip,
            Archive.PRISM: release_assembler.assemble_prism,
            Archive.TECHNIC: release_assembler.assemble_technic,
            Archive.MODRINTH: release_assembler.assemble_modrinth,
            Archive.CURSEFORGE: release_assembler.assemble_curse,
            Archive.MOBILE: release_assembler.assemble_mobile,
        }
        await assembler_dict[archive_type](side, True)

    async def _assemble_archives(self, archives: list[tuple[Side, Archive]]) -> None:
        """
        Assemble each of the given (side, archive type) pairs, in the order they are given.

        :param archives: the archives to build
        :return: None
        """
        self.delta_progress = 100 / (len(archives) + 1)  # +1 for the download done by pre_assembling
        release_assembler: ReleaseAssemblerController = await self.pre_assembling()

        release_assembler.delta_progress = self.delta_progress

        assemblers: dict[Archive, Callable[..., Awaitable[None]]] = {
            Archive.ZIP: release_assembler.assemble_zip,
            Archive.PRISM: release_assembler.assemble_prism,
            Archive.TECHNIC: release_assembler.assemble_technic,
            Archive.CURSEFORGE: release_assembler.assemble_curse,
            Archive.MODRINTH: release_assembler.assemble_modrinth,
            Archive.MOBILE: release_assembler.assemble_mobile,
        }

        for side, archive_type in archives:
            if release_assembler.current_task_reset_callback is not None:
                release_assembler.current_task_reset_callback()
            self.global_callback(self.delta_progress, f"Assembling {side.value} {archive_type.value} archive")
            await assemblers[archive_type](side=side, verbose=True)

    async def assemble_all(self) -> None:
        """
        Assemble all the archives for a full update.

        :return: None
        """
        await self._assemble_archives(FULL_RELEASE_ARCHIVES)

    async def assemble_beta(self) -> None:
        """
        Assemble all the archives for a beta/RC update.

        :return: None
        """
        await self._assemble_archives(BETA_RELEASE_ARCHIVES)
