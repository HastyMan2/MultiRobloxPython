"""
Shared look and widgets for MultiRBX: theme, the settings sidebar and the picture / template gallery.
Only needs tkinter, so it costs nothing when the detector features are switched off.
"""
import base64
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

BG, PANEL, TEXT, MUTED, LINE = "#f4f5f7", "#ffffff", "#1d2330", "#6b7280", "#d9dce3"
NAV, NAV_TEXT, ACCENT, ACCENT_DARK = "#1d2330", "#d7dbe6", "#2f6fed", "#2558c4"
SIDEBAR_WIDTH = 270


def px(widget, n):
    """Pixels on a 96 DPI screen -> pixels on this screen (Windows display scaling)."""
    return int(round(n * max(1.0, widget.winfo_fpixels("1i") / 96.0)))


def apply_theme(root):
    s = ttk.Style(root)
    s.theme_use("clam")
    root.configure(bg=BG)
    install_wheel(root)
    s.configure(".", background=BG, foreground=TEXT, bordercolor=LINE, lightcolor=BG, darkcolor=BG)
    s.configure("TButton", padding=(10, 4), background=PANEL, lightcolor=PANEL, darkcolor=PANEL)
    s.map("TButton", background=[("active", "#e9ecf3")])
    s.configure("Accent.TButton", background=ACCENT, foreground="white", bordercolor=ACCENT,
                lightcolor=ACCENT, darkcolor=ACCENT)
    s.map("Accent.TButton", background=[("active", ACCENT_DARK)])
    s.configure("TEntry", fieldbackground=PANEL)
    s.configure("TCombobox", fieldbackground=PANEL, background=PANEL)
    s.map("TCombobox", fieldbackground=[("readonly", PANEL), ("disabled", BG)])
    for name in ("Side.TFrame", "Card.TFrame"):
        s.configure(name, background=PANEL)
    for name in ("Side.TLabel", "Side.TCheckbutton", "Side.TRadiobutton"):
        s.configure(name, background=PANEL)
        s.map(name, background=[("active", PANEL)])
    s.configure("Muted.TLabel", foreground=MUTED)
    s.configure("SideMuted.TLabel", foreground=MUTED, background=PANEL)
    s.configure("Title.TLabel", font=("TkDefaultFont", 14, "bold"))
    s.configure("Heading.TLabel", font=("TkDefaultFont", 11, "bold"), background=PANEL)
    s.configure("Section.TButton", anchor="w", font=("TkDefaultFont", 10, "bold"), padding=(8, 6),
                background="#eef0f5", lightcolor="#eef0f5", darkcolor="#eef0f5")
    line = root.tk.call("font", "metrics", "TkDefaultFont", "-linespace")
    s.configure("Treeview", background=PANEL, fieldbackground=PANEL, rowheight=int(line) + px(root, 8))


# ---------------------------------------------------------------- mouse wheel
def _can_scroll(widget, axis):
    try:
        first, last = getattr(widget, axis)()
    except Exception:
        return False
    return first > 0.0 or last < 1.0


def scroll_under_pointer(root, event, sideways=False):
    """Scroll the area the pointer is over: the innermost one that has something to scroll."""
    try:
        widget = root.winfo_containing(event.x_root, event.y_root)
    except (KeyError, tk.TclError):              # the pointer is over a drop-down list, which scrolls itself
        return
    axis = "xview" if sideways else "yview"
    step = -1 if event.delta > 0 else 1
    while widget is not None:
        if isinstance(widget, (tk.Listbox, tk.Text, ttk.Treeview)):
            if not sideways and _can_scroll(widget, axis):
                return                           # these move themselves
        canvas = getattr(widget, "wheel_canvas", None)
        if canvas is not None and _can_scroll(canvas, axis):
            (canvas.xview_scroll if sideways else canvas.yview_scroll)(step, "units")
            return
        widget = getattr(widget, "master", None)


def install_wheel(root):
    root.bind_all("<MouseWheel>", lambda e: scroll_under_pointer(root, e))
    root.bind_all("<Shift-MouseWheel>", lambda e: scroll_under_pointer(root, e, True))
    # otherwise the wheel silently changes a drop-down's value while you're only trying to scroll the page
    for sequence in ("<MouseWheel>", "<Shift-MouseWheel>"):
        root.unbind_class("TCombobox", sequence)


