import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from tkinter import LabelFrame, Toplevel
from tkinter.constants import DISABLED, NORMAL
from tkinter.messagebox import showerror, showinfo, showwarning
from tkinter.ttk import LabelFrame as TtkLabelFrame
from typing import Any

from daxxl.app_context import AppContext
from daxxl.defs import ModSource, Side
from daxxl.gui.lib.button import CustomButton
from daxxl.gui.lib.radio_choice import RadioChoice
from daxxl.gui.lib.text_entry import TextEntry
from daxxl.models import versionable
from daxxl.models.artifact import CurseForgeOrigin, ExternalOrigin
from daxxl.models.gtnh_version import CurseFile, GTNHVersion
from daxxl.models.mod_info import GTNHModInfo


class Sources(int, Enum):
    CURSEFORGE = 1
    OTHERS = 2


@dataclass
class ModAdderCallback:
    get_context_callback: Callable[[], Coroutine[Any, Any, AppContext]]
    add_mod_to_memory: Callable[[str, str], None]
    delete_mod_from_memory: Callable[[str], None]


class ModAdderWindow(LabelFrame, TtkLabelFrame):
    """
    Class handling the widgets for the toplevel window about the mod addition.
    """

    def __init__(
        self,
        master: Toplevel,
        frame_name: str,
        callbacks: ModAdderCallback,
        width: int | None = None,
        mod_name: str | None = None,
        themed: bool = False,
        edit_version_mode: bool = False,
        **kwargs: Any,
    ):
        """
        Constructor of the ModAdderWindow class.

        :param master: the parent widget
        :param frame_name: the name displayed in the framebox
        :param callbacks: a dict of callbacks passed to this instance
        :param width: the width to harmonize widgets in characters
        :param mod_name: optional parameter passed to this class if the mod exists already in DAXXL.
        :param themed: for those who preferred themed versions of the widget. Default to false.
        :param kwargs: params to init the parent class
        """
        self.themed = themed
        self.ypadding: int = 0
        self.xpadding: int = 0

        if themed:
            LabelFrame.__init__(self, master, text=frame_name, **kwargs)
        else:
            TtkLabelFrame.__init__(self, master, text=frame_name, **kwargs)

        self.master: Toplevel = master
        self.get_context_callback: Callable[[], Coroutine[Any, Any, AppContext]] = callbacks.get_context_callback
        self.add_mod_to_memory: Callable[[str, str], None] = callbacks.add_mod_to_memory
        self.delete_mod_from_memory: Callable[[str], None] = callbacks.delete_mod_from_memory

        self._width: int = width or 50

        self.add_mod_version = mod_name is not None
        self.add_mod = mod_name is None

        self.mod_name = mod_name
        self.mod_choice = RadioChoice(
            self,
            label_text="Choose a source type for the mod",
            update_command=self.update_widget,
            choices={"CurseForge": Sources.CURSEFORGE.value, "Other": Sources.OTHERS.value},
            default_value=Sources.CURSEFORGE.value,
            themed=self.themed,
        )

        self.name: TextEntry = TextEntry(self, "Mod name:", themed=self.themed)
        self.version: TextEntry = TextEntry(self, "Mod version:", themed=self.themed)
        self.download_url: TextEntry = TextEntry(self, "Download link (check your download history to get it):", themed=self.themed)
        self.project_id: TextEntry = TextEntry(self, "project ID", themed=self.themed)
        self.browser_url: TextEntry = TextEntry(self, "browser download page url (page where you can download the file):", themed=self.themed)
        self.license: TextEntry = TextEntry(self, "Mod License", themed=self.themed)
        self.project_url: TextEntry = TextEntry(self, "Project url (page explaining the mod)", themed=self.themed)

        self.btn_add: CustomButton = CustomButton(
            self,
            text="Add / Update",
            command=lambda: asyncio.ensure_future(self.add_mod_and_version()),
            themed=self.themed,
        )
        self.edit_version_mode = edit_version_mode
        if self.add_mod_version:
            asyncio.ensure_future(self.set_mod_source())

        self.text_entry_list = [
            self.name,
            self.version,
            self.project_id,
            self.license,
            self.browser_url,
            self.download_url,
            self.project_url,
        ]

    async def set_mod_source(self) -> None:
        """
        method used to set up the intvar corresponding to the source of the mod when it's just a mod version added.

        :return: None
        """
        context: AppContext = await self.get_context_callback()

        # mod exists because the name is from the available mods in the assets.
        mod = context.assets.get_mod(self.mod_name)  # type: ignore
        src = 1 if mod.curseforge_project_id or mod.source == ModSource.curse else 2
        self.mod_choice.set(src)

    def check_inputs(self) -> dict[str, bool]:
        """
        Method used to check the inputs in the gui.

        :return: a dict with the tests as key and the value of the tests as values
        """
        name: str = self.mod_name if self.mod_name is not None else self.name.get()
        version: str = self.version.get()
        download_url: str = self.download_url.get()
        project_id = self.project_id.get()
        browser_url = self.browser_url.get()
        _license = self.license.get()
        project_url = self.project_url.get()

        check_results: dict[str, bool] = {
            "name": False,
            "version": False,
            "download_url": False,
            "project_id": False,
            "browser_url": False,
            "license": False,
            "project_url": False,
        }

        if name != "":
            check_results["name"] = True

        if version != "":
            check_results["version"] = True

        if _license != "":
            check_results["license"] = True

        if download_url.endswith(".jar") and (download_url.startswith("http://") or download_url.startswith("https://")):
            check_results["download_url"] = True

        if project_url.startswith("http://") or project_url.startswith("https://"):
            check_results["project_url"] = True

        if browser_url.startswith("http://") or browser_url.startswith("https://"):
            check_results["browser_url"] = True

        try:
            int(project_id)
            check_results["project_id"] = True
        except ValueError:
            pass

        return check_results

    async def add_mod_and_version(self) -> None:
        """
        Method to add an external mod to DAXXL.

        :return: None
        """
        error_messages = {
            "name": "Mod name is empty",
            "version": "Version is empty",
            "project_id": "The project id contains other characters than numbers",
            "download_url": "The download url isn't a valid http(s) link or isn't ending with '.jar'. Make sure you use the correct download link",
            "browser_url": "The browser download page link isn't a valid http(s) link or doesn't terminate by a number. Make sure you use the correct link.",
            "license": "missing license",
        }

        # todo: prevent the addition of the same version as one already in the database
        validation = self.check_inputs()

        not_curse_src: bool = self.mod_choice.get() != Sources.CURSEFORGE.value
        curse_src: bool = self.mod_choice.get() == Sources.CURSEFORGE.value

        blacklist_external_source: list[str] = ["project_id"]
        blacklist_external_source_new_version: list[str] = ["project_id", "project_url", "license"]
        blacklist_curse_new_version: list[str] = ["project_id", "project_url", "license"]
        blacklist_curse: list[str] = []
        only_mod: bool = self.add_mod_version
        only_mod_external: bool = self.add_mod_version and not_curse_src
        only_mod_curse: bool = self.add_mod_version and curse_src
        external_mod: bool = not self.add_mod_version and not_curse_src
        curse_mod: bool = not self.add_mod_version and curse_src

        blacklist: list[str]

        if only_mod_external:  # new mod version for external source
            blacklist = blacklist_external_source_new_version
        elif only_mod_curse:  # new mod version for curse source
            blacklist = blacklist_curse_new_version
        elif external_mod:  # new mod for external source
            blacklist = blacklist_external_source
        elif curse_mod:
            blacklist = blacklist_curse
        else:
            raise NotImplementedError("something went wrong during the addition of a new curse mod: unsupported mod type.")

        error_list = [error_messages[key] for key, value in validation.items() if not value and key not in blacklist]

        if error_list:
            showerror(
                "Error",
                "There was the following errors while trying to add a new external mod:\n- " + "\n- ".join(error_list),
            )
            return

        context = await self.get_context_callback()

        name: str = self.mod_name if only_mod else self.name.get()  # type: ignore

        if context.assets.has_mod(name) and self.add_mod:
            showwarning("Mod already existing", f"the mod {name} already exists in the database.")
            return

        version: str = self.version.get()
        download_url: str = self.download_url.get()
        browser_url = self.browser_url.get()

        mod_version: GTNHVersion = GTNHVersion(
            version_tag=version,
            changelog="",
            prerelease=False,
            tagged_at=datetime.now(),
            filename=download_url.split("/")[-1],
            download_url=download_url,
            browser_download_url=browser_url,
        )

        if curse_src:
            try:
                file_no = int(browser_url.split("/")[-1])
                mod_version.curse_file = CurseFile(file_no=str(file_no), project_no=self.project_id.get())
            except ValueError:
                showwarning("fileNo error", "Cannot parse fileno from provided URL for curse mod")
                return

        _license: str = self.license.get()
        project_url: str = self.project_url.get()
        project_id: str = self.project_id.get()
        v2 = context.asset_service.store.schema()["schema_version"] == 2
        cf_id = None
        if v2:
            if curse_src:
                try:
                    cf_id = int(project_id)
                    if not mod_version.curse_file:
                        raise ValueError("A file ID is required")
                    mod_version.origin = CurseForgeOrigin(
                        project_id=cf_id,
                        file_id=int(mod_version.curse_file.file_no),
                        download_url=download_url,
                        browser_download_url=browser_url,
                    )
                except ValueError as error:
                    showerror("Invalid CurseForge reference", str(error))
                    return
            else:
                mod_version.origin = ExternalOrigin(download_url=download_url, browser_download_url=browser_url)

        mod: GTNHModInfo = GTNHModInfo(
            latest_version=version,
            name=name,
            license=_license,
            repo_url=None,
            maven=None,
            side=Side.BOTH,
            source=ModSource.curse if curse_src else ModSource.other,
            disabled=False,
            external_url=project_url,
            project_id=project_id if curse_src else None,
            slug=None,
            versions=[mod_version],
        )
        if v2:
            mod.auto_update = None
            mod.curseforge_project_id = cf_id
            mod.legacy_section = "external_mods"
        if self.add_mod:
            try:
                context.asset_service.add_mod(mod)
            except ValueError as error:
                showerror("Error while adding the mod", str(error))
                return
        else:
            mod = context.assets.get_mod(name)
            if v2 and mod.has_version(mod_version.version_tag):
                showerror(
                    "Tag already present",
                    "Every release selecting this tag uses the same JAR. Enter a new tag for a different JAR unless the provider confirms a republication.",
                )
                return

            # if mod has already that version
            if mod.has_version(mod_version.version_tag) and not self.edit_version_mode:
                showerror(
                    "Version already present",
                    f"Mod version {mod_version.version_tag} already exists in {mod}'s version list!",
                )
                return

            mod.add_version(mod_version)

            # updating latest version
            if versionable.version_is_newer(mod_version.version_tag, mod.latest_version):
                mod.latest_version = mod_version.version_tag
            if self.edit_version_mode:
                mod.source = ModSource.curse if curse_src else ModSource.other
                if mod.source == ModSource.curse:
                    mod.project_id = project_id
            context.assets.update_mod(mod)
            context.asset_service.save_assets()

        if self.add_mod_version:
            showinfo(
                "Version added successfully!",
                f"Mod version {mod_version.version_tag} has been successfully added to {mod.name}'s version!",
            )
        else:
            showinfo("Mod added successfully!", f"Mod {mod.name} has been successfully added!")
        self.add_mod_to_memory(mod.name, mod_version.version_tag)
        self.master.destroy()

    def configure_widgets(self) -> None:
        """
        Method to configure the widgets.

        :return: None
        """
        self.mod_choice.configure(width=self._width)
        self.btn_add.configure(width=self._width)

        for widget in self.text_entry_list:
            widget.configure(width=2 * self._width)

    @property
    def width(self) -> int:
        return self._width

    @width.setter
    def width(self, value: int) -> None:
        self._width = value
        self.configure_widgets()

    def update_widget(self) -> None:
        """
        Method to update the widget and update all its childs

        :return: None
        """
        self.hide()
        self.configure_widgets()
        self.show()

    def hide(self) -> None:
        """
        Method to hide the widget and update all its childs
        :return None:
        """
        self.mod_choice.grid_forget()
        self.btn_add.grid_forget()

        for widget in self.text_entry_list:
            widget.grid_forget()

    def show(self) -> None:
        """
        Method used to display widgets and child widgets, as well as to configure the "responsiveness" of the widgets.

        :return: None
        """
        x: int = 0
        y: int = 0
        rows: int = 9
        columns: int = 3

        for i in range(rows + 1):
            self.rowconfigure(i, weight=1, pad=self.xpadding)

        for i in range(columns + 1):
            self.columnconfigure(i, weight=1, pad=self.ypadding)

        self.mod_choice.grid(row=x, column=y, columnspan=2)
        self.name.grid(row=x + 1, column=y, columnspan=2)
        self.version.grid(row=x + 2, column=y, columnspan=2)
        self.download_url.grid(row=x + 3, column=y, columnspan=2)
        self.project_id.grid(row=x + 4, column=y, columnspan=2)
        self.browser_url.grid(row=x + 5, column=y, columnspan=2)
        self.license.grid(row=x + 6, column=y, columnspan=2)
        self.project_url.grid(row=x + 7, column=y, columnspan=2)
        self.btn_add.grid(row=x + 8, column=y)

        if self.add_mod or (not self.add_mod and self.edit_version_mode):
            if self.mod_choice.get() != Sources.CURSEFORGE.value:
                self.project_id.configure(state=DISABLED)
            else:
                self.project_id.configure(state=NORMAL)

        if not self.add_mod:
            self.name.configure(state=DISABLED)
            if not self.edit_version_mode:
                self.project_id.configure(state=DISABLED)
            self.license.configure(state=DISABLED)
            self.project_url.configure(state=DISABLED)
        if not self.add_mod and not self.edit_version_mode:
            self.mod_choice.grid_forget()

    def populate_data(self, mod: GTNHModInfo | None, version: GTNHVersion | None = None) -> None:
        """
        Method called by parent class to populate data in this class.

        :param mod: the mod info to pass to this class
        :param version: the version to pass to this class
        :return: None
        """
        if mod is None:
            return
        self.name.set(mod.name)
        self.license.set(mod.license)  # type: ignore
        source = Sources.CURSEFORGE.value if mod.curseforge_project_id or mod.source == ModSource.curse else Sources.OTHERS.value
        self.mod_choice.set(source)
        self.project_url.set(mod.external_url)  # type: ignore
        self.project_id.set(str(mod.curseforge_project_id or mod.project_id or ""))

        if version is None:
            return

        self.version.set(version.version_tag)
        self.download_url.set(version.jar_url or "")
        self.browser_url.set(version.jar_page or "")
