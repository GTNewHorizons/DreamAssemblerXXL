import asyncio
import sys
from collections.abc import Callable
from pathlib import Path
from tkinter import DISABLED, NORMAL, PhotoImage, Tk, Widget
from tkinter.messagebox import askyesno, showerror, showinfo, showwarning
from typing import Any

from async_tkinter_loop import async_mainloop
from ttkthemes import ThemedTk

from daxxl.defs import RELEASE_TECHNIC_DIR, ROOT_DIR, Archive, DevRelease, Position, Side, technic_archive_name
from daxxl.exceptions import InvalidReleaseException, ReleaseNotFoundException, SideAlreadySetException
from daxxl.gtnh_logger import get_logger
from daxxl.gui.exclusion.exclusion_panel import ExclusionPanel, ExclusionPanelCallback
from daxxl.gui.external.external_panel import ExternalPanel, ExternalPanelCallback
from daxxl.gui.github.github_panel import GithubPanel, GithubPanelCallback, GithubPanelData
from daxxl.gui.lib.decorators import with_error_dialog
from daxxl.gui.modpack.modpack_panel import ModpackPanel, ModpackPanelCallback
from daxxl.models.gtnh_release import GTNHRelease
from daxxl.models.mod_info import GTNHModInfo
from daxxl.release_controller import ReleaseController
from daxxl.services.solder import publish_solder
from daxxl.services.solder_config import load_solder_config, solder_build_options

logger = get_logger(__name__)

ICON: Path = Path(__file__).parent.parent.parent.parent / "icon.png"


def can_disable(widget: Widget) -> bool:
    """
    Check if the given widget is matching one of the types that can be disabled.

    :param widget: the given widget
    :return: if yes or no it can be disabled
    """
    widget_list: list[str] = ["CustomButton", "TextWidget", "CustomListbox", "CustomCombobox"]
    for widget_type in widget_list:
        if widget_type.lower() in str(widget):
            if widget_type == "CustomButton":
                if widget["text"] == "Modrinth client archive":  # disabling modrinth archive packaging
                    return False
            return True
    return False


class App:
    """
    Wrapper class to start the GUI.
    """

    def __init__(self, themed: bool = False) -> None:
        self.instance: Window = Window(themed=themed)

    def exec(self) -> None:
        """
        Run the GUI using async-tkinter-loop.
        """
        self.instance.run()


