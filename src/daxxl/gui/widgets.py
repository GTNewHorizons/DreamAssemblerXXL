from tkinter import BooleanVar, Misc, ttk
from tkinter.font import Font, nametofont


def heading_font(widget: Misc) -> Font:
    font = nametofont("TkDefaultFont", root=widget).copy()
    font.configure(size=round(font.cget("size") * 1.2), weight="bold")
    return font


def set_scrollbar(scroll: ttk.Scrollbar, first: str | float, last: str | float) -> None:
    scroll.set(first, last)
    if float(first) <= 0 and float(last) >= 1:
        scroll.grid_remove()
    else:
        scroll.grid()


def disclosure(parent: ttk.Frame, title: str) -> ttk.Frame:
    group = ttk.Frame(parent)
    group.pack(fill="x")
    expanded = BooleanVar(group)
    content = ttk.Frame(group)

    def toggle() -> None:
        if expanded.get():
            content.pack(fill="x")
        else:
            if str(group.focus_get()).startswith(f"{content}."):
                button.focus_set()
            content.pack_forget()

    button = ttk.Checkbutton(group, text=title, variable=expanded, command=toggle)
    button.pack(anchor="w", pady=(4, 6))
    return content