class Scrollable(ttk.Frame):
    """A frame that scrolls up and down with the mouse wheel while the pointer is over it."""

    def __init__(self, parent, style="TFrame", bg=BG, width=None):
        super().__init__(parent, style=style)
        self.canvas = tk.Canvas(self, highlightthickness=0, bg=bg)
        if width:
            self.canvas.configure(width=width)
        bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=bar.set)
        self.inner = ttk.Frame(self.canvas, style=style)
        win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.wheel_canvas = self.canvas

        def fit(_event=None):
            self.canvas.configure(scrollregion=(0, 0, self.inner.winfo_width(), self.inner.winfo_height()))
            if self.inner.winfo_height() <= self.canvas.winfo_height():
                self.canvas.yview_moveto(0)              # everything fits: don't stay scrolled part-way

        def resized(event):
            self.canvas.itemconfigure(win, width=event.width)
            fit()

        self.inner.bind("<Configure>", fit)
        self.canvas.bind("<Configure>", resized)
        bar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)


class Sidebar(Scrollable):
    """The settings column of a page, made of sections that open and close."""

    def __init__(self, parent):
        super().__init__(parent, style="Side.TFrame", bg=PANEL, width=px(parent, SIDEBAR_WIDTH))
        self.wrap = px(parent, SIDEBAR_WIDTH - 40)

    def section(self, title, opened=True):
        head = ttk.Button(self.inner, style="Section.TButton")
        head.pack(fill="x", pady=(2, 0))
        body = ttk.Frame(self.inner, style="Side.TFrame", padding=(10, 6))
        state = {"open": opened}

        def show():
            head.config(text=("\u25be  " if state["open"] else "\u25b8  ") + title)
            if state["open"]:
                body.pack(fill="x", after=head)
            else:
                body.pack_forget()

        def flip():
            state["open"] = not state["open"]
            show()

        head.config(command=flip)
        show()
        return body

    # ---- one setting per row
    def label(self, box, text="", muted=False, **pack):
        w = ttk.Label(box, text=text, style="SideMuted.TLabel" if muted else "Side.TLabel",
                      wraplength=self.wrap, justify="left")
        w.pack(anchor="w", **pack)
        return w

    def entry(self, box, text, var, width=8, **kw):
        row = ttk.Frame(box, style="Side.TFrame")
        row.pack(fill="x", pady=2)
        e = ttk.Entry(row, textvariable=var, width=width, **kw)
        e.pack(side="right")
        ttk.Label(row, text=text, style="Side.TLabel", wraplength=self.wrap - px(box, 9 * width),
                  justify="left").pack(side="left")
        return e

    def wide_entry(self, box, text, var, **kw):
        self.label(box, text, pady=(4, 0))
        e = ttk.Entry(box, textvariable=var, **kw)
        e.pack(fill="x", pady=2)
        return e

    def combo(self, box, text, var, values, **kw):
        if text:
            self.label(box, text, pady=(4, 0))
        c = ttk.Combobox(box, textvariable=var, values=list(values), **{"state": "readonly", **kw})
        c.pack(fill="x", pady=2)
        return c

    def check(self, box, text, var, **kw):
        c = ttk.Checkbutton(box, text=text, variable=var, style="Side.TCheckbutton", **kw)
        c.pack(anchor="w", pady=1)
        return c

    def radio(self, box, text, var, value, **kw):
        r = ttk.Radiobutton(box, text=text, variable=var, value=value, style="Side.TRadiobutton", **kw)
        r.pack(anchor="w", pady=1)
        return r

    def button(self, box, text, command, accent=False):
        b = ttk.Button(box, text=text, command=command, style="Accent.TButton" if accent else "TButton")
        b.pack(fill="x", pady=2)
        return b

    def buttons(self, box, *specs):
        """Buttons side by side: (text, command[, accent])."""
        row = ttk.Frame(box, style="Side.TFrame")
        row.pack(fill="x", pady=2)
        for i, spec in enumerate(specs):
            row.columnconfigure(i, weight=1, uniform="b")
            ttk.Button(row, text=spec[0], command=spec[1],
                       style="Accent.TButton" if len(spec) > 2 and spec[2] else "TButton"
                       ).grid(row=0, column=i, sticky="ew", padx=1)

    def presets(self, box, text, choices, apply):
        """A drop-down of ready-made settings. choices: {name: values}; apply(values) is called on a pick."""
        var = tk.StringVar(value="Choose...")
        c = self.combo(box, text, var, choices)
        c.bind("<<ComboboxSelected>>", lambda e: apply(choices[var.get()]))
        return c


