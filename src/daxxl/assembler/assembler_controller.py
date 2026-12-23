from collections.abc import Awaitable, Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from daxxl.app_context import AppContext
from daxxl.assembler.platforms import CurseAssembler, ModrinthAssembler, PrismAssembler, TechnicAssembler, ZipAssembler
from daxxl.assembler.platforms.generic_assembler import GenericAssembler
from daxxl.assembler.platforms.mobile import MobileAssembler
from daxxl.defs import (
    RELEASE_CHANGELOG_DAILY_BUILDS_DIR,
    RELEASE_CHANGELOG_DIR,
    RELEASE_CHANGELOG_EXPERIMENTAL_BUILDS_DIR,
    Archive,
    DevRelease,
    Side,
)
from daxxl.exceptions import ReleaseNotFoundException
from daxxl.gtnh_logger import get_logger
from daxxl.models.gtnh_release import GTNHRelease

log = get_logger(__name__)


class ChangelogPublishError(OSError):
    """The archive was installed, but its standalone changelog was not."""


class ReleaseAssemblerController:
    """
    Main class to assemble a release.
    """

    def __init__(
        self,
        context: AppContext,
        release: GTNHRelease,
        task_callback: Callable[[float, str], None] | None = None,
        global_callback: Callable[[float, str], None] | None = None,
        current_task_reset_callback: Callable[[], None] | None = None,
        *,
        previous_revision: bytes | None = None,
    ) -> None:
        """
        Constructor of the ReleaseAssemblerClass.

        :param context: the AppContext instance
        :param release: the target GTNHRelease
        :param global_progress_callback: the global_progress_callback to use to report progress
        :param current_task_reset_callback: the callback to reset the progress bar for the current task
        """
        self.context: AppContext = context
        self.release: GTNHRelease = release
        release.validate_release(context.assets)
        self.callback: Callable[[float, str], None] | None = global_callback
        self.current_task_reset_callback = current_task_reset_callback

        self.changelog_path, self.changelog_lines, previous = _prepare_release_changelog(context, release, previous_revision)

        self.zip_assembler = ZipAssembler(context, release, task_callback)
        self.prism_assembler = PrismAssembler(context, release, task_callback)
        self.curse_assembler = CurseAssembler(context, release, task_callback)
        self.technic_assembler = TechnicAssembler(context, release, task_callback)
        self.technic_assembler.previous_release = previous
        self.modrinth_assembler = ModrinthAssembler(context, release, task_callback)
        self.mobile_assembler = MobileAssembler(context, release, task_callback)

        # computation of the progress per mod for the progressbar
        self.delta_progress: float = 0.0

    async def assemble(self, side: Side, verbose: bool = False) -> None:
        """
        Method called to assemble the release for all the supported platforms.

        :param side: the target side
        :param verbose: bool flag enabling verbose mod
        :return: None
        """

        if side not in {Side.CLIENT, Side.CLIENT_JAVA9, Side.SERVER, Side.SERVER_JAVA9}:
            raise ValueError(f"Only valid sides are {Side.CLIENT}/{Side.CLIENT_JAVA9} or {Side.SERVER}/{Side.SERVER_JAVA9}, got {side}")

        if self.current_task_reset_callback is not None:
            self.current_task_reset_callback()

        assemblers_client: dict[Archive, Callable[[Side, bool], Awaitable[None]]] = {
            Archive.ZIP: self.assemble_zip,
            Archive.PRISM: self.assemble_prism,
            Archive.TECHNIC: self.assemble_technic,
            Archive.CURSEFORGE: self.assemble_curse,
            Archive.MODRINTH: self.assemble_modrinth,
        }

        assemblers_server: dict[Archive, Callable[[Side, bool], Awaitable[None]]] = {Archive.ZIP: self.assemble_zip}

        assemblers: dict[Archive, Callable[[Side, bool], Awaitable[None]]] = assemblers_client if side.is_client() else assemblers_server

        for platform, assembling in assemblers.items():
            if side.is_java9() and platform == Archive.TECHNIC:
                # Java 9 is currently not supported on Technic
                continue
            if not side.is_java9() and platform == Archive.CURSEFORGE:
                # CurseForge is now exclusively on J9+
                continue

            if self.current_task_reset_callback is not None:
                self.current_task_reset_callback()

            if self.callback:
                self.callback(self.delta_progress, f"Assembling {side} {platform} archive")
            await assembling(side, verbose)

    async def assemble_zip(self, side: Side, verbose: bool = False) -> None:
        """
        Method called to assemble the zip archive.

        :param side: targeted side
        :param verbose: flag to control verbose mode
        :return: None
        """
        await self._assemble_with_changelog(self.zip_assembler, side, verbose)

    async def assemble_prism(self, side: Side, verbose: bool = False) -> None:
        """
        Method called to assemble the zip archive.

        :param side: targeted side
        :param verbose: flag to control verbose mode
        :return: None
        """
        await self._assemble_with_changelog(self.prism_assembler, side, verbose)

    async def assemble_curse(self, side: Side, verbose: bool = False) -> None:
        """
        Method called to assemble the curse archive.

        :param side: targeted side
        :param verbose: flag to control verbose mode
        :return: None
        """
        await self._assemble_with_changelog(self.curse_assembler, side, verbose)

    async def assemble_modrinth(self, side: Side, verbose: bool = False) -> None:
        """
        Method called to assemble the modrinth archive.

        :param side: targeted side
        :param verbose: flag to control verbose mode
        :return: None
        """
        await self.modrinth_assembler.assemble(side, verbose)

    async def assemble_mobile(self, side: Side, verbose: bool = False) -> None:
        """
        Method called to assemble the mobile archive.

        :param side: targeted side
        :param verbose: flag to control verbose mode
        :return: None
        """
        await self._assemble_with_changelog(self.mobile_assembler, side, verbose)

    async def assemble_technic(self, side: Side, verbose: bool = False) -> None:
        """
        Method called to assemble the technic archive.

        :param side: targeted side
        :param verbose: flag to control verbose mode
        :return: None
        """
        await self._assemble_with_changelog(self.technic_assembler, side, verbose)

    async def _assemble_with_changelog(self, assembler: GenericAssembler, side: Side, verbose: bool) -> None:
        with TemporaryDirectory(dir=self.changelog_path.parent) as directory:
            staged = Path(directory) / self.changelog_path.name
            _write_changelog(staged, self.changelog_lines)
            assembler.changelog_path = staged
            try:
                await assembler.assemble(side, verbose)
                try:
                    staged.replace(self.changelog_path)
                except OSError as error:
                    raise ChangelogPublishError(f"Could not replace changelog {self.changelog_path}: {error}") from error
            finally:
                assembler.changelog_path = None


