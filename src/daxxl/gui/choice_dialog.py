from tkinter import StringVar, ttk
from tkinter.font import nametofont
from tkinter.simpledialog import Dialog

from daxxl.gui.widgets import set_scrollbar


class ChoiceDialog(Dialog):
    def __init__(self, parent, title: str, values: tuple[str, ...], selected: str) -> None:
        self.choices = values
        self.selected = selected
        self.result: str | None = None
        super().__init__(parent, title)

    def body(self, master):
        master.columnconfigure(0, weight=1)
        ttk.Label(master, text="Filter choices · Down to browse, Enter to choose").grid(row=0, column=0, sticky="w", pady=(0, 4))
        self.query = StringVar(self)
        self.search = ttk.Entry(master, textvariable=self.query, width=48)
        self.search.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        self.matches = ttk.Treeview(master, columns=("Value",), show="headings", selectmode="browse", height=10)
        self.matches.heading("Value", text="Choice")
        font = nametofont("TkDefaultFont")
        self.matches.column("Value", width=max((font.measure(value) + 20 for value in self.choices), default=200), minwidth=100)
        self.matches.grid(row=2, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(master, orient="vertical", command=self.matches.yview)
        scroll.grid(row=2, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(master, orient="horizontal", command=self.matches.xview)
        horizontal.grid(row=3, column=0, sticky="ew")
        self.matches.configure(
            yscrollcommand=lambda first, last: set_scrollbar(scroll, first, last),
            xscrollcommand=lambda first, last: set_scrollbar(horizontal, first, last),
        )
        self.count = StringVar(self)
        ttk.Label(master, textvariable=self.count).grid(row=4, column=0, sticky="w", pady=(4, 0))
        self.query.trace_add("write", lambda *_: self.filter())
        self.search.bind("<Down>", self.focus_matches)
        self.matches.bind("<Double-1>", self.choose_row)
        self.bind("<Control-f>", lambda _: self.search.focus_set())
        self.filter()
        return self.search

    def buttonbox(self) -> None:
        buttons = ttk.Frame(self, padding=8)
        buttons.pack(fill="x")
        self.choose = ttk.Button(buttons, text="Choose", command=self.ok)
        self.choose.pack(side="left")
        cancel = ttk.Button(buttons, text="Cancel", command=self.cancel)
        cancel.pack(side="right")
        cancel.bind("<Return>", self.cancel_key)
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)
        self.matches.bind("<<TreeviewSelect>>", lambda _: self.choose.state(["!disabled"] if self.matches.selection() else ["disabled"]))
        self.choose.state(["!disabled"] if self.matches.selection() else ["disabled"])
        self.update_idletasks()
        self.geometry(f"{min(self.winfo_reqwidth(), max(320, self.winfo_screenwidth() - 100))}x{self.winfo_reqheight()}")

    def filter(self) -> None:
        query = self.query.get().strip()
        folded = query.casefold()
        self.matches.delete(*self.matches.get_children())
        selected = exact = insensitive = ""
        for index, value in enumerate(self.choices):
            if folded not in value.casefold():
                continue
            row = self.matches.insert("", "end", iid=str(index), values=(value,))
            if query and value == query:
                exact = row
            elif query and value.casefold() == folded and not insensitive:
                insensitive = row
            if value == self.selected:
                selected = row
        rows = self.matches.get_children()
        self.count.set(f"{len(rows)} of {len(self.choices)} choices" if rows else "No matching choices")
        if rows:
            row = exact or insensitive or selected or rows[0]
            self.matches.selection_set(row)
            self.matches.focus(row)
            self.matches.see(row)

    def focus_matches(self, _) -> str:
        if self.matches.selection():
            self.matches.focus_set()
        return "break"

    def choose_row(self, event) -> str:
        if row := self.matches.identify_row(event.y):
            self.matches.selection_set(row)
            self.ok()
        return "break"

    def validate(self) -> bool:
        return bool(self.matches.selection())

    def cancel_key(self, _) -> str:
        self.cancel()
        return "break"

    def apply(self) -> None:
        self.result = self.choices[int(self.matches.selection()[0])]


def search_choice(selector: ttk.Combobox, title: str) -> None:
    if selector.instate(["disabled"]):
        return
    owner = selector.grab_current()
    result = ChoiceDialog(selector.winfo_toplevel(), title, tuple(selector.cget("values")), selector.get()).result
    if owner is not None and owner.winfo_exists():
        owner.grab_set()
    if result is not None:
        selector.set(result)
        selector.event_generate("<<ComboboxSelected>>")
    selector.focus_set()