def page(parent):
    """Steps to follow on the left (scrolls if needed), settings on the right. -> (settings sidebar, main)"""
    side = Sidebar(parent)
    side.pack(side="right", fill="y")
    ttk.Separator(parent, orient="vertical").pack(side="right", fill="y")
    main = Scrollable(parent)
    main.pack(side="left", fill="both", expand=True)
    ttk.Label(side.inner, text="Settings", style="Heading.TLabel", padding=(10, 8, 10, 4)).pack(anchor="w")
    return side, main.inner


def card(main, title, hint=""):
    """A white box holding one step."""
    outer = tk.Frame(main, bg=PANEL, highlightthickness=1, highlightbackground=LINE)
    outer.pack(fill="x", padx=12, pady=(0, 10))
    box = ttk.Frame(outer, style="Card.TFrame", padding=12)
    box.pack(fill="both", expand=True)
    ttk.Label(box, text=title, style="Heading.TLabel").pack(anchor="w")
    if hint:
        ttk.Label(box, text=hint, style="SideMuted.TLabel", justify="left",
                  wraplength=px(main, 500)).pack(anchor="w", pady=(2, 6))
    return box


def quick_setup(side, box, app, key, builtin, apply, current):
    """A 'Quick setup' list: the built-in choices plus the user's own, which are kept in the app's settings.
    apply(values) is called on a pick; current() returns the values to save."""
    def mine():
        return app.cfg.get("my_presets", {}).get(key, {})

    def names():
        return list(builtin) + [n for n in mine() if n not in builtin]

    def store(saved):
        app.cfg["my_presets"] = {**app.cfg.get("my_presets", {}), key: saved}
        app.save()
        combo.config(values=names())

    def pick(_event=None):
        values = builtin.get(var.get(), mine().get(var.get()))
        if values is not None:
            apply(values)

    def save_current():
        name = (simpledialog.askstring("Quick setup", "Name for your current settings:") or "").strip()
        if not name:
            return
        if name in builtin:
            messagebox.showinfo("Quick setup", "That name belongs to a built-in setup. Pick another.")
            return
        if name in mine() and not messagebox.askyesno("Quick setup", f"Replace your setup '{name}'?"):
            return
        values = current()
        store({**mine(), name: values if isinstance(values, str) else list(values)})
        var.set(name)

    def delete():
        name = var.get()
        if name not in mine():
            messagebox.showinfo("Quick setup", "Choose one of your own setups in the list first. "
                                               "Built-in ones can't be deleted.")
            return
        if messagebox.askyesno("Quick setup", f"Delete your setup '{name}'?"):
            store({n: v for n, v in mine().items() if n != name})
            var.set("Choose...")

    var = tk.StringVar(value="Choose...")
    combo = side.combo(box, "Quick setup", var, names())
    combo.bind("<<ComboboxSelected>>", pick)
    side.buttons(box, ("Save current...", save_current), ("Delete", delete))
    return {"var": var, "combo": combo, "pick": pick, "save": save_current, "delete": delete, "names": names}


def toolbar(box, *specs):
    """A row of buttons under the thing they act on: (text, command[, accent])."""
    row = ttk.Frame(box, style="Card.TFrame")
    row.pack(fill="x", pady=(6, 0))
    for spec in specs:
        ttk.Button(row, text=spec[0], command=spec[1],
                   style="Accent.TButton" if len(spec) > 2 and spec[2] else "TButton").pack(side="left", padx=(0, 6))
    return row


def collapsible(main, title):
    """A step that stays closed until asked for. -> the box to fill."""
    head = ttk.Button(main, style="Section.TButton")
    head.pack(fill="x", padx=12, pady=(0, 6))
    body = ttk.Frame(main, padding=(12, 0, 12, 10))

    def flip(toggle=True):
        if toggle and body.winfo_manager():
            body.pack_forget()
        elif toggle:
            body.pack(fill="x", after=head)
        head.config(text=("\u25be  " if toggle and body.winfo_manager() else "\u25b8  ") + title)

    head.config(command=flip)
    flip(False)
    return body


def gallery_popup(parent, title, items, use_text, on_use, note=""):
    """A window of cards; closes once one has been used."""
    win = tk.Toplevel(parent)
    win.title(title)
    win.transient(parent.winfo_toplevel())
    win.configure(bg=BG)
    win.geometry(f"{px(parent, 720)}x{px(parent, 520)}")
    gallery = Gallery(win, lambda key: (win.destroy(), on_use(key)), use_text, note=note)
    gallery.pack(fill="both", expand=True, padx=10, pady=6)
    gallery.set_items(items)
    return win


