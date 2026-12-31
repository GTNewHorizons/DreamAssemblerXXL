from collections.abc import Callable
from pathlib import Path
from zipfile import ZipFile

from daxxl.app_context import AppContext
from daxxl.assembler.downloader import get_asset_version_cache_location
from daxxl.assembler.platforms.generic_assembler import GenericAssembler
from daxxl.defs import (
    BLS_THREADED_RENDERING,
    LWJGL3IFY_LINUX_CREATE_DESKTOP_ENTRY,
    LWJGL3IFY_SHARED_CONTEXT_ENTRY,
    MRPACK_METADATA,
    RELEASE_MOBILE_DIR,
    Side,
)
from daxxl.models.gtnh_release import GTNHRelease
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.mod_info import GTNHModInfo


class MobileAssembler(GenericAssembler):
    """
    Mobile assembler class. Allows for the assembling of Mobile archives.
    """

    def __init__(
        self,
        context: AppContext,
        release: GTNHRelease,
        task_progress_callback: Callable[[float, str], None] | None = None,
        global_progress_callback: Callable[[float, str], None] | None = None,
        changelog_path: Path | None = None,
    ):
        """
        Constructor of the MobileAssembler class.

        :param context: the context instance
        :param release: the target release object
        :param task_progress_callback: the callback to report the progress of the task
        :param global_progress_callback: the callback to report the global progress
        """
        GenericAssembler.__init__(
            self,
            context=context,
            release=release,
            task_progress_callback=task_progress_callback,
            global_progress_callback=global_progress_callback,
            changelog_path=changelog_path,
        )
        self.excluded_mod_names: list[str] = ["Craft-Presence"]
        self.mobile_modpack_files: Path = Path("overrides")
        self.mobile_modpack_mods: Path = self.mobile_modpack_files / "mods"

        self.modified_config_files["config/lwjgl3ify.cfg"] = self._modify_lwjgl3ify_config
        self.modified_config_files["config/Betterloadingscreen/betterloadingscreen.cfg"] = self._modify_BLS

    async def add_mods(
        self,
        side: Side,
        mods: list[tuple[GTNHModInfo, GTNHVersion]],
        archive: ZipFile,
        verbose: bool = False,
    ) -> None:
        for mod, version in mods:
            if mod.name in self.excluded_mod_names:
                continue
            source_file: Path = get_asset_version_cache_location(mod, version)
            archive_path: Path = self.mobile_modpack_mods / source_file.name
            archive.write(source_file, arcname=archive_path)

            if self.task_progress_callback is not None:
                self.task_progress_callback(self.delta_progress, f"adding mod {mod.name} : version {version.version_tag} to the archive")
            await self.yield_to_event_loop()

    @property
    def config_root(self) -> Path | None:
        return self.mobile_modpack_files

    def get_archive_path(self, side: Side) -> Path:
        return RELEASE_MOBILE_DIR / f"GT_New_Horizons_{self.release.version}.mrpack"

    async def assemble(self, side: Side, verbose: bool = False) -> None:
        if side is not Side.CLIENT_JAVA9:
            raise ValueError(f"Only valid sides are {Side.CLIENT_JAVA9.value}, got {side.value}")

        # +1 for the metadata file
        self.delta_progress = 100 / (len(self.get_mods(side)) + self.get_amount_of_files_in_config(side) + self.get_amount_of_files_in_locales() + 1)

        async with self.open_archive(side) as archive:
            # Amethyst expects the metadata in the first ZIP entry for fast loading.
            self.add_mobile_meta_data(archive)
            await self.add_pack_contents(side, archive, verbose)
            await self.add_localisation_files(archive, self.mobile_modpack_files.as_posix())

    def add_mobile_meta_data(self, archive: ZipFile) -> None:
        if self.task_progress_callback is not None:
            self.task_progress_callback(self.delta_progress, "adding archive's metadata to the archive")
        version_id = self.release.get_display_version(self.context.counter, with_date=False)
        name = f"GT:NH {version_id}"  # Amethyst doesn't display the version separately.
        archive.writestr("modrinth.index.json", MRPACK_METADATA.format(name, version_id))

    def _modify_lwjgl3ify_config(self, file_entry: str, data: bytes) -> bytes:
        data = self._change_forge_entry_or_raise(data=data, forge_key=LWJGL3IFY_SHARED_CONTEXT_ENTRY, replacement="false", file_entry=file_entry)
        data = self._change_forge_entry_or_raise(data=data, forge_key=LWJGL3IFY_LINUX_CREATE_DESKTOP_ENTRY, replacement="false", file_entry=file_entry)

        return data

    def _modify_BLS(self, file_entry: str, data: bytes) -> bytes:
        data = self._change_forge_entry_or_raise(data=data, forge_key=BLS_THREADED_RENDERING, replacement="false", file_entry=file_entry)

        return data