# Changes here may need updates to utils.compress_changelog()
def _prepare_release_changelog(context: AppContext, release: GTNHRelease, previous_revision: bytes | None) -> tuple[Path, list[str], GTNHRelease | None]:
    release.validate_rolling_baseline()
    current_version = release.version
    previous_version = release.last_version
    previous_release = None if previous_version is None else context.release_service.get_release(previous_version)
    if previous_version is not None and previous_release is None:
        raise ReleaseNotFoundException(
            f"Cannot generate changelog: previous release {previous_version!r} could not be loaded. "
            f"Restore releases/manifests/{previous_version}.json and its entry in gtnh-modpack.json, then reopen {current_version!r}."
        )
    if previous_revision is not None and (previous_release._revision if previous_release is not None else b"") != previous_revision:
        raise ValueError(f"Comparison release {previous_version!r} changed on disk. Use Open release to reload it.")
    changelog = context.comparison.generate_changelog(release, previous_release)
    release_type = next((dr for dr in DevRelease if dr.value == current_version), None)
    if release_type is not None:
        changelog_dir = RELEASE_CHANGELOG_EXPERIMENTAL_BUILDS_DIR if release_type is DevRelease.EXPERIMENTAL else RELEASE_CHANGELOG_DAILY_BUILDS_DIR
        changelog_path = (
            changelog_dir / f"changelog from {release_type.value} "
            f"{context.counter.get_last_successful_dev_build_id(release_type)} to "
            f"{context.counter.get_dev_release_count(release_type)}.md"
        )
    else:
        changelog_path = RELEASE_CHANGELOG_DIR / f"changelog from {previous_version} to {current_version}.md"

    return changelog_path, [item for mod_changelog in changelog.values() for item in mod_changelog], previous_release


def _write_changelog(path: Path, lines: list[str]) -> None:
    with path.open("w") as f:
        for item in lines:
            try:
                f.write(item + "\n")
            except UnicodeEncodeError:
                f.write((item + "\n").encode("ascii", "ignore").decode())


def write_release_changelog(context: AppContext, release: GTNHRelease, *, previous_revision: bytes | None = None) -> Path:
    changelog_path, lines, _ = _prepare_release_changelog(context, release, previous_revision)
    _write_changelog(changelog_path, lines)
    return changelog_path