def thumbnail(png, max_w, max_h):
    """PNG bytes -> a tk.PhotoImage that fits inside max_w x max_h."""
    img = tk.PhotoImage(data=base64.b64encode(png))
    w, h = img.width(), img.height()
    ratio = min(1.0, max_w / w, max_h / h)
    if ratio >= 1.0:
        return img
    # Tk only scales by whole numbers: pick zoom/subsample closest to the ratio without going over.
    zoom, sub = max(((z, -int(-z // ratio)) for z in (1, 2, 3, 4)), key=lambda p: p[0] / p[1])
    if zoom > 1:
        img = img.zoom(zoom)
    return img.subsample(sub)


class Gallery(ttk.Frame):
    """Cards to choose from. Click selects, double-click (or the button) uses the card."""
    CARD_W, CARD_H = 200, 96

    def __init__(self, parent, on_use, use_text="Use selected", on_select=None, note=""):
        super().__init__(parent)
        self.on_use, self.on_select = on_use, on_select
        self.items, self.cards, self.photos, self.key, self._cols = [], {}, [], None, 0
        if note:
            lbl = ttk.Label(self, text=note, style="Muted.TLabel", justify="left")
            lbl.pack(anchor="w", fill="x", pady=(4, 2))
            lbl.bind("<Configure>", lambda e: lbl.config(wraplength=e.width))
        bar = ttk.Frame(self)
        bar.pack(side="bottom", fill="x", pady=4)
        self.bar = bar
        ttk.Button(bar, text=use_text, style="Accent.TButton", command=self.use).pack(side="left")
        self.scroll = Scrollable(self)
        self.scroll.pack(fill="both", expand=True)
        self.scroll.canvas.bind("<Configure>", self._reflow, add="+")

    def set_items(self, items):
        """items: [{'key', 'title', 'text', 'png' (bytes, optional)}]"""
        for w in self.scroll.inner.winfo_children():
            w.destroy()
        self.items, self.cards, self.photos = items, {}, []
        width = px(self, self.CARD_W)
        for item in items:
            card = tk.Frame(self.scroll.inner, bg=PANEL, highlightthickness=2, highlightbackground=LINE, cursor="hand2")
            parts = [card]
            holder = tk.Frame(card, bg="#202020" if item.get("png") else "#eef0f5", width=width,
                              height=px(self, self.CARD_H))
            holder.pack(padx=4, pady=(4, 2))
            holder.pack_propagate(False)
            photo = None
            if item.get("png"):
                try:
                    photo = thumbnail(item["png"], width, px(self, self.CARD_H))
                    self.photos.append(photo)
                except tk.TclError:
                    photo = None
            face = tk.Label(holder, image=photo, bg="#202020") if photo else tk.Label(
                holder, text=item.get("icon", "Settings template"), bg="#eef0f5", fg=MUTED,
                font=("TkDefaultFont", 12, "bold"), wraplength=width - 10)
            face.pack(expand=True)
            title = tk.Label(card, text=item["title"], bg=PANEL, fg=TEXT, font=("TkDefaultFont", 10, "bold"),
                             wraplength=width, justify="left", anchor="w")
            title.pack(fill="x", padx=4)
            desc = tk.Label(card, text=item.get("text", ""), bg=PANEL, fg=MUTED, wraplength=width,
                            justify="left", anchor="nw", height=2)
            desc.pack(fill="x", padx=4, pady=(0, 4))
            parts += [holder, face, title, desc]
            for w in parts:
                w.bind("<Button-1>", lambda e, k=item["key"]: self.select(k))
                w.bind("<Double-1>", lambda e, k=item["key"]: (self.select(k), self.use()))
            self.cards[item["key"]] = card
        if self.key not in self.cards:
            self.key = None
        self._paint()
        self._cols = 0
        self._reflow()

    def _reflow(self, event=None):
        width = event.width if event else self.scroll.canvas.winfo_width()
        cols = max(1, width // (px(self, self.CARD_W) + 24)) if width > 1 else 3
        if cols == self._cols:
            return
        self._cols = cols
        for i, card in enumerate(self.cards.values()):
            card.grid(row=i // cols, column=i % cols, padx=4, pady=4, sticky="n")

    def _paint(self):
        for k, card in self.cards.items():
            card.config(highlightbackground=ACCENT if k == self.key else LINE)

    def select(self, key):
        self.key = key
        self._paint()
        if self.on_select:
            self.on_select(key)

    def use(self):
        if self.key is not None:
            self.on_use(self.key)
