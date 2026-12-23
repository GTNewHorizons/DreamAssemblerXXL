from collections.abc import Callable
from tkinter import Canvas, Listbox, StringVar, Text, Widget, ttk
from tkinter.font import nametofont
from urllib.parse import urlsplit
from webbrowser import open_new_tab

from daxxl.models.artifact import CurseForgeFile, CurseForgeOrigin, GitHubOrigin, ModrinthFileReference, ModrinthOrigin, Origin, Platform, URLs
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.mod_info import GTNHModInfo
from daxxl.services.artifact_service import platform_reference

PLATFORMS: dict[Platform, str] = {"curseforge": "CurseForge", "modrinth": "Modrinth"}
PROVIDERS = PLATFORMS | {"github": "GitHub", "external": "External download"}


def protect_closed_selector(selector: ttk.Combobox) -> None:
    def wheel(_):
        return None if selector.instate(["pressed"]) else "break"

    events = ("<MouseWheel>", "<Button-4>", "<Button-5>") if selector.tk.call("tk", "windowingsystem") == "x11" else ("<MouseWheel>",)
    for event in events:
        selector.bind(event, wheel)


def follow_scroll_focus(canvas: Canvas, content: ttk.Frame) -> None:
    wheel_tag = f"Wheel:{canvas}"
    windowing_system = canvas.tk.call("tk", "windowingsystem")
    remainder = 0

    def wheel(event):
        nonlocal remainder
        widget = event.widget
        if isinstance(widget, (ttk.Treeview, Listbox, Text)):
            return None
        if isinstance(widget, ttk.Combobox) and widget.instate(["pressed"]):
            return None
        if event.num in (4, 5):
            units = -1 if event.num == 4 else 1
        elif windowing_system == "win32":
            remainder += event.delta
            units = -int(remainder / 120)
            remainder += units * 120
        else:
            units = -int(event.delta / 120) if abs(event.delta) >= 120 else -event.delta
        canvas.yview_scroll(units, "units")
        return "break"

    def bind_wheel(widget):
        if isinstance(widget, Widget) and (widget in (canvas, content) or str(widget).startswith(f"{content}.")):
            owner = widget
            while owner is not None and not isinstance(owner, Canvas):
                owner = owner.master
            if owner is not canvas:
                return
            tags = widget.bindtags()
            if wheel_tag not in tags:
                widget.bindtags((tags[0], wheel_tag, *tags[1:]))

    events = ("<MouseWheel>", "<Button-4>", "<Button-5>") if windowing_system == "x11" else ("<MouseWheel>",)
    for event in events:
        canvas.bind_class(wheel_tag, event, wheel)
    bind_wheel(canvas)
    bind_wheel(content)
    content.winfo_toplevel().bind("<Map>", lambda event: bind_wheel(event.widget), add=True)

    def reveal(event) -> None:
        widget = event.widget
        if widget != canvas.focus_get() or not str(widget).startswith(f"{content}.") or not widget.winfo_ismapped():
            return
        bounds = canvas.bbox("all")
        if not bounds or bounds[3] <= bounds[1]:
            return
        top = widget.winfo_rooty() - canvas.winfo_rooty()
        height = widget.winfo_height()
        if isinstance(widget, ttk.Treeview) and (row := widget.bbox(widget.focus())):
            top += row[1]
            height = row[3]
        offset = canvas.canvasy(0) - bounds[1]
        if top < 0:
            offset += top
        elif top + height > canvas.winfo_height():
            offset += top + height - canvas.winfo_height()
        else:
            return
        canvas.yview_moveto(offset / (bounds[3] - bounds[1]))

    content.winfo_toplevel().bind("<FocusIn>", reveal, add=True)
    content.winfo_toplevel().bind("<<TreeviewSelect>>", reveal, add=True)