class Window(ThemedTk, Tk):
    """
    Main class for the GUI. Only handles widgets, dialogs and the event loop;
    all the business logic is delegated to the ReleaseController.
    """

    def __init__(self, themed: bool = False) -> None:
        """
        Constructor of the Window class.

        :param themed: for those who preferred themed versions of the widget. Default to false.
        """
        self.themed = themed
        if themed:
            theme = "winnative" if sys.platform == "win32" else "plastik"
            ThemedTk.__init__(self, theme=theme)
        else:
            Tk.__init__(self)
        self.title("DreamAssemblerXXL")
        self.iconphoto(False, PhotoImage(file=ICON))

        self.xpadding: int = 0
        self.ypadding: int = 0
        self.minsize(1000, 600)  # Minimum to even see all the buttons

        self.protocol("WM_DELETE_WINDOW", lambda: asyncio.ensure_future(self.close_app()))

        # frame for the modpack handling
        modpack_panel_callbacks: ModpackPanelCallback = ModpackPanelCallback(
            update_assets=lambda: asyncio.ensure_future(self.update_assets()),
            generate_experimental=lambda: asyncio.ensure_future(self.update_experimental()),
            generate_daily=lambda: asyncio.ensure_future(self.update_daily()),
            client_prism=lambda: asyncio.ensure_future(self.assemble_release(Side.CLIENT, Archive.PRISM)),
            client_prism_j9=lambda: asyncio.ensure_future(self.assemble_release(Side.CLIENT_JAVA9, Archive.PRISM)),
            client_zip=lambda: asyncio.ensure_future(self.assemble_release(Side.CLIENT, Archive.ZIP)),
            server_zip=lambda: asyncio.ensure_future(self.assemble_release(Side.SERVER, Archive.ZIP)),
            server_zip_j9=lambda: asyncio.ensure_future(self.assemble_release(Side.SERVER_JAVA9, Archive.ZIP)),
            client_curse=lambda: asyncio.ensure_future(self.assemble_release(Side.CLIENT_JAVA9, Archive.CURSEFORGE)),
            client_modrinth=lambda: asyncio.ensure_future(self.assemble_release(Side.CLIENT, Archive.MODRINTH)),
            client_mobile=lambda: asyncio.ensure_future(self.assemble_release(Side.CLIENT_JAVA9, Archive.MOBILE)),
            client_technic=lambda: asyncio.ensure_future(self.assemble_release(Side.CLIENT, Archive.TECHNIC)),
            publish_solder=lambda: asyncio.ensure_future(self.publish_solder()),
            update_all=lambda: asyncio.ensure_future(self.assemble_all()),
            update_beta=lambda: asyncio.ensure_future(self.assemble_beta()),
            generate_changelog=lambda: asyncio.ensure_future(self.generate_changelog()),
            load=lambda release_name: asyncio.ensure_future(self.load_gtnh_version(release_name)),
            delete=lambda release_name: asyncio.ensure_future(self.delete_gtnh_version(release_name)),
            add=lambda release_name, previous_version: asyncio.ensure_future(self.add_gtnh_version(release_name, previous_version)),
        )

        self.modpack_list_frame: ModpackPanel = ModpackPanel(self, frame_name="Modpack release actions", callbacks=modpack_panel_callbacks)

        self.progress_callback: Callable[[float, str], None] = self.modpack_list_frame.action_frame.progress_bar_current_task.add_progress
        self.global_callback: Callable[[float, str], None] = self.modpack_list_frame.action_frame.progress_bar_global.add_progress
        self.global_reset_callback: Callable[[], None] = self.modpack_list_frame.action_frame.progress_bar_global.reset
        self.current_task_reset_callback: Callable[[], None] = self.modpack_list_frame.action_frame.progress_bar_current_task.reset

        async def confirm_cache(message: str) -> bool:
            return askyesno("Use verified legacy cache", message, parent=self, default="no")

        self.controller: ReleaseController = ReleaseController(
            progress_callback=self.progress_callback,
            global_callback=self.global_callback,
            global_reset_callback=self.global_reset_callback,
            current_task_reset_callback=self.current_task_reset_callback,
            confirm_legacy_cache=confirm_cache,
        )

        # frame for the github mods
        github_panel_callbacks: GithubPanelCallback = GithubPanelCallback(
            get_context_callback=self.controller.get_context,
            get_github_mods_callback=self.controller.get_github_mods,
            set_mod_version=self.controller.set_github_mod_version,
            set_mod_side=lambda name, side: asyncio.ensure_future(self.set_github_mod_side(name, side)),
            set_mod_side_default=lambda name, side: asyncio.ensure_future(self.set_mod_side_default(name, side)),
            set_modpack_version=self.controller.set_modpack_version,
            update_current_task_progress_bar=self.progress_callback,
            update_global_progress_bar=self.global_callback,
            reset_current_task_progress_bar=self.current_task_reset_callback,
            reset_global_progress_bar=self.global_reset_callback,
            add_mod_in_memory=self.controller.add_github_mod,
            delete_mod_in_memory=self.controller.delete_github_mod,
        )

        self.github_panel: GithubPanel = GithubPanel(self, frame_name="Github mods data", callbacks=github_panel_callbacks)

        # frame for the external mods

        external_panel_callbacks: ExternalPanelCallback = ExternalPanelCallback(
            set_mod_version=self.controller.set_external_mod_version,
            set_mod_side=lambda name, side: asyncio.ensure_future(self.set_external_mod_side(name, side)),
            set_mod_side_default=lambda name, side: asyncio.ensure_future(self.set_mod_side_default(name, side)),
            get_context_callback=self.controller.get_context,
            get_external_mods_callback=self.controller.get_external_mods,
            toggle_freeze=self.trigger_toggle,
            add_mod_in_memory=self.controller.add_external_mod,
            delete_mod_in_memory=self.controller.delete_external_mod,
            refresh_external_modlist=self.refresh_external_mods,
        )

        self.external_mod_frame: ExternalPanel = ExternalPanel(self, frame_name="External mod data", callbacks=external_panel_callbacks, themed=self.themed)

        exclusion_client_callbacks: ExclusionPanelCallback = ExclusionPanelCallback(
            add=lambda exclusion: asyncio.ensure_future(self.add_exclusion(Side.CLIENT, exclusion)),
            delete=lambda exclusion: asyncio.ensure_future(self.delete_exclusion(Side.CLIENT, exclusion)),
        )

        # frame for the client file exclusions
        self.exclusion_frame_client: ExclusionPanel = ExclusionPanel(self, "Client exclusions", callbacks=exclusion_client_callbacks, themed=self.themed)

        exclusion_server_callbacks: ExclusionPanelCallback = ExclusionPanelCallback(
            add=lambda exclusion: asyncio.ensure_future(self.add_exclusion(Side.SERVER, exclusion)),
            delete=lambda exclusion: asyncio.ensure_future(self.delete_exclusion(Side.SERVER, exclusion)),
        )

        # frame for the server side exclusions
        self.exclusion_frame_server: ExclusionPanel = ExclusionPanel(self, "Server exclusions", callbacks=exclusion_server_callbacks, themed=self.themed)

        width: int = self.github_panel.width
        self.external_mod_frame.width = width

        self.toggled: bool = True  # state variable indicating if the widgets are disabled or not

    def trigger_toggle(self) -> None:
        """
        Enable/disable the widgets that can be toggled.

        :return: None
        """
        self.toggled = not self.toggled
        self.toggle(self)

    def toggle(self, widget: Any) -> None:
        """
        Recursion algorithm to toggle the widgets.

        :param widget: the widget to recurse from
        :return: None
        """
        state: str
        if self.toggled:
            state = NORMAL
        else:
            state = DISABLED

        if can_disable(widget):
            widget.configure(state=state)
        else:
            if len(widget.winfo_children()) > 0:
                for child in widget.winfo_children():
                    self.toggle(child)

    @with_error_dialog(title="Solder publication failed", message="Publication stopped. Check the server state before retrying.")
    async def publish_solder(self) -> None:
        settings = load_solder_config()
        if any(not settings[key].strip() for key in ("url", "pack", "token")):
            raise ValueError(f"Fill in url, pack and token in {ROOT_DIR / 'solder.json'}, then click Publish Solder build again.")
        build_options = solder_build_options(settings)
        version = self.controller.version
        if not version:
            raise ValueError("Load a release before publishing to Solder.")
        archive = RELEASE_TECHNIC_DIR / technic_archive_name(version)
        if not archive.is_file():
            raise ValueError(f"Generate the Technic update ZIP first: {archive}")
        self.trigger_toggle()
        self.current_task_reset_callback()
        self.global_reset_callback()
        try:
            desired_versions, jar_hashes = await self.controller.technic_publication_requirements()
            published = await publish_solder(
                archive=archive,
                version=version,
                url=settings["url"],
                pack=settings["pack"],
                token=settings["token"],
                desired_versions=desired_versions,
                jar_hashes=jar_hashes,
                confirm_replace=lambda: askyesno(
                    "Replace Solder build?",
                    f"Solder build {settings['pack']}/{version} already exists. Delete it and publish this build in its place?",
                    default="no",
                ),
                **build_options,
                progress=lambda message: self.progress_callback(0, message),
                task_progress_callback=self.progress_callback,
                global_progress_callback=self.global_callback,
                current_task_reset_callback=self.current_task_reset_callback,
            )
            if published:
                self.global_callback(0, "Solder publication complete")
        finally:
            settings["token"] = ""
            self.trigger_toggle()

    @with_error_dialog(
        title="An error occurred during the generation of the changelog",
        message=lambda self: (
            f"An error occurred during the generation of the changelog from "
            f"{self.controller.last_version} to {self.controller.version}."
            "\nPlease check the logs for more information."
        ),
    )
    async def generate_changelog(self) -> None:
        """
        Callback used to generate the changelog of the loaded release.

        :return: None
        """
        self.trigger_toggle()
        await self.controller.generate_changelog()
        self.trigger_toggle()

    @with_error_dialog(
        title=lambda self, side, archive_type: f"An error occurred during the assembling {side.value} {archive_type.value} archive",
        message=lambda self, side, archive_type: (
            f"An error occurended during the assembling {side.value} {archive_type.value} archive.\nPlease check the logs for more information."
        ),
    )
    async def assemble_release(self, side: Side, archive_type: Archive) -> None:
        """
        Callback used to trigger the assembling of the archive corresponding to the provided side and type.

        :return: None
        """
        self.trigger_toggle()
        await self.controller.assemble_release(side, archive_type)
        self.trigger_toggle()

    @with_error_dialog(
        title="An error occurred during the update of the assembling of the archives",
        message="An error occurred during the update of the assembling of the archives.\nPlease check the logs for more information.",
    )
    async def assemble_all(self) -> None:
        """
        Callback used to assemble all the archives for a full update.

        :return: None
        """
        self.trigger_toggle()
        await self.controller.assemble_all()
        self.trigger_toggle()

    @with_error_dialog(
        title="An error occurred during the update of the assembling of the archives",
        message="An error occurred during the update of the assembling of the archives.\nPlease check the logs for more information.",
    )
    async def assemble_beta(self) -> None:
        """
        Callback used to assemble all the archives for a beta/RC update.

        :return: None
        """
        self.trigger_toggle()
        await self.controller.assemble_beta()
        self.trigger_toggle()

    async def set_github_mod_side(self, mod_name: str, side: Side) -> None:
        """
        Callback used to set the side of a github mod.

        :param mod_name: the mod name
        :param side: side of the pack, None if use default
        :return: None
        """
        try:
            self.controller.set_github_mod_side(mod_name, side, self.github_panel.mod_info_frame.version.get)
        except SideAlreadySetException as e:
            showwarning("Side already set up", str(e))

    async def set_external_mod_side(self, mod_name: str, side: Side) -> None:
        """
        Callback used to set the side of an external mod.

        :param mod_name: the mod name
        :param side: side of the pack
        :return: None
        """
        try:
            self.controller.set_external_mod_side(mod_name, side, self.external_mod_frame.mod_info_frame.version.get)
        except SideAlreadySetException as e:
            showwarning("Side already set up", str(e))

    async def set_mod_side_default(self, mod_name: str, side: Side) -> None:
        """
        Callback used to set the default side of a mod no matter what is its source (github or external).

        :param mod_name: mod name
        :param side: the default side to apply
        :return: None
        """
        if not self.toggled:
            return
        self.trigger_toggle()
        try:
            if not await self.controller.set_mod_side_default(mod_name, side):
                showerror(
                    "Error setting up the side of the mod",
                    f"Error during the process of setting up {mod_name}'s side to {side}. Check the logs for more details",
                )
        except SideAlreadySetException as e:
            showwarning("Side already set up", str(e))
        except (OSError, ValueError) as error:
            showerror("Cannot save default side", str(error))
            context = await self.controller.get_context()
            mod = context.assets.get_mod(mod_name)
            for frame in (self.github_panel.mod_info_frame, self.external_mod_frame.mod_info_frame):
                if frame.current_mod_name == mod_name:
                    frame.side_default.set(mod.side.value)
        finally:
            self.trigger_toggle()

    @with_error_dialog(
        title="An error occurred while adding an exclusion",
        message="An error occurred while saving the exclusion.\nPlease check the logs for more information.",
    )
    async def add_exclusion(self, side: Side, exclusion: str) -> None:
        """
        Callback used to add a file exclusion.

        :param side: Side.CLIENT or Side.SERVER
        :param exclusion: the exclusion string
        :return: None
        """
        added = await self.controller.add_exclusion(side, exclusion)
        if not added:
            showwarning("Exclusion already present", f"'{exclusion}' is already excluded on the {side.value} side.")
        await self._refresh_exclusions(side)

    @with_error_dialog(
        title="An error occurred while removing an exclusion",
        message="An error occurred while saving the exclusion.\nPlease check the logs for more information.",
    )
    async def delete_exclusion(self, side: Side, exclusion: str) -> None:
        """
        Callback used to remove a file exclusion.

        :param side: Side.CLIENT or Side.SERVER
        :param exclusion: the exclusion string
        :return: None
        """
        removed = await self.controller.delete_exclusion(side, exclusion)
        if not removed:
            showwarning("Exclusion not found", f"'{exclusion}' was not in the {side.value} side exclusions.")
        await self._refresh_exclusions(side)

    async def _refresh_exclusions(self, side: Side) -> None:
        """
        Resync an exclusion panel's listbox with the persisted state.

        :param side: Side.CLIENT or Side.SERVER
        :return: None
        """
        panel = self.exclusion_frame_client if side == Side.CLIENT else self.exclusion_frame_server
        panel.populate_data(await self.controller.get_modpack_exclusions(side))

    def _notify_errored_mods(
        self,
        errored_mods: list[GTNHModInfo],
        update_errors: list[str],
        title: str,
        success_message: str,
        warning_intro: str,
    ) -> None:
        """
        Show a warning if there was at least an errored mod or a failed asset update,
        an ok message otherwise.

        :param errored_mods: the mods needing attention (suspiciously outdated tags)
        :param update_errors: error messages for individual assets that failed to update
            (network/API hiccups) - these don't block the rest of the batch, but the user
            should still know some assets may be stale
        :param title: dialogue title
        :param success_message: success message
        :param warning_intro: warning message prefix
        :return: None
        """
        if not errored_mods and not update_errors:
            showinfo(title, success_message)
            return

        sections: list[str] = []
        if update_errors:
            sections.append("The following assets failed to update and may be stale:\n" + "\n".join(update_errors))
        if errored_mods:
            sections.append(
                "\n".join(f"mod {mod.name} has {mod.latest_version} which is older than newest version available on github" for mod in errored_mods)
                + "\nThis means tags had been done wrongly."
            )

        showwarning(title, warning_intro + "\n\n".join(sections))

    @with_error_dialog(
        title="An error occurred during the update of the assets",
        message="An error occurred during the update of the assets.\nPlease check the logs for more information.",
    )
    async def update_assets(self) -> None:
        """
        Callback to update update all the available assets.

        :return: None
        """
        self.trigger_toggle()
        errored_mods, update_errors = await self.controller.update_assets()
        self.trigger_toggle()

        self._notify_errored_mods(
            errored_mods,
            update_errors,
            title="assets update",
            success_message="All the assets have been updated correctly!",
            warning_intro="The assets had been updated BUT:\n",
        )

    async def _update_dev_release(self, release_type: DevRelease) -> None:
        """
        update dev release (experimental/daily).

        :param release_type: DevRelease type
        :return: None
        """
        self.trigger_toggle()
        errored_mods, update_errors = await self.controller.update_rolling_release(release_type)
        self.trigger_toggle()

        self._notify_errored_mods(
            errored_mods,
            update_errors,
            title=f"updated the {release_type.value} release metadata",
            success_message=f"The {release_type.value} release metadata had been updated!",
            warning_intro=f"The {release_type.value} release metadata had been updated BUT:\n",
        )

    @with_error_dialog(
        title="An error occurred during the update of the experimental build",
        message="An error occurred during the update of the experimental build.\nPlease check the logs for more information.",
    )
    async def update_experimental(self) -> None:
        """
        Callback used to generate/update the experimental build.

        :return: None
        """
        await self._update_dev_release(DevRelease.EXPERIMENTAL)

    @with_error_dialog(
        title="An error occurred during the update of the daily build",
        message="An error occurred during the update of the daily build.\nPlease check the logs for more information.",
    )
    async def update_daily(self) -> None:
        """
        Callback used to generate/update the daily build.

        :return: None
        """
        await self._update_dev_release(DevRelease.DAILY)

    async def load_gtnh_version(self, release: GTNHRelease | str, init: bool = False) -> None:
        """
        Callback to load in memory a pack release.

        :param release: either a release object or a release name
        :param init: bool indicating if this is done manually or at init
        :return: None
        """
        try:
            release_object: GTNHRelease = await self.controller.load_gtnh_version(release)
        except ReleaseNotFoundException:
            showerror("incorrect version detected", f"modpack version {release} doesn't exist")
            return
        except (InvalidReleaseException, OSError, ValueError) as error:
            name = release if isinstance(release, str) else release.version
            showerror("Cannot load release", f"{name}: {error}")
            return

        self.github_panel.modpack_version.set(release_object.config)
        self.modpack_list_frame.modpack_list.set_loaded_version(release_object.version)
        if not init:
            showinfo("version loaded successfully!", f"modpack version {release_object.version} loaded successfully!")

    async def add_gtnh_version(self, release_name: str, previous_version: str) -> None:
        """
        Callback to add a new modpack version.

        :param release_name: the name of the release
        :param previous_version: the previous modpack version
        :return: None
        """
        if not self.toggled:
            return
        self.trigger_toggle()
        try:
            saved = await self.controller.add_gtnh_version(release_name, previous_version)
        except (ReleaseNotFoundException, InvalidReleaseException, OSError, ValueError) as error:
            showerror("Cannot save release", str(error))
            return
        finally:
            self.trigger_toggle()
        if saved:
            self.modpack_list_frame.populate_data(await self.controller.get_releases())
            self.modpack_list_frame.modpack_list.set_loaded_version(release_name)
            showinfo("release successfully generated", f"modpack version {release_name} successfully generated!")
        else:
            showerror("Cannot save release", f"Release {release_name!r} already exists. Load it before updating it.")

    async def delete_gtnh_version(self, release_name: str) -> None:
        """
        Callback used to delete a modpack version.

        :param release_name: name of the release
        :return: None
        """
        if not self.toggled:
            return
        try:
            release = await self.controller.release_for_deletion(release_name)
            if not askyesno("Delete release?", f"Delete the selected release {release_name}?", parent=self, default="no"):
                return
            self.trigger_toggle()
            try:
                warning = await self.controller.delete_gtnh_version(release)
            finally:
                self.trigger_toggle()
        except (ReleaseNotFoundException, OSError, ValueError) as error:
            showerror("Cannot delete release", str(error))
            return
        self.modpack_list_frame.populate_data(await self.controller.get_releases())
        self.modpack_list_frame.modpack_list.set_loaded_version(self.controller.version)
        self.github_panel.modpack_version.set(self.controller.gtnh_config)
        if warning:
            showwarning("Release deleted", warning)
        else:
            showinfo("release successfully deleted", f"modpack version {release_name} successfully deleted!")

    def show(self) -> None:
        """
        Method used to display widgets and child widgets, as well as to configure the "responsiveness" of the widgets.

        :return: None
        """
        x: int = 0
        y: int = 0
        rows: int = 2
        columns: int = 5

        for i in range(rows):
            self.rowconfigure(i, weight=1, pad=self.xpadding)

        for i in range(columns):
            self.columnconfigure(i, weight=1, pad=self.ypadding)

        # display child widgets
        self.github_panel.grid(row=x, column=y, rowspan=1, sticky=Position.ALL)
        self.modpack_list_frame.grid(row=x, column=y + 1, columnspan=4, sticky=Position.ALL)
        self.external_mod_frame.grid(row=x + 1, column=y, rowspan=1, sticky=Position.ALL)
        self.exclusion_frame_client.grid(row=x + 1, column=y + 1, columnspan=2, sticky=Position.ALL)
        self.exclusion_frame_server.grid(row=x + 1, column=y + 3, columnspan=2, sticky=Position.ALL)

        # child widget's inner display
        self.github_panel.show()
        self.modpack_list_frame.show()
        self.external_mod_frame.show()
        self.exclusion_frame_client.show()
        self.exclusion_frame_server.show()

    async def load_initial_data(self) -> None:
        """
        Load initial data after the mainloop has started.

        :return: None
        """
        try:
            data_github_mods = GithubPanelData(
                github_mod_list=await self.controller.get_repos(),
                modpack_versions=await self.controller.get_modpack_versions(),
                current_modpack_version=self.controller.gtnh_config,
            )
            external_mods = await self.controller.get_external_modlist()
        except (OSError, ValueError) as error:
            message = str(error)
            if isinstance(error, FileNotFoundError) and (ROOT_DIR / "gtnh-assets.json").is_file() and not (ROOT_DIR / "catalog/format.json").exists():
                message += "\n\nInstall the catalog with: uv run --locked python -m daxxl.cli.catalog migrate"
            showerror("Cannot load catalog", message)
            return
        self.github_panel.populate_data(data_github_mods)
        self.external_mod_frame.populate_data(external_mods)

        releases = await self.controller.get_releases()
        self.modpack_list_frame.populate_data(releases)
        self.exclusion_frame_server.populate_data(await self.controller.get_modpack_exclusions(Side.SERVER))
        self.exclusion_frame_client.populate_data(await self.controller.get_modpack_exclusions(Side.CLIENT))
        if releases:
            await self.load_gtnh_version(releases[-1], init=True)

    def run(self) -> None:
        """
        Start the GUI using async-tkinter-loop.
        """
        self.show()
        self.after(0, lambda: asyncio.ensure_future(self.load_initial_data()))
        async_mainloop(self)

    async def refresh_external_mods(self) -> None:
        """
        Method used to refresh the external modlist.

        :return: None
        """
        self.external_mod_frame.populate_data(await self.controller.get_external_modlist())

    async def close_app(self) -> None:
        """
        Callback used when the app is closed.

        :return: None
        """
        await self.controller.close()
        self.destroy()


if __name__ == "__main__":
    App(themed=False).exec()
