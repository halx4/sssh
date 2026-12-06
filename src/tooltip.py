"""Small tkinter helpers: hover tooltips (tkinter has none built in) and DPI scaling."""

from __future__ import annotations

import tkinter as tk


def ui_scale(widget: tk.Misc) -> float:
    """The screen's scale factor (1.0 at 96 DPI, 1.5 at 150%...), for sizes Tk gives in raw
    pixels, such as Treeview columns, which otherwise stay small on high-DPI screens."""
    return max(1.0, widget.winfo_fpixels("1i") / 96)


class Tooltip:
    """Shows `text` in a small box near the pointer after hovering `delay_ms` over `widget`."""

    def __init__(self, widget: tk.Widget, text: str, delay_ms: int = 500, wraplength: int = 420):
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self.wraplength = wraplength
        self._after: str | None = None
        self._window: tk.Toplevel | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None) -> None:
        self._cancel()
        self._after = self.widget.after(self.delay_ms, self._show)

    def _cancel(self) -> None:
        if self._after:
            self.widget.after_cancel(self._after)
            self._after = None

    def _show(self) -> None:
        self._after = None
        if self._window or not self.widget.winfo_viewable():
            return
        x = self.widget.winfo_pointerx() + 14
        y = self.widget.winfo_pointery() + 18
        self._window = window = tk.Toplevel(self.widget)
        window.wm_overrideredirect(True)  # no title bar or border from the window manager
        window.wm_attributes("-topmost", True)
        tk.Label(window, text=self.text, justify="left", wraplength=self.wraplength,
                 background="#ffffe8", foreground="#222222", relief="solid", borderwidth=1,
                 padx=8, pady=5, font=("Segoe UI", 9)).pack()
        window.update_idletasks()
        # keep it on screen
        x = min(x, window.winfo_screenwidth() - window.winfo_reqwidth() - 4)
        y = min(y, window.winfo_screenheight() - window.winfo_reqheight() - 4)
        window.wm_geometry(f"+{x}+{y}")

    def _hide(self, _event=None) -> None:
        self._cancel()
        if self._window:
            self._window.destroy()
            self._window = None
