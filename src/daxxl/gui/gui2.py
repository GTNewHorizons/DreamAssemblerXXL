import asyncio
import os
import subprocess
import sys
import webbrowser
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from tkinter import BooleanVar, Canvas, Menu, StringVar, Text, Tk, Toplevel, ttk
from tkinter.font import nametofont
from tkinter.messagebox import askyesno, askyesnocancel, showerror
from tkinter.simpledialog import Dialog
from typing import cast

from async_tkinter_loop import async_mainloop
from gidgethub import GitHubException
from httpx import AsyncClient, HTTPError

from daxxl.app_context import AppContext
from daxxl.assembler.assembler_controller import write_release_changelog
from daxxl.assembler.platforms.technic import TechnicAssembler
from daxxl.defs import RELEASE_DIR, RELEASE_TECHNIC_DIR, DevRelease, Side, technic_archive_name
from daxxl.exceptions import InvalidReleaseException, RepoNotFoundException
from daxxl.gui.choice_dialog import search_choice
from daxxl.gui.version_inspector import PLATFORMS, VersionInspector, follow_scroll_focus, protect_closed_selector
from daxxl.gui.widgets import heading_font, set_scrollbar
from daxxl.gui.workspace import PREPARE_CACHE_LABEL, PRESETS, TARGETS, ReleaseDraft, missing_platform_file, run_build, saved_release, target_label
from daxxl.models.artifact import CurseForgeFile, ExternalMirror, GitHubTracking, ModrinthFileReference, Platform
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_modpack import GTNHModpack
from daxxl.models.gtnh_release import GTNHRelease, SelectionRef, load_release
from daxxl.models.mod_info import GTNHModInfo
from daxxl.models.mod_version_info import ModVersionInfo
from daxxl.models.versionable import Versionable
from daxxl.services.artifact_service import add_manual_version, declare_origin, platform_reference, reset_mirror, set_mirror
from daxxl.services.catalog_store import CatalogWriteError, catalog_id
from daxxl.services.solder import publish_solder
from daxxl.services.solder_config import load_solder_config, solder_build_options
from daxxl.services.update_orchestrator import AssetUpdateError, AssetUpdateFailure

SIDES = tuple(side.value for side in Side)
WORKFLOWS = "https://github.com/GTNewHorizons/DreamAssemblerXXL/actions/workflows"
RELEASE_CHANNELS: dict[str, str] = {name: channel.value for channel in DevRelease for name in (channel.value, f"previous_{channel.value}")}


class Form(Dialog):
    def __init__(
        self,
        parent: Tk | Toplevel,
        title: str,
        fields: Mapping[str, str | tuple[str, ...] | bool],
        *,
        validators: Mapping[str, Callable[[str], object]] | None = None,
        validate_values: Callable[[dict[str, str]], dict[str, str] | None] | None = None,
        submit: str = "OK",
        cancel: str = "Cancel",
        message: str = "",
        initial: dict[str, str | bool] | None = None,
        draft_key: str | None = None,
        merge_fields: bool = True,
    ) -> None:
        self.fields = fields
        self.validators = validators or {}
        self.validate_values = validate_values
        self.inputs: dict[str, ttk.Widget] = {}
        self.values: dict[str, StringVar] = {}
        self.checks: dict[str, BooleanVar] = {}
        self.checked: set[str] = set()
        self.result: dict[str, str] | None = None
        self.submit_label, self.cancel_label, self.message = submit, cancel, message
        self.initial_values = initial if initial is not None else {}
        self.merge_fields = merge_fields
        self.defaults = {name: value[0] if isinstance(value, tuple) else value for name, value in fields.items()}
        self.originals = self.defaults.copy()
        self.conflicts: dict[str, str | bool] = {}
        self.form_key = draft_key or title, tuple(fields)
        self.attempt = getattr(parent, "form_attempt", None)
        if self.attempt is not None:
            retained = self.attempt.get(self.form_key, getattr(parent, "form_drafts", {}).get(self.form_key, {}))
            values = {name: value for name, (_, value) in retained.items()}
            self.originals.update({name: original for name, (original, _) in retained.items()})
            if merge_fields:
                self.conflicts = {name: self.defaults[name] for name, (original, value) in retained.items() if self.defaults[name] not in (original, value)}
            elif retained and self.defaults not in (self.originals, values):
                self.conflicts = self.defaults.copy()
            self.initial_values.update(values | self.initial_values)
        self.return_focus = parent.focus_get()
        super().__init__(parent, title)

    def body(self, master):
        inputs = []
        master.columnconfigure(1, weight=1)
        if self.message:
            ttk.Label(master, text=self.message, wraplength=520).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        for i, (name, initial) in enumerate(self.fields.items(), start=int(bool(self.message))):
            if isinstance(initial, bool):
                check = self.checks[name] = BooleanVar(master, cast(bool, self.initial_values.get(name, initial)))
                widget = ttk.Checkbutton(master, text=name, variable=check)
                widget.grid(row=i, column=1, sticky="w", pady=4)
                inputs.append(widget)
                continue
            ttk.Label(master, text=name).grid(row=i, column=0, sticky="w", padx=(4, 12), pady=4)
            var = self.values[name] = StringVar(master, cast(str, self.initial_values.get(name, initial if isinstance(initial, str) else initial[0])))
            widget = (
                ttk.Entry(master, textvariable=var, width=44)
                if isinstance(initial, str)
                else ttk.Combobox(master, textvariable=var, values=initial, state="readonly", width=min(41, max(12, *(len(value) for value in initial))))
            )
            if isinstance(widget, ttk.Combobox):
                protect_closed_selector(widget)
            widget.grid(row=i, column=1, sticky="ew" if isinstance(initial, str) or len(initial) > 20 else "w", pady=4)
            if isinstance(widget, ttk.Combobox) and len(initial) > 20:
                find = ttk.Button(master, text="Find…", command=lambda widget=widget, name=name: search_choice(widget, f"{self.title()} · {name}"))
                find.grid(row=i, column=2, padx=(6, 0))
                find.bind("<Return>", self.invoke_focused_button)
            self.inputs[name] = widget
            inputs.append(widget)
        return inputs[0]

    def validate(self) -> bool:
        self.initial_focus = next(iter(self.inputs.values()), self.initial_focus)
        for name, validate in self.validators.items():
            try:
                validate(self.values[name].get().strip())
            except ValueError as error:
                showerror(f"Invalid {name}", str(error), parent=self)
                self.initial_focus = self.inputs[name]
                return False
        if self.validate_values is not None:
            try:
                normalized = self.validate_values({name: var.get().strip() for name, var in self.values.items()})
            except ValueError as error:
                showerror("Invalid values", str(error), parent=self)
                return False
            for name, value in (normalized or {}).items():
                self.values[name].set(value)
        values = {name: var.get() for name, var in (self.values | self.checks).items()}
        conflicts = [f"{name}: current {current!r} → entered {values[name]!r}" for name, current in self.conflicts.items() if values[name] != current]
        if conflicts and not askyesno(
            "Resolve changed values",
            ("These fields" if self.merge_fields else "This reference")
            + " changed since your previous attempt. Replace the current values with your entries?\n\n"
            + "\n".join(conflicts),
            parent=self,
            default="no",
        ):
            return False
        self.originals = self.defaults.copy()
        return True

    def buttonbox(self) -> None:
        buttons = ttk.Frame(self, padding=6)
        for label, command in ((self.submit_label, self.ok), (self.cancel_label, self.cancel)):
            button = ttk.Button(buttons, text=label, command=command)
            button.pack(side="left", padx=4)
            button.bind("<Return>", self.invoke_focused_button)
        buttons.pack()
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)

    @staticmethod
    def invoke_focused_button(event) -> str:
        event.widget.invoke()
        return "break"

    def apply(self) -> None:
        self.result = {name: var.get() if isinstance(self.fields[name], tuple) else var.get().strip() for name, var in self.values.items()}
        self.checked = {name for name, var in self.checks.items() if var.get()}

    def cancel(self, event=None) -> None:
        self.initial_values.update({name: var.get() for name, var in self.values.items()})
        self.initial_values.update({name: var.get() for name, var in self.checks.items()})
        if self.attempt is not None:
            retained = {name: (self.originals[name], value) for name, value in self.initial_values.items() if value != self.originals[name]}
            if not self.merge_fields and retained:
                retained = {name: (self.originals[name], value) for name, value in self.initial_values.items()}
            self.attempt[self.form_key] = retained
        super().cancel(event)
        if self.return_focus is not None and self.return_focus.winfo_exists():
            self.return_focus.focus_set()


def text_view(parent: ttk.Frame | Toplevel, height: int = 10, width: int = 80) -> Text:
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    text = Text(frame, height=height, width=width, wrap="word", font="TkTextFont", relief="flat", padx=8, pady=8, state="disabled", takefocus=True)
    scroll = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
    text.configure(yscrollcommand=lambda first, last: set_scrollbar(scroll, first, last))
    scroll.grid(row=0, column=1, sticky="ns")
    text.grid(row=0, column=0, sticky="nsew")

    def traverse(event) -> str:
        target = text.tk_focusPrev() if event.state & 1 or event.keysym == "ISO_Left_Tab" else text.tk_focusNext()
        if target is not None:
            target.focus_set()
        return "break"

    for key in ("<Tab>", "<Shift-Tab>", "<ISO_Left_Tab>"):
        text.bind(key, traverse)
    return text


def show_text(widget: Text, value: str) -> None:
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", value)
    widget.mark_set("insert", "1.0")
    widget.see("1.0")
    widget.configure(state="disabled")


def table(parent: ttk.Frame | ttk.LabelFrame, headings: tuple[str, ...], *, height: int = 10, expand: bool = True) -> ttk.Treeview:
    frame = ttk.Frame(parent)
    frame.pack(fill="both" if expand else "x", expand=expand)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    style = ttk.Style(frame)
    tree_style = "Workspace.Treeview"
    font = nametofont("TkDefaultFont", root=parent)
    style.configure(tree_style, rowheight=font.metrics("linespace") + 6)
    tree = ttk.Treeview(frame, columns=headings, show="headings", selectmode="browse", height=height, style=tree_style)

    def navigate(event) -> str | None:
        rows = tree.get_children()
        if not rows or (tree.focus() and tree.selection() and event.keysym not in {"Home", "End"}):
            return None
        item = rows[-1] if event.keysym in {"Up", "End"} else rows[0]
        tree.selection_set(item)
        tree.focus(item)
        tree.see(item)
        return "break"

    for key in ("Up", "Down", "Home", "End", "space"):
        tree.bind(f"<{key}>", navigate)
    for name in headings:
        tree.heading(name, text=name)
        minimum = font.measure(name) + 24
        tree.column(name, width=max(minimum, font.measure("0" * (25 if name == headings[0] else 14))), minwidth=minimum)
    vertical = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
    tree.configure(
        yscrollcommand=lambda first, last: set_scrollbar(vertical, first, last), xscrollcommand=lambda first, last: set_scrollbar(horizontal, first, last)
    )
    tree.grid(row=0, column=0, sticky="nsew")
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal.grid(row=1, column=0, sticky="ew")
    return tree


class FileExclusions(Dialog):
    scopes: dict[str, tuple[Side, str | None]] = {
        f"{side.value.title()} · {label}": (side, java)
        for side in (Side.CLIENT, Side.SERVER)
        for java, label in ((None, "all Java versions"), ("java8", "Java 8 only"), ("java9", "Java 17-26 only"))
    }

    def __init__(self, parent: Tk, pack: GTNHModpack, *, scope: str = "", path: str = "", message: str = "", remove: bool = False) -> None:
        self.mod_pack = pack
        self.initial_scope, self.initial_path, self.message = scope, path, message
        self.initial_remove = remove
        self.result: tuple[Side, str | None, str, bool] | None = None
        super().__init__(parent, "File exclusions")

    def body(self, master):
        ttk.Label(
            master,
            text="Exclusions apply to every release. Add/Remove saves immediately; Close keeps saved exclusions.\n"
            "Common and Java-specific exclusions are combined.",
            wraplength=560,
        ).pack(anchor="w")
        self.scope = ttk.Combobox(master, values=tuple(self.scopes), state="readonly", width=38)
        protect_closed_selector(self.scope)
        self.scope.set(self.initial_scope or next(iter(self.scopes)))
        self.scope.pack(anchor="w", pady=6)
        self.paths = table(master, ("Excluded path",), height=10)
        self.paths.column("Excluded path", width=560)
        self.scope.bind("<<ComboboxSelected>>", lambda _: self.show_paths())
        self.show_paths()
        ttk.Label(master, text="New exclusion path").pack(anchor="w", pady=(8, 0))
        self.path = ttk.Entry(master)
        if not self.initial_remove:
            self.path.insert(0, self.initial_path)
        self.path.pack(fill="x")
        self.path.bind("<Return>", self.add_path)
        ttk.Label(master, text=self.message, wraplength=560).pack(anchor="w", pady=4)
        return self.path if self.message else self.scope

    def add_path(self, _) -> str:
        self.choose(False)
        return "break"

    def show_paths(self) -> None:
        self.paths.delete(*self.paths.get_children())
        side, java = self.scopes[self.scope.get()]
        for path in sorted(getattr(self.mod_pack, self.mod_pack.exclusion_field(side, java))):
            self.paths.insert("", "end", values=(path,))

    def buttonbox(self) -> None:
        buttons = ttk.Frame(self, padding=8)
        buttons.pack(fill="x")
        for label, command in (("Add path", lambda: self.choose(False)), ("Remove selected", lambda: self.choose(True)), ("Close", self.cancel)):
            button = ttk.Button(buttons, text=label, command=command)
            button.pack(side="left", padx=4)
            button.bind("<Return>", Form.invoke_focused_button)
            if label == "Remove selected":
                self.remove_button = button
                button.state(["disabled"])
        self.paths.bind("<<TreeviewSelect>>", lambda _: self.remove_button.state(["!disabled"] if self.paths.selection() else ["disabled"]))
        if self.initial_remove:
            for row in self.paths.get_children():
                if self.paths.set(row, "Excluded path") == self.initial_path:
                    self.paths.selection_set(row)
                    self.paths.focus(row)
                    self.paths.see(row)
                    self.remove_button.state(["!disabled"])
                    self.initial_focus = self.remove_button
                    break
        self.bind("<Escape>", self.cancel)

    def choose(self, remove: bool) -> None:
        selected = self.paths.selection()
        path = self.paths.set(selected[0], "Excluded path") if remove and selected else "" if remove else self.path.get().strip()
        if not path:
            showerror("File exclusions", "Select an exclusion to remove" if remove else "Enter an exclusion path", parent=self)
            return
        side, java = self.scopes[self.scope.get()]
        self.result = side, java, path, remove
        self.cancel()