class VersionInspector(ttk.Frame):
    def __init__(self, parent: ttk.Frame, on_change: Callable[[], None]) -> None:
        super().__init__(parent)
        self.on_change = on_change
        self.heading_font = nametofont("TkDefaultFont").copy()
        self.heading_font.configure(size=15, weight="bold")
        self.title = ttk.Label(self, text="Select a mod", font=self.heading_font)
        self.title.pack(anchor="w", fill="x")
        self.summary = ttk.Label(self, text="Choose a catalog row to inspect a version.")
        self.summary.pack(anchor="w", fill="x", pady=(2, 10))
        for label in (self.title, self.summary):
            label.bind("<Configure>", lambda event: event.widget.configure(wraplength=event.width))
        self.mod_actions = ttk.Frame(self)
        self.mod_actions.pack(fill="x")
        self.mod_hint = self.hint(self)
        picker = ttk.Frame(self)
        picker.pack(fill="x", pady=(0, 10))
        ttk.Label(picker, text="Version").pack(side="left", padx=(0, 8))
        self.version_picker = ttk.Combobox(picker, width=12, state="disabled")
        self.version_picker.pack(side="left", fill="x", expand=True)
        self.full_tag = ttk.Label(self)
        self.full_tag.pack(fill="x", pady=(0, 10))
        self.full_tag.bind("<Configure>", lambda event: self.full_tag.configure(wraplength=event.width))

        tabs = ttk.Notebook(self)
        tabs.pack(fill="both", expand=True)
        self.overview, origin, mirrors = (self.add_page(tabs, name) for name in ("Overview", "Origin", "Mirrors"))
        tabs.enable_traversal()
        self.origin = ttk.Frame(origin)
        self.origin.pack(fill="x")
        self.origin_actions = ttk.Frame(origin)
        self.origin_actions.pack(fill="x")
        self.origin_hint = self.hint(origin)

        controls = ttk.Frame(mirrors)
        controls.pack(fill="x", pady=(0, 10))
        self.platform = StringVar(self, "curseforge")
        for i, (key, name) in enumerate((*PLATFORMS.items(), ("external", "External"))):
            ttk.Radiobutton(controls, text=name, value=key, variable=self.platform, command=self.show_mirror).grid(row=i, column=0, sticky="w", padx=(0, 8))
        self.mirror = ttk.Frame(mirrors)
        self.mirror.pack(fill="x")
        self.mirror_actions = ttk.Frame(mirrors)
        self.mirror_actions.pack(fill="x")
        self.native_actions = ttk.Frame(mirrors)
        self.native_actions.pack(fill="x")
        self.mirror_hint = self.hint(mirrors)
        self.selected_mod: GTNHModInfo | None = None
        self.selected_version: GTNHVersion | None = None

    @staticmethod
    def hint(parent: ttk.Frame | ttk.LabelFrame) -> ttk.Label:
        label = ttk.Label(parent)
        label.pack(fill="x", pady=(2, 6))
        label.bind("<Configure>", lambda event: label.configure(wraplength=event.width))
        return label

    @staticmethod
    def add_page(tabs: ttk.Notebook, title: str) -> ttk.Frame:
        page = ttk.Frame(tabs)
        tabs.add(page, text=title)
        background = ttk.Style(page).lookup("TFrame", "background") or page.winfo_toplevel().cget("background")
        canvas = Canvas(page, height=235, width=265, highlightthickness=0, background=background)
        scroll = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        content = ttk.Frame(canvas, padding=10)
        window = canvas.create_window(0, 0, window=content, anchor="nw")
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        content.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox(window)))
        follow_scroll_focus(canvas, content)
        return content

    @staticmethod
    def section(parent: ttk.Frame, title: str, rows: list[tuple[str, str]]) -> ttk.LabelFrame:
        card = ttk.LabelFrame(parent, text=title, padding=(8, 5))
        card.pack(fill="x", pady=(0, 8))
        card.columnconfigure(0, weight=1)
        for row, (name, value) in enumerate(rows):
            ttk.Label(card, text=name).grid(row=2 * row, column=0, sticky="w", pady=(5, 0))
            field = ttk.Entry(card, width=1, exportselection=False)
            field.insert(0, value)
            field.state(["readonly"])
            field.grid(row=2 * row + 1, column=0, sticky="ew", pady=2)
        return card

    @staticmethod
    def clear(parent: ttk.Frame) -> None:
        for child in parent.winfo_children():
            child.destroy()

    @staticmethod
    def reference_fields(reference: URLs) -> list[tuple[str, str]]:
        rows = []
        if isinstance(reference, GitHubOrigin):
            rows += [("Repository", reference.repo), ("Asset ID", str(reference.asset_id or "Not recorded"))]
        elif isinstance(reference, (CurseForgeFile, CurseForgeOrigin)):
            rows += [("Project ID", str(reference.project_id or "Not recorded")), ("File ID", str(reference.file_id or "Not recorded"))]
        elif isinstance(reference, (ModrinthFileReference, ModrinthOrigin)):
            rows += [
                ("Project ID", reference.project_id or "Not recorded"),
                ("Version ID", reference.version_id or "Not recorded"),
                ("Filename", reference.filename or "Not recorded"),
            ]
        return rows

    @staticmethod
    def metadata_problem(reference: URLs | None) -> str:
        if reference is None:
            return "Select a version with a recorded origin."
        if isinstance(reference, GitHubOrigin):
            if reference.asset_id is not None:
                return ""
            try:
                url = urlsplit(reference.download_url or "")
                prefix = f"/{reference.repo}/releases/download/"
                tag, _, filename = url.path[len(prefix) :].rpartition("/")
                if url.scheme == "https" and url.netloc == "github.com" and url.path.casefold().startswith(prefix.casefold()) and tag and filename:
                    return ""
            except ValueError:
                pass
            return "GitHub metadata needs an exact asset ID (asset_id) or release download URL (download_url)."
        if isinstance(reference, (CurseForgeFile, CurseForgeOrigin, ModrinthFileReference, ModrinthOrigin)):
            missing = [f"{name} ({name.lower().replace(' ', '_')})" for name, value in VersionInspector.reference_fields(reference) if value == "Not recorded"]
            if missing:
                return f"Missing explicit {', '.join(missing)} for this file. Correct the reference before reading metadata or approving a difference."
            return ""
        return "Direct URLs have no provider metadata."

    def reference(self, parent: ttk.Frame, title: str, reference: URLs, *, status: str | None = None) -> None:
        fields = self.reference_fields(reference)
        if status:
            fields.insert(0, ("Status", status))
        fields.extend((algo.upper().replace("SHA", "SHA-"), digest) for algo, digest in reference.digests.items())
        if isinstance(reference, (CurseForgeFile, ModrinthFileReference)) and (approval := reference.approved_difference):
            fields.extend((("Approved SHA-256", approval.sha256), ("Reason", approval.reason)))
        page = reference.browser_download_url
        if page:
            fields.append(("File page", page))
        if reference.download_url and reference.download_url != page:
            fields.append(("Download URL", reference.download_url))
        card = self.section(parent, title, fields or [("Details", "No link or digest recorded")])
        if page and page.startswith(("http://", "https://")):
            ttk.Button(card, text="Open file page ↗", command=lambda: open_new_tab(page)).grid(row=2 * len(fields), column=0, sticky="w", pady=(5, 1))

    def show(self, mod_id: str = "", mod: GTNHModInfo | None = None, version: GTNHVersion | None = None) -> None:
        self.selected_mod = mod
        self.selected_version = version
        self.clear(self.overview)
        self.clear(self.origin)
        self.version_picker.configure(state="readonly" if mod and mod.versions else "disabled")
        self.full_tag.configure(text=version.version_tag if version else self.version_picker.get() if mod else "")
        self.title.configure(text=mod.name if mod else "Select a mod")
        if mod is None:
            self.summary.configure(text="Choose a catalog row to inspect a version.")
        else:
            provider = PROVIDERS[version.origin.type] if version and version.origin else "Origin not recorded"
            channel = "Pre-release" if version and version.prerelease else "Release"
            self.summary.configure(text=f"{provider} · {channel}" if version else "No record for this version")
            if version and version.external_mirror and version.external_mirror.url_error:
                self.summary.configure(text=f"{provider} · {channel} · Invalid external mirror URL")
            if version:
                self.section(
                    self.overview,
                    "JAR",
                    [
                        ("Filename", version.filename or "Not recorded"),
                        ("Tagged on", version.tagged_at.date().isoformat() if version.tagged_at else "Not recorded"),
                        ("SHA-256", version.sha256 or "Not verified"),
                    ],
                )
            self.section(
                self.overview,
                "Catalog settings",
                [
                    ("Catalog ID", mod_id),
                    ("Default side", mod.side.value),
                    ("Tracking", mod.auto_update.repo if mod.auto_update else "Not tracked"),
                    ("License", mod.license or "Not recorded"),
                    ("Expected mirrors", ", ".join(PLATFORMS[key] for key in mod.expected_mirror_platforms) or "None"),
                ],
            )
        origin: Origin | None = version.origin if version else None
        if origin:
            self.reference(self.origin, PROVIDERS[origin.type], origin)
        else:
            ttk.Label(self.origin, text="No origin recorded for this version.").pack(anchor="w")
        self.show_mirror()

    def show_mirror(self) -> None:
        self.clear(self.mirror)
        version = self.selected_version
        if version is None:
            ttk.Label(self.mirror, text="No version selected.").pack(anchor="w")
            self.on_change()
            return
        if self.platform.get() == "external":
            self.show_external_mirror(version)
            self.on_change()
            return
        platform: Platform = "modrinth" if self.platform.get() == "modrinth" else "curseforge"
        required = platform in version.required_mirrors
        ttk.Label(self.mirror, text="Required for this version" if required else "Optional for this version").pack(anchor="w", pady=(0, 6))
        reference = platform_reference(version, platform)
        if reference is None:
            ttk.Label(self.mirror, text="Required file missing" if required else "No file configured").pack(anchor="w")
        elif reference is version.origin:
            label = self.hint(self.mirror)
            label.configure(text="This platform hosts the original JAR. See Origin for details.")
        else:
            status = (
                "Approved difference"
                if isinstance(reference, (CurseForgeFile, ModrinthFileReference)) and reference.approved_difference
                else "Reference recorded"
            )
            self.reference(self.mirror, PLATFORMS[platform], reference, status=status)
        self.on_change()

    def show_external_mirror(self, version: GTNHVersion) -> None:
        mirror = version.external_mirror
        if mirror is None:
            ttk.Label(self.mirror, text="No external mirror configured").pack(anchor="w", pady=(0, 8))
        else:
            if error := mirror.url_error:
                status = f"Invalid URL: {error}. Use Set mirror… to correct it or Remove mirror…."
            elif mirror.sha256 is None:
                status = "Not checked"
            elif mirror.sha256 == version.sha256:
                status = "Matched the original at last check"
            else:
                status = "Recorded SHA-256 differs from the original"
            self.section(self.mirror, "External mirror", [("Status", status), ("HTTPS URL", mirror.url), ("Observed SHA-256", mirror.sha256 or "—")])