def wrap_controls(parent: ttk.Frame) -> None:
    controls = [control for control in parent.winfo_children() if isinstance(control, ttk.Widget)]

    def layout(_=None) -> None:
        x = y = height = 0
        for control in controls:
            width = control.winfo_reqwidth()
            if x and x + width > parent.winfo_width():
                x, y, height = 0, y + height, 0
            control.place(x=x, y=y + 3)
            x += width + 5
            height = max(height, control.winfo_reqheight() + 6)
        parent.configure(height=y + height)

    for control in controls:
        control.pack_forget()
        control.bind("<Configure>", layout, add=True)
    parent.bind("<Configure>", layout, add=True)
    layout()


def scrollable_panel(parent: ttk.Frame) -> ttk.Frame:
    parent.columnconfigure(0, weight=1)
    parent.rowconfigure(0, weight=1)
    background = ttk.Style(parent).lookup("TFrame", "background")
    canvas = Canvas(parent, highlightthickness=0, background=background)
    scroll = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=lambda first, last: set_scrollbar(scroll, first, last))
    scroll.grid(row=0, column=1, sticky="ns")
    canvas.grid(row=0, column=0, sticky="nsew")
    content = ttk.Frame(canvas)
    content.columnconfigure(0, weight=1)
    panel = ttk.Frame(content)
    panel.grid(sticky="nsew")
    window = canvas.create_window(0, 0, window=content, anchor="nw")

    def resize(event) -> None:
        canvas.itemconfigure(window, width=event.width)
        content.rowconfigure(0, minsize=event.height)

    canvas.bind("<Configure>", resize)
    content.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox(window)))
    follow_scroll_focus(canvas, panel)
    return panel


class GUI2(Tk):
    def __init__(self, initial: str | None = None) -> None:
        super().__init__()
        self.title("DreamAssemblerXXL · Workspace")
        self.geometry("1200x760")
        self.minsize(860, 600)
        self.http: AsyncClient | None = None
        self.context: AppContext | None = None
        self.catalog_error: str | None = None
        self.draft: ReleaseDraft | None = None
        self.releases: dict[str, GTNHRelease] = {}
        self.unresolved_rows: dict[str, tuple[SelectionRef, ModVersionInfo]] = {}
        self.active_task: asyncio.Task[None] | None = None
        self.closing = False
        self.mutating: list[ttk.Widget] = []
        self.log: list[str] = []
        self.log_window: Toplevel | None = None
        self.log_text: Text | None = None
        self.log_follow = BooleanVar(self, True)
        self.task_state = StringVar(self, "Idle")
        self.task_outcome = "Finished"
        self.form_drafts: dict[tuple[str, tuple[str, ...]], dict[str, tuple[str | bool, str | bool]]] = {}
        self.form_attempt: dict[tuple[str, tuple[str, ...]], dict[str, tuple[str | bool, str | bool]]] | None = None
        self.build_rows: dict[str, Path | tuple[str, str] | str] = {}
        self.build_release: str | None = None
        self.catalog_sort = ("Mod", False)
        self.inspected_mod: str | None = None
        self.requested_version: tuple[str, str] | None = None
        self.banner = StringVar(self, "No release loaded")
        self.status = StringVar(self, "Starting…")
        self.heading_font = heading_font(self)
        banner = ttk.Label(self, textvariable=self.banner, font=self.heading_font, padding=(12, 8))
        banner.pack(fill="x")
        banner.bind("<Configure>", lambda event: banner.configure(wraplength=event.width - 24))
        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=12)
        self.catalog_tab, self.release_tab, self.build_tab = (ttk.Frame(self.tabs, padding=10) for _ in range(3))
        for page, title in zip((self.catalog_tab, self.release_tab, self.build_tab), ("Catalog", "Releases", "Builds")):
            self.tabs.add(page, text=title)
        self.tabs.enable_traversal()
        self.catalog_widgets()
        self.release_widgets()
        self.build_widgets()
        self.tabs.bind("<<NotebookTabChanged>>", lambda _: self.update_actions())
        footer = ttk.Frame(self, padding=12)
        footer.pack(side="bottom", fill="x", before=self.tabs)
        ttk.Button(footer, text="Task log", command=self.show_task_log).pack(side="right")
        status = ttk.Label(footer, textvariable=self.status)
        status.pack(side="left", fill="x", expand=True)
        status.bind("<Configure>", lambda event: status.configure(wraplength=event.width))
        self.bind("<Control-f>", self.search_focus)
        self.bind("<Control-s>", lambda _: self.release_commands["Save"].invoke())
        self.protocol("WM_DELETE_WINDOW", lambda: self.start("Close", self.close))
        self.after(0, lambda: self.start("Load workspace", lambda: self.load(initial)))

    @property
    def data(self) -> AppContext:
        if self.context is None:
            raise ValueError("Catalog not loaded. Install it with: uv run --locked python -m daxxl.cli.catalog migrate")
        return self.context

    def button(self, parent: ttk.Frame | ttk.LabelFrame, text: str, action: Callable[[], Awaitable[str | None]], *, exclusive: bool = True) -> ttk.Button:
        button = ttk.Button(parent, text=text, command=lambda: self.start(str(button.cget("text")), action, exclusive=exclusive))
        button.pack(side="left", padx=(0, 5), pady=3)
        if exclusive:
            self.mutating.append(button)
        return button

    def update_actions(self) -> None:
        for control in self.mutating:
            control.state(["!disabled"] if self.active_task is None else ["disabled"])
        self.catalog_action_state()
        self.release_action_state()
        self.build_action_state()

    def start(self, title: str, action: Callable[[], Awaitable[str | None]], *, exclusive: bool = True) -> None:
        if self.closing:
            return
        if exclusive and self.active_task is not None:
            self.note(f"{title} unavailable while {self.active_task.get_name()} is running. Wait for it to finish.")
            return
        try:
            operation = action()
        except Exception as error:
            message = str(error).strip() or type(error).__name__
            self.note(f"{title} failed: {message}", background=not exclusive)
            self.show_report(f"{title} failed", [(None, message)])
            return
        task = asyncio.create_task(self.perform(title, operation, exclusive=exclusive), name=title)
        if exclusive:
            self.active_task = task
            self.update_actions()

    def note(self, text: str, *, background: bool = False) -> None:
        self.log.append(text)
        if not background or self.active_task is None:
            self.status.set(text.partition("\n")[0][:180])
        if self.log_text is not None and self.log_text.winfo_exists():
            widget = self.log_text
            follow = self.log_follow.get() and widget.yview()[1] >= 0.999
            widget.configure(state="normal")
            widget.insert("end", ("\n" if widget.index("end-1c") != "1.0" else "") + text)
            widget.configure(state="disabled")
            if follow:
                widget.see("end")

    async def perform(self, title: str, operation: Awaitable[str | None], *, exclusive: bool = True) -> None:
        if exclusive:
            self.form_attempt = {}
            self.task_outcome = "Finished"
            self.task_state.set(f"Running · {title}")
        self.note(f"{title}…", background=not exclusive)
        try:
            result = await operation
            if exclusive:
                completed = {key[0] for key in self.form_attempt or {}}
                # Clear skipped steps too when their workflow finishes or is abandoned.
                for key in list(self.form_drafts):
                    if key[0] in completed:
                        self.form_drafts.pop(key)
            if not self.closing:
                if exclusive:
                    self.task_state.set(f"{self.task_outcome if result else 'Cancelled'} · {title}")
                self.note(result or f"{title} cancelled", background=not exclusive)
        except Exception as error:
            message = str(error).strip() or type(error).__name__
            if exclusive:
                self.task_state.set(f"Failed · {title}")
            if exclusive and self.form_attempt:
                self.form_drafts.update(self.form_attempt)
                message += "\nEntered values are kept for this session. Run the same action again to correct them or retry."
            self.note(f"{title} failed: {message}", background=not exclusive)
            self.show_report(f"{title} failed", [(None, message)])
        finally:
            if exclusive:
                self.form_attempt = None
                self.active_task = None
            if exclusive and not self.closing:
                self.update_actions()

    def report_window(self, title: str, *, focus: bool = True) -> tuple[Toplevel, ttk.Frame]:
        previous = self.focus_get()
        window = Toplevel(self)
        window.title(title)
        window.geometry("840x480")
        body = ttk.Frame(window, padding=10)
        body.pack(fill="both", expand=True)

        def close(_=None) -> str:
            focused = window.focus_get()
            return_focus = focused is not None and focused.winfo_toplevel() is window
            window.destroy()
            if return_focus and previous is not None and previous.winfo_exists():
                previous.focus_set()
            return "break"

        window.bind("<Escape>", close)
        window.protocol("WM_DELETE_WINDOW", close)
        if not focus and previous is not None:
            window.after_idle(lambda: previous.focus_set() if previous.winfo_exists() else None)
        return window, body

    def show_task_log(self) -> None:
        if self.log_window is not None and self.log_window.winfo_exists():
            self.log_window.deiconify()
            self.log_window.lift()
            if self.log_text is not None:
                self.log_text.focus_set()
            return
        window, body = self.report_window("Task log")
        self.log_window = window
        state = ttk.Label(body, textvariable=self.task_state)
        state.pack(fill="x", pady=(0, 6))
        state.bind("<Configure>", lambda event: state.configure(wraplength=event.width))
        buttons = ttk.Frame(body, padding=(0, 8))
        buttons.pack(side="bottom", fill="x")
        text = self.log_text = text_view(body)
        show_text(text, "\n".join(self.log))
        ttk.Checkbutton(buttons, text="Follow new messages", variable=self.log_follow, command=lambda: text.see("end") if self.log_follow.get() else None).pack(
            side="left"
        )
        ttk.Button(buttons, text="Copy all", command=lambda: self.copy(text.get("1.0", "end-1c"))).pack(side="left", padx=8)
        ttk.Button(buttons, text="Close", command=lambda: window.event_generate("<Escape>")).pack(side="right")
        text.focus_set()
        if self.log_follow.get():
            window.after_idle(lambda: text.see("end"))

    def show_report(self, title: str, rows: list[tuple[tuple[str, str | None] | None, str]], *, focus: bool = True) -> None:
        window, body = self.report_window(title, focus=focus)
        buttons = ttk.Frame(body, padding=(0, 8))
        buttons.pack(side="bottom", fill="x")
        complete = "\n".join(message for _, message in rows) or "No changes"
        ttk.Button(buttons, text="Copy all", command=lambda: self.copy(complete)).pack(side="left")
        mods = self.data.assets.mods_by_id() if self.context else {}
        if any(ref is not None for ref, _ in rows):
            split = ttk.Panedwindow(body, orient="vertical")
            split.pack(fill="both", expand=True)
            listing, detail = ttk.Frame(split), ttk.Frame(split)
            split.add(listing, weight=1)
            split.add(detail, weight=1)
            messages = table(listing, ("Record / tag", "Diagnostic"), height=5)
            text = text_view(detail, height=6)
            for index, (ref, message) in enumerate(rows):
                name = (mods[ref[0]].name if ref[0] in mods else ref[0]) + (f" · {ref[1]}" if ref[1] else "") if ref else "General"
                messages.insert("", "end", iid=str(index), values=(name, message.partition("\n")[0]))

            def selected_ref():
                return rows[int(messages.selection()[0])][0] if messages.selection() else None

            def open_record() -> None:
                ref = selected_ref()
                if ref is not None and self.context and ref[0] in self.data.assets.mods_by_id():
                    self.open_mod(*ref)
                    window.lower(self)

            open_mod = ttk.Button(buttons, text="Open selected mod", command=open_record)
            open_mod.pack(side="left", padx=8)

            def select(_) -> None:
                if messages.selection():
                    row = messages.selection()[0]
                    ref, message = rows[int(row)]
                    show_text(text, f"{messages.set(row, 'Record / tag')}\n\n{message}" if ref else message)
                ref = selected_ref()
                open_mod.state(["!disabled"] if ref is not None and ref[0] in mods else ["disabled"])

            def activate(event) -> str:
                row = messages.identify_row(event.y)
                if row and messages.identify_region(event.x, event.y) in {"cell", "tree"}:
                    messages.selection_set(row)
                    select(None)
                    open_record()
                return "break"

            messages.bind("<<TreeviewSelect>>", select)
            messages.bind("<Return>", lambda _: open_record())
            messages.bind("<Double-1>", activate)
            messages.selection_set("0")
            messages.focus("0")
            select(None)
            initial_focus = messages
        else:
            text = text_view(body)
            show_text(text, complete)
            initial_focus = text
        ttk.Button(buttons, text="Close", command=lambda: window.event_generate("<Escape>")).pack(side="right")
        if focus:
            initial_focus.focus_set()

    def copy(self, text: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(text)

    async def load(self, initial: str | None) -> str:
        if self.http is None or self.http.is_closed:
            self.http = AsyncClient(http2=True)
        self.context = await asyncio.to_thread(AppContext, self.http)
        self.render_catalog()
        await self.load_releases()
        if initial is not None:
            self.open_release(initial)
        elif self.releases:
            visible = [release for release in self.releases.values() if release.visible]
            stable = [r for r in visible if not r.is_dev_version and not r.version.startswith("previous_")]
            if visible:
                latest = max(stable or visible, key=lambda r: r.last_updated.timestamp())
                self.open_release(latest.version)
        return "Workspace ready"

    async def load_releases(self, *, switching: bool = False) -> None:
        context = self.data
        loop = asyncio.get_running_loop()

        def snapshot():
            with context.asset_service.store._write_lock(), context.persistence.lock():
                assets = context.assets
                if not switching or assets._catalog_revision is None or assets._catalog_revision != context.asset_service.store._revisions():
                    if switching:
                        loop.call_soon_threadsafe(self.note, "Reloading catalog before opening the release…")
                    assets = context.asset_service.load_assets()
                current = context.persistence.load()
                releases = {}
                messages = []
                for name in sorted(current.releases):
                    try:
                        release = load_release(name)
                        if release is not None:
                            releases[name] = release
                        else:
                            messages.append(f"Indexed release {name} has no manifest")
                    except (ValueError, OSError) as error:
                        messages.append(f"Skipped manifest {name}: {error}")
                return assets, current, releases, messages

        assets, current, releases, messages = await asyncio.to_thread(snapshot)
        self.data.mod_pack.releases = current.releases
        self.data.mod_pack.client_exclusions = current.client_exclusions
        self.data.mod_pack.server_exclusions = current.server_exclusions
        self.releases = releases
        if assets is not context.assets or self.catalog_error:
            self.show_catalog(assets)
        elif not switching:
            self.render_draft()
        if not switching:
            self.release_choices()
        for message in messages:
            self.note(message)

    async def reload_releases(self) -> str:
        if self.context is None:
            return await self.load(None)
        await self.load_releases()
        if self.draft is not None:
            draft = self.draft
            name = draft.value.version if draft.saved else draft.baseline.version
            current = self.releases.get(name)
            if current is None or current._revision != draft.revision:
                if draft.dirty:
                    return f"Release {name} changed or was deleted on disk; draft kept. Discard Changes to reload."
                if current is not None:
                    self.open_release(name)
                else:
                    self.draft = None
                    self.select_manifest_row()
                    self.compare_picker.set("")
                    self.render_draft()
                    return f"Release {name} is no longer available"
        return "Release list reloaded"

    def catalog_widgets(self) -> None:
        panel = scrollable_panel(self.catalog_tab)
        toolbar = ttk.Frame(panel)
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text="Find a mod (Ctrl+F)").pack(side="left", padx=(0, 5))
        self.query = StringVar(self)
        self.catalog_search = ttk.Entry(toolbar, textvariable=self.query, width=27)
        self.catalog_search.pack(side="left", padx=(0, 12))
        actions = ttk.Frame(panel)
        actions.pack(fill="x")
        self.catalog_buttons = [self.button(actions, "Add mod", self.add_mod)]
        for scope in ("catalog", "config", "translations"):
            self.catalog_buttons.append(self.button(actions, f"Refresh {scope}", lambda scope=scope: self.refresh(scope)))
        wrap_controls(actions)
        self.needs_review = BooleanVar(self)
        self.missing_file = BooleanVar(self)
        filters = ttk.Frame(panel)
        filters.pack(fill="x", pady=(4, 0))
        for title, value in (("Needs review", self.needs_review), ("Latest tag missing platform file", self.missing_file)):
            ttk.Checkbutton(filters, text=title, variable=value, command=self.render_catalog).pack(side="left", padx=(0, 8))
        ttk.Button(filters, text="Clear filters", command=self.clear_catalog_filters).pack(side="left")
        self.catalog_count = StringVar(self, "Loading catalog…")
        ttk.Label(panel, textvariable=self.catalog_count).pack(anchor="w", pady=(6, 0))
        split = ttk.Panedwindow(panel, orient="horizontal")
        listing, detail = ttk.Frame(split), ttk.Frame(split, padding=(8, 0, 0, 0))
        split.add(listing, weight=3)
        split.add(detail, weight=2)
        self.catalog = table(listing, ("Mod", "Default side", "Latest tag", "Status"))
        sorts = {f"Sort: {key} {'↓' if reverse else '↑'}": (key, reverse) for key in self.catalog["columns"] for reverse in (False, True)}
        self.sort_picker = ttk.Combobox(filters, values=tuple(sorts), state="readonly", width=23)
        self.sort_picker.current(0)
        self.sort_picker.pack(side="left", padx=(8, 0))
        protect_closed_selector(self.sort_picker)
        self.sort_picker.bind("<<ComboboxSelected>>", lambda _: self.sort_catalog(*sorts[self.sort_picker.get()]))
        wrap_controls(filters)
        for name in self.catalog["columns"]:
            self.catalog.heading(name, command=lambda key=name: self.sort_catalog(key))
        self.catalog.bind("<<TreeviewSelect>>", lambda _: self.mod_detail(reset=True))
        self.catalog_search.bind("<Down>", lambda _: self.focus_table(self.catalog))
        self.query.trace_add("write", lambda *_: self.render_catalog())
        self.inspector = VersionInspector(detail, self.catalog_action_state)
        self.inspector.pack(fill="both", expand=True)
        self.catalog_version = self.inspector.version_picker
        self.catalog_version.bind("<<ComboboxSelected>>", lambda _: self.mod_detail())
        self.mod_buttons = {}
        for label, action in (
            ("Settings", lambda: self.mod_settings(self.catalog_mod()[0])),
            ("Add version", lambda: self.add_version(self.catalog_mod()[0])),
            ("Refresh mod", lambda: self.refresh("mod", self.catalog_mod()[0])),
        ):
            self.mod_buttons[label] = self.button(self.inspector.mod_actions, label, action)
        self.origin_metadata = self.button(self.inspector.origin_actions, "Read metadata", lambda: self.verify_file(target=self.catalog_target()))
        self.origin_republication = self.button(self.inspector.origin_actions, "Review republication…", lambda: self.republication(self.catalog_target()))
        self.mirror_buttons = {
            "set": self.button(self.inspector.mirror_actions, "Set mirror…", lambda: self.mirror(self.inspector.platform.get(), target=self.catalog_target())),
            "read": self.button(
                self.inspector.mirror_actions,
                "Read metadata",
                lambda: (
                    self.verify_external_mirror(self.catalog_target())
                    if self.inspector.platform.get() == "external"
                    else self.verify_file(cast(Platform, self.inspector.platform.get()), target=self.catalog_target())
                ),
            ),
            "remove": self.button(
                self.inspector.mirror_actions, "Remove mirror…", lambda: self.remove_mirror(self.inspector.platform.get(), target=self.catalog_target())
            ),
            "approve": self.button(
                self.inspector.native_actions,
                "Approve difference…",
                lambda: self.verify_file(cast(Platform, self.inspector.platform.get()), action="Verify and approve a difference", target=self.catalog_target()),
            ),
            "reset": self.button(
                self.inspector.native_actions,
                "Reset verification…",
                lambda: self.verify_file(cast(Platform, self.inspector.platform.get()), action="Reset mirror verification", target=self.catalog_target()),
            ),
        }
        for row in (self.inspector.mod_actions, self.inspector.origin_actions, self.inspector.mirror_actions, self.inspector.native_actions):
            wrap_controls(row)

        def fit_detail(_=None) -> None:
            controls = (*self.mod_buttons.values(), self.origin_metadata, self.origin_republication, *self.mirror_buttons.values())
            minimum = max(control.winfo_reqwidth() for control in controls) + 60
            if split.winfo_width() > minimum:
                split.sashpos(0, min(split.sashpos(0), split.winfo_width() - minimum))

        split.bind("<Configure>", fit_detail)
        split.bind("<ButtonRelease-1>", fit_detail)
        self.origin_republication.bind("<Configure>", fit_detail, add=True)
        self.inspector.show()
        split.pack(fill="both", expand=True, pady=8)

    def catalog_action_state(self) -> None:
        inspector = self.inspector
        mod, version = inspector.selected_mod, inspector.selected_version
        origin = version.origin if version else None
        idle = self.active_task is None
        for button in self.catalog_buttons:
            button.state(["!disabled"] if idle and self.context is not None else ["disabled"])
        for name, button in self.mod_buttons.items():
            available = mod is not None and (name != "Refresh mod" or mod.auto_update is not None)
            button.state(["!disabled"] if idle and available else ["disabled"])
        busy = f"{self.active_task.get_name()} is running; editing is unavailable." if self.active_task else ""
        inspector.mod_hint.configure(text=busy or ("Set a tracked repository in Settings to refresh this mod." if mod and not mod.auto_update else ""))
        verify_hint = (
            f"Save a release including {mod.name} {version.version_tag}, then use {PREPARE_CACHE_LABEL} to verify this JAR and record its SHA-256."
            if mod and version
            else ""
        )
        origin_problem = inspector.metadata_problem(origin)
        self.origin_metadata.state(["!disabled"] if idle and not origin_problem else ["disabled"])
        can_review = origin is not None and (
            origin.type == "github" or (not origin_problem and version is not None and (version.sha256 or origin.digests.get("sha256")))
        )
        self.origin_republication.state(["!disabled"] if idle and can_review else ["disabled"])
        if origin_problem and origin is not None and origin.type != "external" and mod and version:
            mod_id = mod._catalog_id or catalog_id(mod.name)
            origin_problem += (
                f"\n{mod.name} · tag {version.version_tag!r}: close the GUI and correct origin in catalog/versions/{mod_id}.jsonl "
                f"on the row with version_tag {version.version_tag!r}. Follow usage.md → Repair an incomplete origin, "
                "then reopen this version and use Origin → Read metadata."
            )
        inspector.origin_hint.configure(
            text=busy
            or (f"{origin_problem} {verify_hint}" if origin is not None and origin.type == "external" else origin_problem)
            or (
                "Select a version with a recorded origin."
                if origin is None
                else "Republication review needs a platform origin and its recorded SHA-256."
                if not can_review
                else ""
            )
        )
        external = inspector.platform.get() == "external"
        native_origin = not external and origin is not None and origin.type == inspector.platform.get()
        mirror = (version.external_mirror if external else getattr(version.platform_files, inspector.platform.get())) if version is not None else None
        exists = mirror is not None and not native_origin and (external or origin is not None)
        verified = version is not None and version.sha256 is not None
        valid_url = version is not None and version.external_mirror is not None and not version.external_mirror.url_error
        mirror_problem = inspector.metadata_problem(mirror) if isinstance(mirror, (CurseForgeFile, ModrinthFileReference)) else ""
        available = {
            "set": version is not None and not native_origin,
            "read": exists and not mirror_problem and (not external or (verified and valid_url)),
            "remove": exists,
            "approve": exists and not external and not mirror_problem and verified,
            "reset": exists and not external,
        }
        for name, button in self.mirror_buttons.items():
            button.state(["!disabled"] if idle and available[name] else ["disabled"])
        self.mirror_buttons["read"].configure(text="Verify SHA-256" if external else "Read metadata")
        if external:
            inspector.native_actions.pack_forget()
        else:
            inspector.native_actions.pack(fill="x", before=inspector.mirror_hint)
        reason = (
            "Select a catalog version."
            if version is None
            else "This is the origin; use its Origin panel."
            if native_origin
            else "Set a mirror before checking or removing it."
            if not exists
            else "Correct the invalid URL before verification."
            if external and not valid_url
            else mirror_problem
            if mirror_problem
            else verify_hint
            if not verified
            else ""
        )
        inspector.mirror_hint.configure(
            text=busy or reason or ("Builds still download from the original source." if external else "Metadata does not verify JAR bytes.")
        )

    def focus_table(self, tree: ttk.Treeview) -> str:
        if rows := tree.get_children():
            item = (tree.selection() or rows)[0]
            tree.selection_set(item)
            tree.focus(item)
            tree.see(item)
            tree.focus_set()
        return "break"

    def move_release_focus(self, event) -> str | None:
        tree = self.release_table
        if tree.focus() and tree.selection():
            return None
        if rows := tree.get_children():
            removed = self.removed_release_row
            if removed is None:
                index = len(rows) - 1 if event.keysym == "Up" else 0
            else:
                index = removed - 1 if event.keysym == "Up" else removed
            if not tree.selection():
                tree.selection_set(rows[max(0, min(index, len(rows) - 1))])
            self.removed_release_row = None
        return self.focus_table(tree)

    def search_focus(self, _) -> str:
        box = {str(self.catalog_tab): self.catalog_search, str(self.release_tab): self.release_search}.get(self.tabs.select())
        if box is not None:
            box.focus_set()
            box.selection_range(0, "end")
        return "break"

    def ids_by_name(self) -> dict[str, str]:
        return {mod.name: key for key, mod in self.data.assets.mods_by_id().items()} if self.context else {}

    def clear_catalog_filters(self) -> None:
        self.needs_review.set(False)
        self.missing_file.set(False)
        self.query.set("")

    def open_mod(self, mod_id: str, tag: str | None = None) -> None:
        self.tabs.select(self.catalog_tab)
        self.requested_version = None
        if not self.catalog.exists(mod_id):
            self.clear_catalog_filters()
        if self.catalog.exists(mod_id):
            self.catalog.selection_set(mod_id)
            self.catalog.see(mod_id)
            self.catalog.focus(mod_id)
            self.catalog.focus_set()
            self.mod_detail(reset=True)
            if tag is not None:
                self.requested_version = (mod_id, tag)
                self.catalog_version.set(tag)
                self.mod_detail()

    def sort_catalog(self, key: str, reverse: bool | None = None) -> None:
        self.catalog_sort = (key, self.catalog_sort == (key, False) if reverse is None else reverse)
        self.render_catalog()

    def render_catalog(self) -> None:
        if self.context is None:
            return
        rows = []
        query = self.query.get().strip().casefold()
        mods = self.data.assets.mods_by_id()
        for key, mod in mods.items():
            if (query not in mod.name.casefold() and query not in key) or (self.needs_review.get() and not mod.needs_attention):
                continue
            missing = missing_platform_file(mod.get_version(mod.latest_version))
            if self.missing_file.get() and not missing:
                continue
            flags = ", ".join(text for flag, text in ((mod.needs_attention, "Needs review"), (missing, "Missing file")) if flag)
            rows.append((key, (mod.name, mod.side.value, mod.latest_version or "—", flags or "—")))
        key, reverse = self.catalog_sort
        index = self.catalog["columns"].index(key)
        arrow = "↓" if reverse else "↑"
        self.sort_picker.set(f"Sort: {key} {arrow}")
        for column in self.catalog["columns"]:
            self.catalog.heading(column, text=f"{column} {arrow}" if column == key else column)
        self.replace_rows(self.catalog, sorted(rows, key=lambda row: (row[1][index].casefold(), row[0]), reverse=reverse))
        self.catalog_count.set(f"{len(rows)} of {len(mods)} catalog records" + (" · no records match these filters" if mods and not rows else ""))
        self.mod_detail(reset=True)

    @staticmethod
    def replace_rows(tree: ttk.Treeview, rows) -> None:
        remaining = set(tree.get_children())
        for index, (key, values) in enumerate(rows):
            if key in remaining:
                tree.item(key, values=values)
                tree.move(key, "", index)
                remaining.remove(key)
            else:
                tree.insert("", index, iid=key, values=values)
        if remaining:
            tree.delete(*remaining)
        if not tree.selection() and (items := tree.get_children()):
            tree.selection_set(items[0])
        tree.focus(next(iter(tree.selection()), ""))
        if tree.focus():
            tree.see(tree.focus())

    def catalog_mod(self, key: str | None = None) -> tuple[str, GTNHModInfo]:
        key = key if key is not None else next(iter(self.catalog.selection()), "")
        if not key:
            raise ValueError("Select a mod in the catalog")
        mod = self.data.assets.mods_by_id().get(key)
        if mod is None:
            raise ValueError(f"Catalog mod {key!r} is no longer available")
        return key, mod

    def catalog_target(self) -> tuple[str, str]:
        return self.catalog_mod()[0], self.catalog_version.get()

    def mod_detail(self, reset: bool = False) -> None:
        if not self.catalog.selection() or self.context is None:
            self.inspected_mod = None
            self.catalog_version.configure(values=())
            self.catalog_version.set("")
            self.inspector.show()
            return
        key, mod = self.catalog_mod()
        tags = tuple(version.version_tag for version in reversed(mod.versions))
        self.catalog_version.configure(values=tags)
        tag = self.catalog_version.get()
        if (reset and key != self.inspected_mod) or (tag not in tags and self.requested_version != (key, tag)):
            self.catalog_version.set(mod.latest_version)
        self.inspected_mod = key
        version = mod.get_version(self.catalog_version.get())
        self.inspector.show(key, mod, version)

    async def save_mod(self, candidate: GTNHModInfo, *, original: GTNHModInfo) -> None:
        service = self.data.asset_service
        assets = self.data.assets
        await asyncio.to_thread(service.store.save_mod, candidate, original=original, assets=assets)
        assets.update_mod(candidate)
        self.render_catalog()
        self.render_draft()

    async def mod_settings(self, mod_id: str | None = None) -> str | None:
        _, mod = self.catalog_mod(mod_id)
        mirror_fields = {key: f"Expect a mirror on {label}" for key, label in PLATFORMS.items()}
        fields = {
            "Default side": (mod.side.value, *(side for side in SIDES if side != mod.side.value)),
            "Tracked GitHub owner/repo (optional)": mod.auto_update.repo if mod.auto_update else "",
            **{label: key in mod.expected_mirror_platforms for key, label in mirror_fields.items()},
        }
        form = Form(
            self,
            f"Catalog settings · {mod.name}",
            fields,
            validators={"Tracked GitHub owner/repo (optional)": lambda repo: GitHubTracking(repo=repo) if repo else None},
            submit="Save to catalog",
            message="Saved immediately. Release Save and Discard Changes do not affect catalog settings.",
        )
        if values := form.result:
            candidate = mod.copy(deep=True)
            candidate.side = Side(values["Default side"])
            repo = values["Tracked GitHub owner/repo (optional)"]
            candidate.auto_update = GitHubTracking(repo=repo) if repo else None
            candidate.expected_mirror_platforms = [key for key, label in mirror_fields.items() if label in form.checked]
            await self.save_mod(candidate, original=mod)
            return f"Catalog settings saved for {mod.name}; release was not changed"
        return None

    def manual_version(self, mod: GTNHModInfo, *, cancel: str = "Cancel", draft_key: str | None = None) -> str | None:
        def required(value: str) -> None:
            if not value:
                raise ValueError("Enter a value")

        def tag(value: str) -> None:
            required(value)
            if mod.has_version(value):
                raise ValueError(f"Tag already exists: {value}")

        def filename(value: str) -> None:
            if not value.lower().endswith(".jar") or "/" in value or "\\" in value:
                raise ValueError("Enter a JAR filename, not a path")

        def positive_id(value: str) -> None:
            if int(value) <= 0:
                raise ValueError("Enter a positive integer")

        entered: dict[str, str | bool] = {}
        references: dict[str, dict[str, str | bool]] = {}
        draft_key = draft_key or f"New version · {mod.name}"
        while True:
            values = Form(
                self,
                f"New version · {mod.name}",
                {"Tag": "", "JAR filename": "", "Origin": ("External URL", "GitHub", "CurseForge", "Modrinth")},
                validators={"Tag": tag, "JAR filename": filename},
                submit="Next: origin",
                cancel=cancel,
                message="Declare a catalog JAR. The next step saves its origin; no release selection changes.",
                initial=entered,
                draft_key=draft_key,
            ).result
            if values is None:
                return None
            kind = values["Origin"]
            fields = {
                "External URL": {"Download URL": ""},
                "GitHub": {"Owner/repo": "", "Asset ID": ""},
                "CurseForge": {"Project ID": "", "File ID": ""},
                "Modrinth": {"Project ID": "", "Version ID": ""},
            }[kind]
            validators = {
                "External URL": {"Download URL": lambda value: declare_origin({"type": "external", "download_url": value})},
                "GitHub": {"Owner/repo": lambda value: GitHubTracking(repo=value), "Asset ID": positive_id},
                "CurseForge": {"Project ID": positive_id, "File ID": positive_id},
                "Modrinth": {"Project ID": required, "Version ID": required},
            }[kind]
            reference = Form(
                self,
                f"{kind} origin · {mod.name} {values['Tag']}",
                fields,
                validators=validators,
                submit="Save to catalog",
                cancel="Back",
                message="Saved immediately to the catalog. Back keeps the version and origin inputs.",
                initial=references.setdefault(kind, {}),
                draft_key=draft_key,
            ).result
            if reference is None:
                continue
            match kind:
                case "GitHub":
                    origin = declare_origin({"type": "github", "repo": reference["Owner/repo"], "asset_id": int(reference["Asset ID"])})
                case "CurseForge":
                    origin = declare_origin({"type": "curseforge", "project_id": int(reference["Project ID"]), "file_id": int(reference["File ID"])})
                case "Modrinth":
                    origin = declare_origin(
                        {"type": "modrinth", "project_id": reference["Project ID"], "version_id": reference["Version ID"], "filename": values["JAR filename"]}
                    )
                case _:
                    origin = declare_origin({"type": "external", "download_url": reference["Download URL"]})
            add_manual_version(mod, values["Tag"], values["JAR filename"], origin)
            return values["Tag"]

    async def add_mod(self) -> str | None:
        def validate(values):
            name = values["Name or owner/repo"]
            if not name:
                raise ValueError("Name or owner/repo: enter the mod name or repository")
            if values["Source"] == "GitHub repository":
                try:
                    GitHubTracking(repo=name)
                except ValueError as error:
                    raise ValueError(f"Name or owner/repo: {error}") from error
            else:
                mod_id = catalog_id(name)
                if self.data.assets.has_mod(name) or mod_id in self.data.assets.mods_by_id():
                    raise ValueError(f"Name or owner/repo: {name!r} conflicts with an existing catalog record (ID: {mod_id}). Choose another name.")

        entered: dict[str, str | bool] = {}
        while True:
            values = Form(
                self,
                "Add catalog record",
                {"Source": ("GitHub repository", "Manual"), "Name or owner/repo": ""},
                validate_values=validate,
                submit="Continue",
                message="GitHub imports and saves the mod. Manual asks for a JAR and origin before saving. Release drafts are unchanged.",
                initial=entered,
            ).result
            if values is None:
                return None
            name = values["Name or owner/repo"]
            if not name:
                raise ValueError("Enter the mod name or repository")
            if values["Source"] == "GitHub repository":
                mod = await self.data.asset_service.add_github_mod(GitHubTracking(repo=name).repo)
                if mod is None:
                    raise ValueError("This mod is already in the catalog")
            else:
                mod = GTNHModInfo(name=name, latest_version="", auto_update=None, legacy_section="external_mods")
                if not self.manual_version(mod, cancel="Back", draft_key="Add catalog record"):
                    continue
                await asyncio.to_thread(self.data.asset_service.add_mod, mod)
            break
        self.render_catalog()
        self.open_mod(self.ids_by_name()[mod.name])
        self.render_draft()
        return f"Added {mod.name} to the catalog"

    async def add_version(self, mod_id: str | None = None) -> str | None:
        mod_id, mod = self.catalog_mod(mod_id)
        candidate = mod.copy(deep=True)
        if tag := self.manual_version(candidate):
            await self.save_mod(candidate, original=mod)
            self.open_mod(mod_id, tag)
            return f"Added version to {mod.name}"
        return None

    def edited_version(self, target: tuple[str, str] | None = None):
        mod_id, tag = target if target is not None else self.catalog_target()
        _, mod = self.catalog_mod(mod_id)
        candidate = mod.copy(deep=True)
        version = candidate.get_version(tag)
        if version is None:
            raise ValueError("Select a catalog version")
        return mod, candidate, version

    async def mirror(self, selected: str | None = None, *, target: tuple[str, str] | None = None) -> str | None:
        selected = selected or self.inspector.platform.get()
        if selected == "external":
            return await self.external_mirror(target)
        original, mod, version = self.edited_version(target)
        platform = cast(Platform, selected)
        if version.origin is not None and version.origin.type == platform:
            return f"{PLATFORMS[platform]} hosts the original JAR; see Origin. Select another platform to add a mirror."
        previous = getattr(version.platform_files, platform)
        fields = {
            "Project ID": str(previous.project_id or "") if previous else "",
            "File or version ID": str(previous.file_id or "") if isinstance(previous, CurseForgeFile) else (previous.version_id or "") if previous else "",
        }
        if platform == "modrinth":
            fields["Modrinth filename"] = (previous.filename or "") if isinstance(previous, ModrinthFileReference) else version.filename or ""

        def validate(values):
            set_mirror(version.copy(deep=True), platform, values["Project ID"], values["File or version ID"], values.get("Modrinth filename"))
            return {name: str(int(value)) for name, value in values.items()} if platform == "curseforge" else values

        if values := Form(
            self,
            f"Set {PLATFORMS[platform]} mirror · {mod.name} {version.version_tag}",
            fields,
            validate_values=validate,
            submit="Save to catalog",
            message="Saved immediately. Changing the reference clears its previous approval.",
            merge_fields=False,
        ).result:
            set_mirror(version, platform, values["Project ID"], values["File or version ID"], values.get("Modrinth filename"))
            if mod == original:
                return "Mirror unchanged"
            await self.save_mod(mod, original=original)
            return f"Saved mirror for {mod.name} {version.version_tag}; previous approval cleared"
        return None

    async def remove_mirror(self, selected: str | None = None, *, target: tuple[str, str] | None = None) -> str | None:
        selected = selected or self.inspector.platform.get()
        original, mod, version = self.edited_version(target)
        if selected == "external":
            exists = version.external_mirror is not None
        else:
            exists = (
                selected in PLATFORMS
                and version.origin is not None
                and version.origin.type != selected
                and getattr(version.platform_files, selected) is not None
            )
        if not exists:
            raise ValueError("Select an existing mirror, not the origin")
        label = f"{'External' if selected == 'external' else PLATFORMS[cast(Platform, selected)]} · {mod.name} {version.version_tag}"
        if not askyesno(
            "Remove mirror",
            f"Remove {label}?\nRequired mirror rules stay unchanged; an absent required mirror blocks export.",
            parent=self,
            default="no",
        ):
            return None
        if selected == "external":
            version.external_mirror = None
        else:
            setattr(version.platform_files, selected, None)
        await self.save_mod(mod, original=original)
        return f"Removed mirror: {label}"

    async def verify_file(self, platform: Platform | None = None, *, action: str = "Read metadata", target: tuple[str, str] | None = None) -> str | None:
        original, mod, version = self.edited_version(target)
        label = f"{PLATFORMS[platform] if platform else 'Origin'} · {mod.name} {version.version_tag}"
        if action == "Reset mirror verification":
            if platform is None:
                raise ValueError("Select an existing mirror, not the origin")
            reset_mirror(version, platform)
            if askyesno(
                f"Reset mirror · {label}",
                f"Clear hashes and approval for {label}? Identifiers stay unchanged; the file must be verified again.",
                parent=self,
                default="no",
            ):
                await self.save_mod(mod, original=original)
                return f"Reset verification for {label}"
            return None
        reference = version.origin if platform is None else platform_reference(version, platform)
        if version.origin is None or reference is None:
            raise ValueError("Reference missing or unverified in the catalog")
        approving = action == "Verify and approve a difference"
        reason = None
        if approving:
            if reference is version.origin:
                raise ValueError("Only a distinct platform file can be approved")
            if version.sha256 is None:
                raise ValueError(f"Save a release including {mod.name} {version.version_tag}, then use {PREPARE_CACHE_LABEL} to verify this JAR first.")

            def validate(values):
                if not values["Approval reason"]:
                    raise ValueError("Enter a reason to approve a different file.")

            values = Form(
                self,
                f"Approve difference · {label}",
                {"Approval reason": ""},
                validate_values=validate,
                submit="Verify and review",
                message="Verify the file, then review the difference before approving it in the catalog.",
            ).result
            if values is None:
                return None
            reason = values["Approval reason"]
        confirmed = await self.data.downloader.artifacts.verify_reference(
            version, platform, reason, lambda message: askyesno(f"Approve difference · {label}", message, parent=self, default="no")
        )
        if confirmed:
            if mod != original:
                await self.save_mod(mod, original=original)
                return f"Approved a different file for {label}" if approving else f"Metadata saved for {label}; JAR bytes were not checked"
            return f"No new metadata for {label}; save a release including {mod.name} {version.version_tag}, then use {PREPARE_CACHE_LABEL} to verify this JAR."
        return None

    async def external_mirror(self, target: tuple[str, str] | None = None) -> str | None:
        target = target if target is not None else self.catalog_target()
        original, mod, version = self.edited_version(target)
        previous = version.external_mirror.url if version.external_mirror else ""
        field = "Direct HTTPS URL"
        values = Form(
            self,
            f"External mirror · {mod.name} {version.version_tag}",
            {field: previous},
            validators={field: lambda value: ExternalMirror(url=value)},
            submit="Save to catalog",
            message="Saved immediately to the catalog.",
        ).result
        if values is None:
            return None
        url = values[field]
        if url == previous:
            return "External mirror unchanged"
        version.external_mirror = ExternalMirror(url=url)
        await self.save_mod(mod, original=original)
        return "External mirror saved; not checked"

    async def verify_external_mirror(self, target: tuple[str, str] | None = None) -> str:
        original, mod, version = self.edited_version(target)
        matches = await self.data.downloader.artifacts.verify_external_mirror(version)
        await self.save_mod(mod, original=original)
        return "External mirror matches the original" if matches else "External mirror differs from the original (SHA-256 mismatch)"

    async def republication(self, target: tuple[str, str] | None = None) -> str | None:
        original, mod, version = self.edited_version(target)
        candidate, details = await self.data.downloader.artifacts.republication(mod, version)
        if askyesno(
            f"Confirmed republication · {mod.name} {version.version_tag}",
            f"{details}\n\nReplace the JAR for every release selecting this tag? No manifest will be rewritten.",
            parent=self,
            default="no",
        ):
            version.origin, version.sha256, version.filename = candidate.origin, candidate.sha256, candidate.filename
            await self.save_mod(mod, original=original)
            return f"Accepted republication of {mod.name} {version.version_tag}"
        return None

    def show_catalog(self, fresh: AvailableAssets) -> None:
        self.catalog_error = None
        assets = self.data.assets
        assets.mods[:] = fresh.mods
        assets.config = fresh.config
        assets.translations = fresh.translations
        assets._catalog_revision = fresh._catalog_revision
        assets.refresh_modmap()
        self.render_catalog()
        self.render_draft()

    async def refresh(self, scope: str, mod_id: str | None = None) -> str | None:
        mod = self.catalog_mod(mod_id)[1] if scope == "mod" else None
        label = mod.name if mod else scope
        if not askyesno("Refresh catalog data", f"Refresh {label}? This writes catalog data only.", parent=self):
            return None
        context = await asyncio.to_thread(AppContext, self.data.client)

        def refreshed_entries(assets: AvailableAssets) -> list[Versionable]:
            if mod is not None:
                return [entry for entry in assets.mods if entry.name == mod.name]
            if scope == "catalog":
                return [*assets.mods, assets.config, assets.translations]
            return [assets.config if scope == "config" else assets.translations]

        before = {entry.name: {v.version_tag for v in entry.versions} for entry in refreshed_entries(context.assets)}
        config_references = {version.version_tag: (version.filename, version.download_url) for version in context.assets.config.versions}
        archived_configs = set(context.assets.config.archived_versions)
        revision = context.assets._catalog_revision
        errors: list[AssetUpdateFailure] = []
        blocked = False
        interrupted = False
        write_error: CatalogWriteError | None = None
        reported_assets: AvailableAssets | None = context.assets
        try:
            if mod is not None:
                if not context.assets.has_mod(mod.name):
                    raise ValueError(f"{mod.name} is no longer in the saved catalog.")
                if not await context.asset_service.regen_github_repo_asset(mod.name):
                    raise ValueError(f"{mod.name} has no tracked repository")
            elif scope == "catalog":
                errors = await context.update_orchestrator.update_all(global_progress_callback=self.note)
            else:
                refresh = context.asset_service.regen_config_assets if scope == "config" else context.asset_service.regen_translation_assets
                await refresh()
        except AssetUpdateError as error:
            blocked = True
            reported_assets = None
            errors = error.errors or [(None, str(error))]
            if error.write_error is not None:
                interrupted = True
                write_error = error.write_error if isinstance(error.write_error, CatalogWriteError) else None
        except (ValueError, OSError, HTTPError, GitHubException, RepoNotFoundException) as error:
            blocked = interrupted = True
            write_error = error if isinstance(error, CatalogWriteError) else None
            reported_assets = None
            errors.append((mod.name if mod is not None else None, str(error) or type(error).__name__))
        reload_failed = False
        try:
            fresh = await asyncio.to_thread(context.asset_service.load_assets)
            self.show_catalog(fresh)
            if interrupted:
                reported_assets = fresh
        except (ValueError, OSError) as error:
            self.catalog_error = str(error) or type(error).__name__
            errors.append((None, f"Catalog reload failed: {self.catalog_error}"))
            reload_failed = True
            self.render_draft()
        if interrupted:
            blocked = write_error is None or write_error.changes_saved is not True
        ids = self.ids_by_name()
        displayed = self.data.assets.mods_by_id()
        rows: list[tuple[tuple[str, str | None] | None, str]] = []
        for entry in refreshed_entries(reported_assets) if reported_assets is not None else []:
            tags = [v.version_tag for v in entry.versions if v.version_tag not in before.get(entry.name, set())]
            for tag in tags:
                link = (ids[entry.name], tag) if entry.name in ids and displayed[ids[entry.name]].has_version(tag) else None
                rows.append((link, f"{entry.name}: {tag}"))
        warnings = []
        if reported_assets is not None and scope in {"catalog", "config"}:
            config = reported_assets.config
            for version in config.versions:
                previous = config_references.get(version.version_tag)
                if previous is not None and previous != (version.filename, version.download_url):
                    rows.append(
                        (
                            None,
                            f"Config: {version.version_tag} ZIP reference changed — "
                            f"{previous[1] or '(none)'} → {version.download_url or '(none)'} ({previous[0]} → {version.filename}).",
                        )
                    )
            archived = set(config.archived_versions)
            for tag in sorted(archived - archived_configs):
                rows.append((None, f"Config: {tag} archived — no downloadable ZIP in fetched releases."))
            for tag in sorted(archived_configs - archived):
                rows.append((None, f"Config: {tag} available again."))
            if config.get_latest_version() is None:
                warnings.append("No eligible configuration for daily or experimental: no downloadable ZIP.")
            elif config.get_latest_version(exclude_pre=True) is None:
                warnings.append("No eligible configuration for daily: only prerelease ZIPs available.")
            rows.extend((None, warning) for warning in warnings)
        if interrupted and rows:
            rows.insert(0, (None, "Changes observed on disk after the failed refresh:"))
        if write_error is not None:
            saved = "were saved" if write_error.changes_saved is True else "may have been saved"
            rows.append((None, f"Earlier catalog records {saved} before the failure."))
            if reload_failed:
                for path in write_error.changed_paths:
                    record = Path(path)
                    link = (record.stem, None) if record.parent.name in {"mods", "versions", "state"} and record.stem in displayed else None
                    rows.append((link, f"Catalog file changed before failure: catalog/{path}"))
        if reload_failed:
            rows.append((None, "Displayed catalog values may be outdated."))
        for _, message in rows:
            self.note(message)
        for name, error in errors:
            rows.append(((ids[name], None) if name in ids else None, error))
            self.note(error)
        status = "failed" if blocked else "complete"
        outcome = "Failed" if blocked else "Finished"
        if errors and not blocked:
            changed = (write_error is not None and write_error.changes_saved is True) or (
                reported_assets is not None and revision != reported_assets._catalog_revision
            )
            status = "partially completed" if changed else "failed"
            outcome = "Partially completed" if changed else "Failed"
        if reload_failed and not blocked:
            if len(errors) == 1 and reported_assets is not None:
                status = "saved" if revision != reported_assets._catalog_revision else "checked"
                outcome = "Partially completed"
            status += " · display update failed"
        result = f"Refresh {status} · {len(errors)} failure(s)"
        if warnings:
            result += f" · {len(warnings)} warning(s)"
        self.task_outcome = "Finished with warnings" if warnings and outcome == "Finished" else outcome
        self.show_report(result, rows or [(None, "No new versions")], focus=False)
        return result

    def release_widgets(self) -> None:
        split = ttk.Panedwindow(scrollable_panel(self.release_tab), orient="horizontal")
        split.pack(fill="both", expand=True)
        browser = ttk.Frame(split, width=270)
        editor = ttk.Frame(split, padding=(10, 0, 0, 0))
        split.add(browser, weight=1)
        split.add(editor, weight=4)
        panel = browser
        self.release_scope = ""
        self.manual_release = ""
        scopes = ttk.Frame(panel)
        scopes.pack(fill="x")
        self.release_scope_choice = StringVar(self, "")
        self.release_scope_buttons = {}
        for channel in ("", *(channel.value for channel in DevRelease)):
            button = ttk.Radiobutton(
                scopes,
                text=channel.capitalize() if channel else "Manual releases",
                value=channel,
                variable=self.release_scope_choice,
                command=self.release_scope_changed,
                style="Toolbutton",
            )
            button.pack(side="left")
            self.release_scope_buttons[channel] = button
            self.mutating.append(button)
        wrap_controls(scopes)
        toolbar = ttk.Frame(panel)
        toolbar.pack(fill="x")
        self.release_pages = {}
        self.release_commands = {}
        self.channel_links = {}
        for label, action in (
            ("Open release", lambda: self.switch_release(next(iter(self.manifest_list.selection()), ""))),
            ("Reload releases", self.reload_releases),
            ("File exclusions", self.file_exclusions),
        ):
            self.release_commands[label] = self.button(toolbar, label, action)
        wrap_controls(toolbar)
        self.release_scope_actions = ttk.Frame(panel)
        self.release_scope_actions.pack(fill="x")
        self.show_hidden = BooleanVar(self)
        for channel in ("", *(channel.value for channel in DevRelease)):
            page = ttk.Frame(self.release_scope_actions)
            self.release_pages[channel] = page
            if channel:
                label = f"Trial {channel}"
                self.release_commands[label] = self.button(page, f"Local trial {channel}", lambda channel=channel: self.trial(DevRelease(channel)))
                link = ttk.Button(
                    page, text=f"{channel.capitalize()} CI runs ↗", command=lambda channel=channel: webbrowser.open(f"{WORKFLOWS}/{channel}-modpack-build.yml")
                )
                link.pack(side="left", padx=5)
                self.channel_links[channel] = link
            else:
                self.release_commands["New from…"] = self.button(page, "New from…", self.new_release)
                ttk.Checkbutton(page, text="Show hidden releases", variable=self.show_hidden, command=self.release_choices).pack(side="left")
            wrap_controls(page)
        self.release_pages[""].pack(fill="x")
        self.release_hint = VersionInspector.hint(panel)
        self.manifest_list = table(panel, ("Manifest",))
        self.manifest_list.column("Manifest", width=250)
        self.manifest_list.bind("<<TreeviewSelect>>", lambda _: self.release_action_state())
        self.manifest_list.bind("<Return>", lambda _: self.release_commands["Open release"].invoke())
        self.manifest_list.bind("<Double-1>", lambda event: self.invoke_row(self.manifest_list, event, self.release_commands["Open release"]))

        self.draft_panel = ttk.LabelFrame(editor, text="Release draft", padding=8)
        self.draft_panel.pack(fill="both", expand=True)
        panel = self.draft_panel
        header = ttk.Frame(panel)
        header.pack(fill="x")
        for label, action in (("View Changes", self.preview_changes), ("Save", self.save_draft), ("Discard Changes", self.discard_draft)):
            self.release_commands[label] = self.button(header, label, action)
        self.release_commands["Save"].configure(text="Save (Ctrl+S)")
        self.release_menu = ttk.Menubutton(header, text="Release actions")
        self.release_actions = Menu(self.release_menu, tearoff=False)
        for index, (label, action) in enumerate((("Hide", self.toggle_visibility), ("Delete…", self.delete_release), ("Changelog", self.changelog))):
            self.release_actions.add_command(
                label=label, command=lambda index=index, action=action: self.start(self.release_actions.entrycget(index, "label"), action)
            )
        self.release_actions.add_command(label="Release status…", command=lambda: self.show_report("Release status", [(None, self.draft_details)]))
        self.release_menu.configure(menu=self.release_actions)
        self.release_menu.pack(side="left")
        self.mutating.append(self.release_menu)
        wrap_controls(header)
        self.draft_hint = VersionInspector.hint(panel)
        self.draft_details = ""
        self.settings_summary = VersionInspector.hint(panel)
        self.release_settings_open = BooleanVar(self)
        self.release_settings_toggle = ttk.Checkbutton(
            panel, text="Show release settings and comparison", variable=self.release_settings_open, command=self.toggle_release_settings
        )
        self.release_settings_toggle.pack(anchor="w", pady=(0, 6))
        self.release_settings = ttk.Frame(panel)
        metadata = ttk.Frame(self.release_settings)
        metadata.pack(anchor="w", pady=(2, 6))
        metadata.columnconfigure(1, weight=1)
        ttk.Label(metadata, text="Config").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=3)
        self.config_picker = ttk.Combobox(metadata, state="readonly", width=28)
        self.config_picker.grid(row=0, column=1, sticky="ew", pady=3)
        self.config_find = ttk.Button(metadata, text="Find…", command=lambda: search_choice(self.config_picker, "Choose release configuration"))
        self.config_find.grid(row=0, column=2, padx=6)
        self.mutating.append(self.config_picker)
        self.config_picker.bind("<<ComboboxSelected>>", self.set_config)
        ttk.Label(metadata, text="Previous release").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)
        baseline = ttk.Frame(metadata)
        baseline.grid(row=1, column=1, columnspan=2, sticky="ew")
        self.previous_picker = ttk.Combobox(baseline, state="readonly", width=28)
        self.previous_picker.pack(side="left", fill="x", expand=True)
        self.previous_picker.bind("<<ComboboxSelected>>", self.set_previous_release)
        self.mutating.append(self.previous_picker)
        self.fixed_previous = ttk.Label(baseline)
        self.config_status = StringVar(self)
        config_status = ttk.Label(panel, textvariable=self.config_status)
        config_status.pack(fill="x")
        config_status.bind("<Configure>", lambda event: config_status.configure(wraplength=event.width))
        toolbar = ttk.Frame(self.release_settings)
        toolbar.pack(fill="x", pady=(0, 6))
        ttk.Label(toolbar, text="Compare with").pack(side="left", padx=(0, 8))
        self.compare_picker = ttk.Combobox(toolbar, state="readonly", width=22)
        self.compare_picker.pack(side="left", padx=(0, 6))
        self.compare_button = ttk.Button(
            toolbar, text="Compare", command=lambda: self.start("Compare releases", lambda: self.compare(self.compare_picker.get()), exclusive=False)
        )
        self.compare_button.pack(side="left")
        wrap_controls(toolbar)
        self.compare_picker.bind("<<ComboboxSelected>>", lambda _: self.release_action_state())

        editor = ttk.Frame(panel)
        editor.pack(fill="x", pady=(0, 6))
        ttk.Label(editor, text="Find mod (Ctrl+F)").pack(side="left", padx=(0, 5))
        self.release_query = StringVar(self)
        self.release_search = ttk.Entry(editor, textvariable=self.release_query, width=22)
        self.release_search.pack(side="left", padx=(0, 8))
        self.release_commands["Add mod"] = self.button(editor, "Add mod", self.add_to_release)
        wrap_controls(editor)
        self.selection_heading = StringVar(self, "No release open")
        ttk.Label(panel, textvariable=self.selection_heading).pack(anchor="w")
        for selector in (self.config_picker, self.previous_picker, self.compare_picker):
            protect_closed_selector(selector)
        self.release_table = table(panel, ("Mod", "Version", "Side", "Reference"), height=10)
        self.removed_release_row: int | None = None
        selection_panel = ttk.LabelFrame(panel, text="Selected mod", padding=6)
        selection_panel.pack(side="bottom", fill="x", pady=(6, 0), before=self.release_table.master)
        self.selection_hint = VersionInspector.hint(selection_panel)
        selection_actions = ttk.Frame(selection_panel)
        selection_actions.pack(fill="x")
        self.selection_buttons = {}
        for label, action in (
            ("Edit selection", lambda: self.edit_selection(self.active_selection())),
            ("Remove", lambda: self.remove_selection(self.active_selection())),
        ):
            self.selection_buttons[label] = self.button(selection_actions, label, action)
        self.inspect_button = ttk.Button(selection_actions, text="Inspect JAR", command=self.inspect_selection)
        self.inspect_button.pack(side="left")
        wrap_controls(selection_actions)
        self.release_table.bind("<<TreeviewSelect>>", lambda _: self.release_action_state())
        self.release_table.bind("<Double-1>", lambda event: self.invoke_row(self.release_table, event, self.selection_buttons["Edit selection"]))
        self.release_table.bind("<Return>", lambda _: self.selection_buttons["Edit selection"].invoke())
        self.release_table.bind("<Up>", self.move_release_focus)
        self.release_table.bind("<Down>", self.move_release_focus)
        self.release_search.bind("<Down>", lambda _: self.focus_table(self.release_table))
        self.release_query.trace_add("write", lambda *_: self.render_release())
        self.release_action_state()

    def toggle_release_settings(self) -> None:
        if self.release_settings_open.get():
            self.release_settings.pack(fill="x", after=self.release_settings_toggle)
        else:
            self.release_settings.pack_forget()

    def release_action_state(self) -> None:
        draft = self.draft
        dirty = draft is not None and draft.dirty
        idle = self.active_task is None
        problem = self.release_problem(previous=True)
        trials = {channel.value: self.trial_problem(channel.value) for channel in DevRelease}
        dependants = [name for name, release in self.releases.items() if draft and name != draft.value.version and release.last_version == draft.value.version]
        selected, _ = self.selections()
        mods = self.data.assets.mods_by_id() if self.context else {}
        can_add = bool(self.selection_candidates())
        available = {
            "Open release": bool(self.manifest_list.selection()),
            "Reload releases": True,
            "New from…": bool(self.releases),
            "Trial daily": not trials["daily"],
            "Trial experimental": not trials["experimental"],
            "File exclusions": self.context is not None,
            "View Changes": draft is not None,
            "Save": dirty,
            "Discard Changes": dirty,
            "Add mod": draft is not None and can_add,
        }
        for name, button in self.release_commands.items():
            button.state(["!disabled"] if idle and available[name] else ["disabled"])
        hints = []
        if not self.manifest_list.selection():
            hints.append("Select a saved release to open.")
        if not self.releases:
            hints.append("Reload releases before creating a copy.")
        if self.release_scope and trials[self.release_scope]:
            hints.append(trials[self.release_scope])
        elif self.release_scope:
            hints.append("Local trial updates the draft only. Review changes, then Save. CI runs opens GitHub.")
        if draft and draft.saved and not self.release_scope and not self.show_hidden.get():
            active = self.releases.get(draft.value.version)
            if active is not None and not active.visible:
                hints.append(f"Active release {active.version!r} is filtered out. Enable Show hidden releases to show it; its draft remains active.")
        self.release_hint.configure(text=" ".join(hints))
        visibility = "Visible" if draft and draft.value.visible else "Hidden"
        self.draft_panel.configure(text=f"Release draft · {draft.value.version} · {visibility}" if draft else "Release draft")
        self.release_actions.entryconfigure(0, label="Hide" if draft and draft.value.visible else "Show")
        for control in (self.config_picker, self.config_find, self.previous_picker):
            control.state(["!disabled"] if idle and draft is not None else ["disabled"])
        self.release_menu.state(["!disabled"] if draft is not None else ["disabled"])
        if draft and draft.value.is_dev_version:
            self.previous_picker.state(["disabled"])
        for label, enabled in (
            (0, draft is not None),
            ("Delete…", draft is not None and draft.saved and not draft.value.is_dev_version and not dependants),
            ("Changelog", draft is not None and draft.saved and not dirty and not problem),
        ):
            self.release_actions.entryconfigure(label, state="normal" if idle and enabled else "disabled")
        comparison = draft is not None and self.compare_picker.get() in self.releases
        self.compare_button.state(["!disabled"] if comparison else ["disabled"])
        self.compare_picker.state(["!disabled"] if draft is not None else ["disabled"])
        busy = f"{self.active_task.get_name()} is running; editing is unavailable." if self.active_task else ""
        hint = (
            "Open or create a release to edit its draft."
            if draft is None
            else "New draft; Save before deleting or generating a changelog."
            if not draft.saved
            else "Unsaved changes; Save before generating a changelog."
            if dirty
            else "Saved; no draft changes."
        )
        summary = hint
        if draft and not comparison:
            hint += " Choose a saved release in Compare to compare it with this draft."
        if draft and not can_add:
            unselected = any(key not in selected or selected[key][1].side == Side.NONE for key in mods)
            hint += " Unselected catalog mods have no versions yet." if unselected else " All catalog mods are already selected."
        if draft and draft.value.is_dev_version:
            expected = f"previous_{draft.value.version}"
            hint += f" Previous release is fixed to {expected}. Active rolling channels cannot be deleted."
            if draft.value.last_version != expected:
                hint += f" Invalid saved baseline: {draft.value.last_version or '(none)'}."
        if dependants:
            hint += f" Baseline for {', '.join(dependants)}; hide this release instead of deleting it."
        self.draft_details = f"{hint}\n{problem}".strip()
        if problem:
            summary += f" {problem.splitlines()[0]} See Release actions → Release status."
        elif not can_add and draft:
            summary = hint
        self.draft_hint.configure(text=busy or summary)
        item = next(iter(self.release_table.selection()), "")
        resolved = selected.get(item)
        missing = self.unresolved_rows.get(item)
        editable = bool(resolved and resolved[0].versions) or (missing is not None and bool(self.selection_candidates(replacement=True)))
        self.selection_buttons["Edit selection"].state(["!disabled"] if idle and draft is not None and editable else ["disabled"])
        self.selection_buttons["Remove"].state(["!disabled"] if idle and draft is not None and (resolved or missing) else ["disabled"])
        self.inspect_button.state(["!disabled"] if resolved else ["disabled"])
        detail = "Select a mod or unresolved reference."
        if resolved:
            mod, info = resolved
            detail = f"{mod.name} · {info.version} · {(info.side or mod.side).value}"
            if not mod.versions:
                detail += " · No catalog versions available to edit."
        elif missing:
            reference, info = missing
            detail = f"{reference[1]} · {info.version} · Unresolved; JAR unavailable."
            if not editable:
                detail += " No replacement mod available."
        self.selection_hint.configure(text=f"{detail}\n{busy}" if busy else detail)

    def release_choices(self) -> None:
        rows = [
            (name, (name if release.visible else f"{name} (hidden)",))
            for name, release in self.releases.items()
            if RELEASE_CHANNELS.get(name, "") == self.release_scope and (self.release_scope or release.visible or self.show_hidden.get())
        ]
        self.replace_rows(self.manifest_list, rows)
        self.compare_picker.configure(values=tuple(self.releases))
        self.release_action_state()

    def show_release_scope(self, scope: str) -> None:
        self.release_scope = scope
        self.release_scope_choice.set(scope)
        for name, page in self.release_pages.items():
            if name == scope:
                page.pack(fill="x")
            else:
                page.pack_forget()
        self.release_choices()

    def release_scope_changed(self) -> None:
        scope = self.release_scope_choice.get()
        if scope == self.release_scope:
            return
        self.release_scope_choice.set(self.release_scope)
        self.start("Switch release workspace", lambda: self.switch_release_scope(scope))

    async def switch_release_scope(self, scope: str) -> str | None:
        if not await self.leave_draft():
            return None
        await self.load_releases(switching=True)
        name = scope or self.manual_release
        if not scope and name not in self.releases:
            name = next((name for name, release in self.releases.items() if name not in RELEASE_CHANNELS and release.visible), "")
        if name in self.releases:
            self.open_release(name)
            return f"Opened {name}"
        self.show_release_scope(scope)
        self.draft = None
        self.select_manifest_row()
        self.compare_picker.set("")
        self.render_draft()
        return f"Missing channel: {scope}" if scope else "No manual release available; use New from…"

    def select_manifest_row(self, name: str = "") -> None:
        if name and self.manifest_list.exists(name):
            self.manifest_list.selection_set(name)
            self.manifest_list.focus(name)
            self.manifest_list.see(name)
        else:
            self.manifest_list.selection_remove(*self.manifest_list.selection())

    def selections(self):
        return self.draft.value.resolve_selections(self.data.assets) if self.draft and self.context else ({}, {})

    def render_release(self) -> None:
        if self.context is None:
            return
        self.removed_release_row = None
        selected, unresolved = self.selections()
        query = self.release_query.get().strip().casefold()
        rows = [
            (
                key,
                (
                    mod.name,
                    info.version,
                    info.side.value if info.side else mod.side.value,
                    "Not checked" if self.catalog_error else "OK" if mod.has_version(info.version) else "Missing tag",
                ),
            )
            for key, (mod, info) in sorted(selected.items(), key=lambda row: row[1][0].name.casefold())
            if (query in mod.name.casefold() or query in key) and info.side != Side.NONE
        ]
        matches = len(rows)
        self.unresolved_rows.clear()
        for reference, info in unresolved.items():
            section, key = reference
            name = f"{key} ({section})"
            if query not in name.casefold():
                continue
            item = f"!{section}:{key}"
            rows.append((item, (name, info.version, info.side.value if info.side else "—", "Not checked" if self.catalog_error else "Unresolved")))
            self.unresolved_rows[item] = reference, info
        self.replace_rows(self.release_table, rows)
        if self.draft is None:
            self.selection_heading.set("No release open")
        else:
            total = len(unresolved) + sum(info.side != Side.NONE for _, info in selected.values())
            issues = len(unresolved) + sum(info.side != Side.NONE and not mod.has_version(info.version) for mod, info in selected.values())
            heading = f"{matches + len(self.unresolved_rows)}/{total} mods"
            self.selection_heading.set(f"{heading} · {issues} unresolved" if issues else heading)
        self.release_action_state()

    def render_draft(self) -> None:
        release = self.draft.value if self.draft else None
        title = release.version if release else "No release loaded"
        self.banner.set(f"Release: {title}  ·  {'Unsaved changes' if self.draft and self.draft.dirty else 'Saved' if release else 'Workspace'}")
        if self.catalog_error:
            self.banner.set(f"{self.banner.get()} · Catalog not checked")
        elif release is not None:
            try:
                release.validate_release(self.data.assets)
            except InvalidReleaseException:
                self.banner.set(f"{self.banner.get()} · Invalid references")
        self.config_picker.configure(values=tuple(v.version_tag for v in reversed(self.data.assets.config.versions)))
        self.config_picker.set(release.config if release else "")
        self.settings_summary.configure(
            text=f"Config: {release.config} · Previous release: {release.last_version or 'not set'}" if release else "No release settings"
        )
        self.config_status.set(
            "Configuration availability not checked."
            if release is not None and self.catalog_error
            else (
                "Archived · no ZIP in fetched releases · excluded from automatic trials."
                if release is not None and release.config in self.data.assets.config.archived_versions
                else ""
            )
        )
        self.previous_picker.configure(values=("", *(name for name in self.releases if release is not None and name != release.version)))
        self.previous_picker.set(release.last_version or "" if release else "")
        if release is not None and release.is_dev_version:
            self.previous_picker.pack_forget()
            self.fixed_previous.configure(text=f"previous_{release.version} (fixed)")
            self.fixed_previous.pack(side="left", fill="x", expand=True)
        else:
            self.fixed_previous.pack_forget()
            self.previous_picker.pack(side="left", fill="x", expand=True)
        self.render_release()
        self.build_action_state()

    def open_release(self, name: str) -> None:
        if name not in self.releases:
            raise ValueError(f"Release {name!r} is unavailable")
        release = self.releases[name]
        self.draft = ReleaseDraft.open(release, self.data.assets)
        scope = RELEASE_CHANNELS.get(name, "")
        if not scope:
            self.manual_release = name
        self.show_release_scope(scope)
        self.select_manifest_row(release.version)
        self.compare_picker.set(release.last_version or "")
        self.render_draft()

    async def leave_draft(self) -> bool:
        if self.draft and self.draft.dirty:
            choice = askyesnocancel("Unsaved release", f"Save changes to {self.draft.value.version}?", default="cancel", parent=self)
            if choice is None:
                return False
            if choice:
                self.note(await self.save_draft())
        return True

    def need_draft(self) -> ReleaseDraft:
        if self.draft is None:
            raise ValueError("Open or create a release first")
        return self.draft

    def invoke_row(self, tree: ttk.Treeview, event, button: ttk.Button) -> str:
        item = tree.identify_row(event.y)
        if item and tree.identify_region(event.x, event.y) in {"cell", "tree"}:
            tree.selection_set(item)
            tree.focus(item)
            self.update_actions()
            button.invoke()
        return "break"

    async def switch_release(self, name: str | None = None) -> str | None:
        name = name if name is not None else next(iter(self.manifest_list.selection()), "")
        if not name:
            raise ValueError("Select a release to open")
        try:
            if not await self.leave_draft():
                self.select_manifest_row(self.draft.value.version if self.draft and self.draft.saved else "")
                return None
            await self.load_releases()
            self.open_release(name)
        except (InvalidReleaseException, OSError, ValueError):
            self.select_manifest_row(self.draft.value.version if self.draft and self.draft.saved else "")
            raise
        return f"Opened {name}"

    async def new_release(self) -> str | None:
        if not self.releases:
            raise ValueError("No release available to copy")

        def validate_name(name: str) -> None:
            if name in RELEASE_CHANNELS:
                raise ValueError("Rolling channel and snapshot names are reserved. Choose a manual release name.")
            if not name or name in {".", ".."} or any(c in name for c in '/\\:<>|"*?') or name in self.data.mod_pack.releases:
                raise ValueError("Enter a new release name without path or filename characters")

        source = self.draft.value.version if self.draft and self.draft.saved else next(iter(self.releases))
        sources = (source, *(name for name in self.releases if name != source))
        values = Form(
            self,
            "New release draft",
            {"Release name": "", "Copy from release": sources},
            validators={"Release name": validate_name},
            submit="Create draft",
            message="Creates an unsaved draft. Use Save in Releases to write its manifest.",
        ).result
        if values is None:
            return None
        name = values["Release name"]
        validate_name(name)
        if not await self.leave_draft():
            return None
        source = values["Copy from release"]
        await self.load_releases()
        if source not in self.releases:
            raise ValueError(f"Source release {source!r} is no longer available")
        if name in self.data.mod_pack.releases:
            raise ValueError(f"Release {name!r} already exists")
        self.draft = ReleaseDraft.open(self.releases[source], self.data.assets, name=name)
        self.manual_release = name
        self.show_release_scope("")
        self.select_manifest_row()
        self.compare_picker.set(source)
        self.render_draft()
        return f"New draft {name} from {source}"

    def set_previous_release(self, _) -> None:
        if self.draft is not None and self.active_task is None:
            if not self.draft.value.is_dev_version:
                self.draft.value.last_version = self.previous_picker.get() or None
            self.render_draft()

    def set_config(self, _) -> None:
        if self.draft is not None and self.active_task is None:
            self.draft.value.config = self.config_picker.get()
            self.render_draft()

    async def add_to_release(self) -> str | None:
        self.need_draft()
        ids = self.selection_candidates()
        if not ids:
            raise ValueError("No unselected catalog mod is available")

        def validate_mod(name: str) -> None:
            if name not in ids:
                raise ValueError("Choose an unselected catalog mod with a version")

        entered: dict[str, str | bool] = {}
        while True:
            values = Form(
                self,
                "Select catalog mod",
                {"Mod": tuple(sorted(ids, key=str.casefold))},
                validators={"Mod": validate_mod},
                submit="Next: version and side",
                initial=entered,
            ).result
            if values is None:
                return None
            result = self.choose_selection(ids[values["Mod"]], back=True)
            if result is not None:
                return result

    def selection_candidates(self, *, replacement: bool = False) -> dict[str, str]:
        selected, _ = self.selections()
        mods = self.data.assets.mods_by_id() if self.context else {}
        return {
            mod.name: key for key, mod in mods.items() if mod.versions and (key not in selected or (not replacement and selected[key][1].side == Side.NONE))
        }

    def active_selection(self) -> str:
        item = self.release_table.selection()
        if not item:
            raise ValueError("Select a mod or unresolved reference")
        return item[0]

    def inspect_selection(self) -> None:
        selected, _ = self.selections()
        item = self.release_table.selection()
        if item and item[0] in selected:
            self.open_mod(item[0], selected[item[0]][1].version)

    async def edit_selection(self, item: str | None = None) -> str | None:
        item = item if item is not None else self.active_selection()
        if replacement := self.unresolved_rows.get(item):
            ids = self.selection_candidates(replacement=True)
            if not ids:
                raise ValueError("No unselected catalog mod is available as a replacement")
            reference, _ = replacement

            def validate_mod(name: str) -> None:
                if name not in ids:
                    raise ValueError("Choose a catalog mod to replace this reference")

            entered: dict[str, str | bool] = {}
            while True:
                values = Form(
                    self,
                    f"Replace unresolved selection · {reference[1]}",
                    {"Mod": ("", *sorted(ids, key=str.casefold))},
                    validators={"Mod": validate_mod},
                    submit="Next: version and side",
                    initial=entered,
                ).result
                if values is None:
                    return None
                mod_id = ids.get(values["Mod"])
                if mod_id is None:
                    raise ValueError("Choose a catalog mod to replace this reference")
                result = self.choose_selection(mod_id, replace=replacement, back=True)
                if result is not None:
                    return result
        return self.choose_selection(item)

    def choose_selection(self, mod_id: str, *, replace: tuple[SelectionRef, ModVersionInfo] | None = None, back: bool = False) -> str | None:
        draft = self.need_draft()
        mod = self.data.assets.mods_by_id()[mod_id]
        if not mod.versions:
            raise ValueError(f"{mod.name} has no versions")
        selected, _ = self.selections()
        checked = selected[mod_id][1] if mod_id in selected and selected[mod_id][1].side != Side.NONE else None
        tags = tuple(version.version_tag for version in reversed(mod.versions))
        tag = "" if replace else checked.version if checked else mod.latest_version
        if tag not in tags:
            tag = ""
        tags = (tag, *(value for value in tags if value != tag))
        side = replace[1].side if replace else checked.side if checked else mod.side
        sides = tuple(value for value in SIDES if (checked is not None and not replace) or value != Side.NONE.value)
        first_side = side.value if side is not None and side.value in sides else ""
        options = (first_side, *(value for value in sides if value != first_side))

        def validate_side(value: str) -> None:
            if value not in sides:
                raise ValueError("Choose an explicit side for this selection")

        def validate_tag(values: dict[str, str]) -> None:
            if values["Side for this release"] != Side.NONE.value and not mod.has_version(values["Tag"]):
                raise ValueError("Choose an existing version for the selected mod")

        if values := Form(
            self,
            f"Draft selection · {mod.name}",
            {"Tag": tags, "Side for this release": options},
            validators={"Side for this release": validate_side},
            validate_values=validate_tag,
            submit="Apply to draft",
            cancel="Back" if back else "Cancel",
            message="Changes only this release draft. Save writes the manifest; Discard Changes restores the saved selection.",
        ).result:
            validate_side(values["Side for this release"])
            validate_tag(values)
            if values["Side for this release"] == Side.NONE.value:
                return self.remove_draft_selection(mod_id)
            draft.select(mod_id, values["Tag"], Side(values["Side for this release"]), self.data.assets, replace=replace[0] if replace else None)
            self.render_draft()
            if not self.release_table.exists(mod_id):
                self.release_query.set("")
            self.release_table.selection_set(mod_id)
            self.focus_table(self.release_table)
            return f"Updated draft selection for {mod.name}"
        return None

    async def remove_selection(self, item: str | None = None) -> str:
        return self.remove_draft_selection(item if item is not None else self.active_selection())

    def remove_draft_selection(self, item: str) -> str:
        draft = self.need_draft()
        index = self.release_table.index(item)
        position = self.release_table.yview()[0]
        if missing := self.unresolved_rows.get(item):
            draft.remove(missing[0])
        else:
            draft.select(item, "", Side.NONE, self.data.assets)
        self.render_draft()
        self.release_table.selection_remove(*self.release_table.selection())
        self.release_table.focus("")
        self.release_table.yview_moveto(position)
        self.removed_release_row = index
        self.release_table.focus_set()
        self.release_action_state()
        return "Removed from draft"

    async def compare(self, name: str | None = None) -> str:
        draft = self.need_draft()
        name = name if name is not None else self.compare_picker.get()
        if name not in self.releases:
            raise ValueError("Select a previous release to compare")
        changes = self.data.comparison.describe_changes(draft.value, self.releases[name])
        self.show_report(f"{name} → {draft.value.version}", [(None, line) for line in changes])
        return f"Compared with {name}"

    async def preview_changes(self) -> str:
        draft = self.need_draft()
        changes = self.data.comparison.describe_changes(draft.value, draft.baseline)
        if draft.value.last_version != draft.baseline.last_version:
            changes.append(f"Changelog base: {draft.baseline.last_version or '(none)'} → {draft.value.last_version or '(none)'}")
        changes.extend(draft.repair_changes(self.data.assets))
        self.show_report(f"Draft changes · {draft.value.version}", [(None, line) for line in changes])
        return f"{len(changes)} preview item(s)"

    async def save_draft(self) -> str:
        draft = self.need_draft()
        if not draft.dirty:
            return "No unsaved changes"
        try:
            await asyncio.to_thread(draft.save, self.data)
        except (InvalidReleaseException, ValueError, OSError):
            try:
                fresh = await asyncio.to_thread(self.data.asset_service.load_assets)
                self.show_catalog(fresh)
            except (ValueError, OSError) as error:
                self.catalog_error = str(error) or type(error).__name__
                self.note(f"Catalog reload failed: {error}")
                self.render_draft()
            raise
        self.releases[draft.value.version] = draft.value.copy(deep=True)
        self.release_choices()
        self.select_manifest_row(draft.value.version)
        self.render_draft()
        return f"Saved {draft.value.version}"

    async def discard_draft(self) -> str | None:
        draft = self.need_draft()
        if not draft.dirty:
            return "No unsaved changes"
        if not askyesno("Discard release changes", f"Discard unsaved changes to {draft.value.version}?", parent=self, default="no"):
            return None
        name = draft.value.version if draft.saved else draft.baseline.version
        self.draft = None
        self.select_manifest_row()
        self.compare_picker.set("")
        self.render_draft()
        try:
            await self.load_releases()
        except (OSError, ValueError) as error:
            return f"Draft changes discarded; releases could not be reloaded: {error}"
        if name in self.releases:
            self.open_release(name)
        elif draft.saved:
            return f"Draft changes discarded; release {name!r} is no longer available"
        self.render_draft()
        return "Draft changes discarded"

    async def toggle_visibility(self) -> str:
        release = self.need_draft().value
        release.visible = not release.visible
        self.render_draft()
        return f"{release.version} is {'visible' if release.visible else 'hidden'} in the draft; Save to apply"

    async def delete_release(self) -> str | None:
        draft = self.need_draft()
        if not draft.saved:
            raise ValueError("This draft has not been saved; discard it instead")
        name = draft.value.version
        if not askyesno("Delete release", f"Delete {name} and its draft? Hide it instead to keep it for comparisons.", parent=self, default="no"):
            return None
        await asyncio.to_thread(self.data.release_service.delete_release, name, revision=draft.revision)
        self.draft = None
        self.releases.pop(name)
        self.release_choices()
        self.select_manifest_row()
        self.render_draft()
        return f"Deleted {name}"

    def trial_problem(self, channel: str) -> str:
        current = self.releases.get(channel)
        if current is None:
            return f"Missing channel: {channel}. Restore its manifest and use Reload releases."
        try:
            current.validate_rolling_baseline()
        except ValueError as error:
            return f"{error} Correct its saved manifest and use Reload releases."
        if current.last_version not in self.releases:
            return f"Missing snapshot: {current.last_version}. Restore its manifest and use Reload releases."
        return ""

    async def trial(self, channel: DevRelease) -> str | None:
        pending = self.draft if self.draft and self.draft.dirty else None
        if not await self.leave_draft():
            return None
        saved = f"Saved {pending.value.version} · " if pending is not None and not pending.dirty else ""
        await self.load_releases()
        if problem := self.trial_problem(channel.value):
            raise ValueError(problem)
        current = self.releases[channel.value]
        generated, _ = await self.data.update_service.update_release(channel.value, current, update_available=False)
        self.releases[channel.value] = current
        self.open_release(channel.value)
        draft = self.need_draft()
        draft.value = generated.copy(update={"last_updated": draft.baseline.last_updated})
        self.render_draft()
        await self.preview_changes()
        return f"{saved}{channel.value} trial result in draft"

    async def changelog(self) -> str:
        draft = self.saved_draft()
        name, revision = draft.value.version, draft.revision
        expected_selections = draft.value.as_v2(self.data.assets)[0].mods
        previous_revision = self.comparison_revision(draft.value)
        context = await asyncio.to_thread(AppContext, self.data.client)
        release = await asyncio.to_thread(saved_release, context, name, revision=revision, expected_selections=expected_selections)
        path = await asyncio.to_thread(write_release_changelog, context, release, previous_revision=previous_revision)
        return f"Wrote changelog: {path}"

    async def file_exclusions(self) -> str | None:
        pack = self.data.mod_pack
        current = await asyncio.to_thread(self.data.persistence.load)
        for field in current.__fields__:
            if field.endswith("_exclusions"):
                setattr(pack, field, getattr(current, field))
        scope, path, message = "", "", ""
        remove = False
        outcome = None
        failures: set[tuple[Side, str | None, str, bool]] = set()
        while True:
            result = FileExclusions(self, current, scope=scope, path=path, message=message, remove=remove).result
            if result is None:
                if failures:
                    self.task_outcome = "Partially completed" if outcome == "File exclusions saved" else "Failed"
                    return f"File exclusions {self.task_outcome.lower()} · {len(failures)} unresolved change(s)"
                return outcome
            side, java, path, remove = result
            scope = next(name for name, pair in FileExclusions.scopes.items() if pair == (side, java))
            target = side, java, path.replace("\\", "/"), remove
            try:
                changed = await asyncio.to_thread(self.data.persistence.update_exclusion, pack, side, path, remove=remove, java=java)
            except (ValueError, OSError) as error:
                failures.add(target)
                message = f"Not saved: {error}. Correct the path or retry; earlier saved exclusions are kept."
                self.note(f"File exclusions · {scope} · {'Remove' if remove else 'Add'} {path}: {message}")
                showerror("File exclusions not saved", message, parent=self)
                continue
            failures.discard(target)
            current = pack.copy(deep=True)
            outcome = "File exclusions saved" if changed else outcome or "No change to file exclusions"
            message = f"{'Removed' if remove else 'Added'}: {path}" if changed else f"Already {'absent' if remove else 'excluded'}: {path}"
            path, remove = "", False

    def build_widgets(self) -> None:
        split = ttk.Panedwindow(self.build_tab, orient="horizontal")
        split.pack(fill="both", expand=True)
        settings, results = ttk.Frame(split, width=420), ttk.Frame(split, padding=(10, 0, 0, 0))
        split.add(settings, weight=1)
        split.add(results, weight=2)
        panel = scrollable_panel(settings)
        self.target_panel = ttk.LabelFrame(panel, text="Assembly · saved release", padding=8)
        self.target_panel.pack(fill="x")
        actions = ttk.Frame(self.target_panel)
        actions.pack(fill="x", pady=(0, 8))
        self.preset = StringVar(self, "Stable release")
        self.preset_buttons = {}
        for label in (*PRESETS, "Manual release"):
            button = ttk.Radiobutton(actions, text=label, value=label, variable=self.preset, command=self.select_preset)
            button.pack(side="left")
            self.preset_buttons[label] = button
            self.mutating.append(button)
        wrap_controls(actions)
        targets = ttk.Frame(self.target_panel)
        targets.pack(fill="x")
        self.target_vars = {target: BooleanVar(self, value=target in PRESETS["Stable release"]) for target in TARGETS}
        for server, label in ((False, "Client targets"), (True, "Server targets")):
            checks = ttk.LabelFrame(targets, text=label, padding=6)
            checks.pack(fill="x", pady=(0, 4))
            for target in TARGETS:
                if target[0].is_server() != server:
                    continue
                flag = self.target_vars[target]
                checkbox = ttk.Checkbutton(checks, text=target_label(target, compact=True), variable=flag, command=lambda: self.preset.set("Manual release"))
                checkbox.pack(anchor="w")
                self.mutating.append(checkbox)
        commands = ttk.Frame(self.target_panel)
        commands.pack(fill="x", pady=(6, 0))
        self.cache_button = self.button(commands, PREPARE_CACHE_LABEL, lambda: self.build(cache_only=True))
        self.assemble_button = self.button(commands, "Assemble selected", self.build)
        wrap_controls(commands)
        self.build_hint = VersionInspector.hint(self.target_panel)
        self.output_heading = StringVar(self, "No build or cache preparation run")
        output_title = ttk.Label(results, textvariable=self.output_heading)
        output_title.pack(fill="x", pady=(0, 6))
        output_title.bind("<Configure>", lambda event: output_title.configure(wraplength=event.width))
        self.outputs = table(results, ("Result", "Output / diagnostic"), height=10)
        self.outputs.column("Result", width=110, stretch=False)
        self.outputs.column("Output / diagnostic", width=660)
        output_actions = ttk.Frame(results)
        output_actions.pack(side="bottom", fill="x", before=self.outputs.master)
        self.open_output_button = self.button(
            output_actions, "Open selected result", lambda: self.open_build_row(next(iter(self.outputs.selection()), "")), exclusive=False
        )
        self.outputs_folder_button = self.button(output_actions, "Open outputs folder", lambda: self.open_path(RELEASE_DIR), exclusive=False)
        links = ttk.Menubutton(output_actions, text="CI runs ↗")
        workflow_menu = Menu(links, tearoff=False)
        for name in ("daily", "experimental", "custom"):
            workflow_menu.add_command(label=f"{name.capitalize()} runs", command=lambda name=name: webbrowser.open(f"{WORKFLOWS}/{name}-modpack-build.yml"))
        links.configure(menu=workflow_menu)
        links.pack(side="left")
        wrap_controls(output_actions)
        self.output_hint = VersionInspector.hint(results)
        self.output_hint.pack_configure(side="bottom", before=self.outputs.master)
        solder = ttk.LabelFrame(panel, text="Technic Solder", padding=8)
        solder.pack(fill="x", pady=(4, 0))
        solder_actions = ttk.Frame(solder)
        solder_actions.pack(fill="x")
        self.publish_button = self.button(solder_actions, "Publish to Solder…", self.publish)
        wrap_controls(solder_actions)
        steps = VersionInspector.hint(solder)
        steps.configure(text="1. Assemble technic archive\n2. Manually transfer the files to the mirror\n3. Publish the release to solder")
        self.outputs.bind("<<TreeviewSelect>>", lambda _: self.build_action_state())
        self.outputs.bind("<Double-1>", lambda event: self.invoke_row(self.outputs, event, self.open_output_button))
        self.outputs.bind("<Return>", lambda _: self.open_output_button.invoke())
        for flag in self.target_vars.values():
            flag.trace_add("write", lambda *_: self.build_action_state())
        self.build_action_state()

    def build_action_state(self) -> None:
        draft = self.draft
        saved = draft is not None and draft.saved and not draft.dirty
        problem = self.release_problem()
        previous_problem = self.release_problem(previous=True)
        ready = saved and not problem
        idle = self.active_task is None
        targets = any(flag.get() for flag in self.target_vars.values())
        self.target_panel.configure(text=f"Assembly · {draft.value.version}" if draft else "Assembly · no release open")
        self.cache_button.state(["!disabled"] if idle and ready else ["disabled"])
        self.assemble_button.state(["!disabled"] if idle and ready and not previous_problem and targets else ["disabled"])
        archive = RELEASE_TECHNIC_DIR / technic_archive_name(draft.value.version) if draft else None
        self.publish_button.state(["!disabled"] if idle and ready and archive is not None and archive.is_file() else ["disabled"])
        reason = "Open or create a release first." if draft is None else "Save or discard the draft before using the saved release." if not saved else problem
        if self.active_task:
            reason = f"{self.active_task.get_name()} is running; assembly and publication are unavailable."
        self.build_hint.configure(
            text=reason
            or previous_problem
            or (
                "No Previous release. Choose it in Releases → settings and Save before assembly. Cache preparation remains available."
                if draft and not draft.value.last_version
                else "Choose at least one target to assemble."
                if not targets
                else "Builds use the saved manifest."
            )
        )
        selected = self.outputs.selection()
        item = self.build_rows.get(selected[0]) if selected else None
        available = isinstance(item, (Path, str)) or (item is not None and self.context is not None and item[0] in self.data.assets.mods_by_id())
        self.open_output_button.state(["!disabled"] if available else ["disabled"])
        self.outputs_folder_button.state(["!disabled"] if RELEASE_DIR.is_dir() else ["disabled"])
        hint = "" if available else "Select an output, failure, warning, or mod diagnostic to open."
        if not RELEASE_DIR.is_dir():
            hint += " The outputs folder has not been created yet."
        self.output_hint.configure(text=hint.strip())

    def select_preset(self) -> None:
        preset = PRESETS.get(self.preset.get())
        if preset is not None:
            for target, flag in self.target_vars.items():
                flag.set(target in preset)

    def release_problem(self, *, previous: bool = False) -> str:
        if self.context is None:
            return "Catalog not loaded. Use Reload releases."
        if self.catalog_error:
            return f"Catalog not checked: {self.catalog_error}. Use Reload releases."
        if self.draft is None:
            return ""
        release = self.draft.value
        try:
            release.validate_release(self.data.assets)
            if previous:
                release.validate_rolling_baseline()
                if release.last_version and release.last_version not in self.releases:
                    return f"Previous release {release.last_version!r} is unavailable. Restore its manifest and use Reload releases."
        except (InvalidReleaseException, ValueError) as error:
            return str(error)
        return ""

    def saved_draft(self) -> ReleaseDraft:
        draft = self.need_draft()
        if draft.dirty:
            raise ValueError("Save or discard the draft before using the saved release")
        return draft

    def comparison_revision(self, release: GTNHRelease) -> bytes:
        previous = self.releases.get(release.last_version or "")
        return previous._revision if previous is not None else b""

    async def build(self, *, cache_only: bool = False) -> str | None:
        draft = self.saved_draft()
        if not cache_only:
            draft.value.validate_rolling_baseline()
        if not cache_only and not draft.value.last_version:
            raise ValueError(f"Select Previous release in Releases and save before assembling {draft.value.version}.")
        name, revision = draft.value.version, draft.revision
        expected_selections = draft.value.as_v2(self.data.assets)[0].mods
        previous_revision = self.comparison_revision(draft.value)
        targets = tuple(target for target, flag in self.target_vars.items() if flag.get())
        if not cache_only and not targets:
            raise ValueError("Choose at least one target")
        if not cache_only and not askyesno(
            "Assemble saved release", f"Assemble {name}?\n\n" + "\n".join(target_label(target) for target in targets), parent=self, default="no"
        ):
            return None
        loop = asyncio.get_running_loop()

        def progress(message: str) -> None:
            loop.call_soon_threadsafe(self.note, message)

        async def ask_cache(message: str) -> bool:
            return askyesno("Use verified legacy cache", message, parent=self, default="no")

        async def confirm_cache(message: str) -> bool:
            return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(ask_cache(message), loop))

        tags = ("cache",) if cache_only else ()
        if cache_only and self.build_release == name:
            previous = self.outputs.tag_has("cache")
            self.outputs.delete(*previous)
            for item in previous:
                self.build_rows.pop(item, None)
        else:
            self.outputs.delete(*self.outputs.get_children())
            self.build_rows.clear()
        self.build_release = name
        self.output_heading.set(f"Last build / cache results · {name}")
        reload_failed = False
        try:
            result = await asyncio.to_thread(
                lambda: asyncio.run(
                    run_build(
                        name,
                        () if cache_only else targets,
                        progress,
                        revision=revision,
                        expected_selections=expected_selections,
                        previous_revision=previous_revision,
                        confirm_legacy_cache=confirm_cache,
                    )
                )
            )
        finally:
            try:
                fresh = await asyncio.to_thread(self.data.asset_service.load_assets)
                self.show_catalog(fresh)
            except Exception as error:
                reload_failed = True
                self.catalog_error = str(error) or type(error).__name__
                self.render_draft()
                warning = f"Catalog reload failed: {self.catalog_error}"
                item = self.outputs.insert("", "end", values=("Warning", warning), tags=tags)
                self.build_rows[item] = warning
                self.note(warning)
        for path in result.files:
            item = self.outputs.insert("", "end", values=("Created", str(path)))
            self.build_rows[item] = path
        for message in result.failures:
            item = self.outputs.insert("", "end", values=("Failed", message.splitlines()[0]), tags=tags)
            self.build_rows[item] = message
        for warning in result.warnings:
            item = self.outputs.insert("", "end", values=("Warning", warning), tags=tags)
            self.build_rows[item] = warning
        for selection, message in result.blockers:
            item = self.outputs.insert("", "end", values=("Mod diagnostic", message), tags=tags)
            self.build_rows[item] = selection
        if result.failures:
            rows: list[tuple[tuple[str, str | None] | None, str]] = [(None, message) for message in result.failures]
            rows.extend(result.blockers)
            action = PREPARE_CACHE_LABEL if cache_only else "Assemble selected"
            rows.append((None, f"Resolve the reported issue, then use {action} to retry."))
            self.show_report(f"Build diagnostics · {name}", rows, focus=False)
        warning_count = len(result.warnings) + int(reload_failed)
        warnings = f", {warning_count} warning(s)" if warning_count else ""
        if reload_failed:
            warnings += " · Catalog reload failed; use Reload releases"
        if cache_only:
            summary = f"Cache preparation failed for {name}" if result.failures else f"Cache prepared for {name}"
        else:
            summary = f"{name} · {len(result.files)} created, {len(result.failures)} failed"
        if result.failures:
            self.task_outcome = "Partially completed" if result.files else "Failed"
        elif reload_failed:
            self.task_outcome = "Partially completed"
        else:
            self.task_outcome = "Finished with warnings" if result.warnings else "Finished"
        return summary + warnings

    async def open_path(self, path: Path) -> str:
        if not path.exists():
            raise ValueError(f"Path not found: {path}")
        if sys.platform == "win32":
            os.startfile(path)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])
        return f"Opened {path}"

    async def open_build_row(self, row: str | None = None) -> str:
        row = row if row is not None else next(iter(self.outputs.selection()), "")
        item = self.build_rows.get(row)
        if isinstance(item, Path):
            return await self.open_path(item.parent)
        if isinstance(item, str):
            self.show_report(f"Build diagnostic · {self.build_release}", [(None, item)])
            return "Opened build diagnostic"
        if item is not None:
            mod_id, tag = item
            if mod_id not in self.data.assets.mods_by_id():
                raise ValueError(f"Catalog ID {mod_id!r} is no longer available")
            self.open_mod(mod_id, tag)
            return f"Opened {mod_id} {tag} in the catalog"
        raise ValueError("Select a generated file or a mod diagnostic")

    async def publish(self) -> str | None:
        draft = self.saved_draft()
        name, revision = draft.value.version, draft.revision
        expected_selections = draft.value.as_v2(self.data.assets)[0].mods
        archive = RELEASE_TECHNIC_DIR / technic_archive_name(name)
        if not archive.is_file():
            raise ValueError(f"Prepare the Technic update ZIP first: {archive}")
        settings = await asyncio.to_thread(load_solder_config)
        token = settings["token"]
        if not all((settings["url"], settings["pack"], token)):
            raise ValueError("Set url, pack and token in solder.json before publishing")
        options = solder_build_options(settings)
        if not askyesno(
            "Confirm public Solder publication",
            f"Publish {settings['pack']} / {name} and update latest?\n\nConfirm you transferred the required ZIPs to the mirror.",
            parent=self,
            default="no",
        ):
            return None
        try:
            context = await asyncio.to_thread(AppContext, self.data.client)
            release = await asyncio.to_thread(saved_release, context, name, revision=revision, expected_selections=expected_selections)
            release.validate_release(context.assets)
            desired, jar_hashes = TechnicAssembler(context, release).get_publication_requirements()
            published = await publish_solder(
                archive,
                name,
                settings["url"],
                token,
                settings["pack"],
                desired_versions=desired,
                jar_hashes=jar_hashes,
                confirm_replace=lambda: askyesno(
                    "Replace existing Solder build",
                    f"Delete {settings['pack']} / {name} and publish its replacement? If publication fails after deletion, the existing build is not restored.",
                    parent=self,
                    default="no",
                ),
                progress=lambda message: self.note(message.replace(token, "[redacted]")),
                **options,
            )
        except Exception as error:
            raise ValueError(str(error).replace(token, "[redacted]")) from None
        return f"Published {settings['pack']} / {name}" if published else None

    async def close(self) -> None:
        if await self.leave_draft():
            if self.http:
                await self.http.aclose()
            self.closing = True
            self.destroy()


if __name__ == "__main__":
    async_mainloop(GUI2())
