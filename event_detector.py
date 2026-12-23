"""
Event detector for MultiRBX.

Reads text in a set area of your Roblox instances with OCR (same capture + OCR engine as the disconnect
detector; the area can be set on the disconnect detector's capture too). When the keywords of a record show up
it posts to a Discord webhook and pings the role(s) from that record. Optional BRIEF FOCUS: every N seconds the
chosen instances are focused for a moment and the cursor hovers over the read area, so it keeps loading in.
Records look like:

    Event Name | custom column 1 | custom column 2 | ... | Role ID | Keyword

Role IDs can be typed in the record or named in role_id.txt (edited inside the app).
Needs the same packages as vision.py (opencv-python numpy pillow + an OCR engine) and requests.
"""
import os
import re
import threading
import time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import requests

import vision
from vision import (CAP_MODES, COORD, DEPS_ERR, DEPS_OK, HotkeyListener, abort_pressed, capture, client_size,
                    find_hwnd, focus_begin, focus_end, hotkey_from_event, instance_key, is_blank, kernel32,
                    move_in_focus, ocr_acquire, ocr_release, parse_hotkey)

if DEPS_OK:
    cv2, np = vision.cv2, vision.np

WEBHOOK_RE = re.compile(r"^https://(ptb\.|canary\.)?(discord|discordapp)\.com/api/(v\d+/)?webhooks/\d+/[A-Za-z0-9_\-]+/?(\?.*)?$")
ROLE_TEMPLATE = (
    "# role_id.txt - one role per line:   Name = role ID\n"
    "# Then type the Name (or the ID itself) in the Role ID column of a record.\n"
    "# In the Role ID column, u:123456789012345678 pings a user instead of a role.\n"
    "# Example:\n"
    "# Boss = 123456789012345678\n")


# ---------------------------------------------------------------- pure helpers (unit-testable)
def norm(text):
    return re.sub(r"\s+", " ", text.lower()).strip()


def keyword_groups(expr):
    """'boss & spawned | dragon' -> [['boss', 'spawned'], ['dragon']]
    | (or a comma) separates alternatives, & means all of these words must appear together."""
    groups = []
    for alt in re.split(r"[|,]", norm(expr or "")):
        terms = [t.strip() for t in alt.split("&") if t.strip()]
        if terms:
            groups.append(terms)
    return groups


def event_matches(text, kw):
    """text: normalised OCR text; kw: the keyword expression of the record."""
    return any(all(t in text for t in g) for g in keyword_groups(kw))


def parse_ids(text):
    return list(dict.fromkeys(re.findall(r"\d{15,21}", text or "")))


def parse_role_file(text):
    """role_id.txt -> {name (lower case): [ids]}. Lines look like  Boss = 123456789012345678  (# starts a comment)."""
    aliases = {}
    for line in (text or "").splitlines():
        name, eq, rest = line.split("#", 1)[0].partition("=")
        ids = parse_ids(rest)
        if eq and name.strip() and ids:
            aliases[name.strip().lower()] = ids
    return aliases


def resolve_targets(cell, aliases):
    """Role ID cell -> (role ids, user ids, unknown names). Entries are separated by commas or semicolons:
    a number, <@&number>, a Name from role_id.txt, or u:number for a user."""
    roles, users, unknown = [], [], []
    for tok in re.split(r"[,;\n]+", cell or ""):
        tok = tok.strip()
        if not tok:
            continue
        if tok.lower().startswith("u:"):
            users += parse_ids(tok)
        elif re.fullmatch(r"[\d\s<@&>]+", tok):
            roles += parse_ids(tok)
        elif tok.lower() in aliases:
            roles += aliases[tok.lower()]
        else:
            unknown.append(tok)
    return list(dict.fromkeys(roles)), list(dict.fromkeys(users)), unknown


def valid_webhook(url):
    return bool(WEBHOOK_RE.match(url or ""))


def build_message(ev, label):
    pings = [f"<@&{r}>" for r in ev["roles"]] + [f"<@{u}>" for u in ev["users"]]
    msg = (" ".join(pings) + " " if pings else "") + f"**{ev['name']}** detected on `{label}`"
    extra = [f"{h}: {v}" for h, v in ev.get("custom", []) if v]
    return msg + ("\n" + " | ".join(extra) if extra else "")


def send_webhook(url, content, roles, users):
    # allowed_mentions lists exactly who may be pinged, so nothing else in the text can ping anyone
    payload = {"content": content[:1900], "username": "MultiRBX Event Detector",
               "allowed_mentions": {"parse": [], "roles": roles, "users": users}}
    for _ in range(2):
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code == 429:
            try:
                wait = float(r.json().get("retry_after", 1))
            except Exception:
                wait = 1.0
            time.sleep(min(wait, 10))
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"Discord answered HTTP {r.status_code}")
        return
    raise RuntimeError("Discord rate-limited the webhook")


def crop_rel(frame, region):
    if not region:
        return frame
    fh, fw = frame.shape[:2]
    crop = frame[int(region[1] * fh):int(region[3] * fh), int(region[0] * fw):int(region[2] * fw)]
    return crop if crop.size else frame


def migrate_old(old):
    """The earlier Event detector saved 'events' (roles + users columns). Fold those into one Role ID cell."""
    rows = old.get("rows") or []
    if not rows or not isinstance(rows[0].get("kw", ""), str):
        return {}
    out = []
    for r in rows:
        users = ", ".join("u:" + u for u in parse_ids(r.get("users", "")))
        out.append({"name": r.get("name", ""), "custom": list(r.get("custom", [])),
                    "role": ", ".join(x for x in ((r.get("roles") or "").strip(), users) if x), "kw": r.get("kw", "")})
    return {"custom": list(old.get("custom", [])), "rows": out, "interval": old.get("interval", "10"),
            "cooldown": old.get("cooldown", "120"), "region": old.get("region")}


# ---------------------------------------------------------------- widgets
class ScrollFrame(ttk.Frame):
    def __init__(self, parent, height=170):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, height=height, highlightthickness=0)
        xs = ttk.Scrollbar(self, orient="horizontal", command=self.canvas.xview)
        ys = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=xs.set, yscrollcommand=ys.set)
        self.inner = ttk.Frame(self.canvas)
        self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        xs.pack(side="bottom", fill="x")
        ys.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)


class AreaPicker(tk.Toplevel):
    """Snap an instance, then drag a box over the part of its window the OCR should read."""
    VIEW_W, VIEW_H = 720, 420

    def __init__(self, parent, app, cap_mode, current, on_done):
        super().__init__(parent)
        self.title("Set OCR area - snap an instance, then drag a box over the text to read")
        self.transient(parent.winfo_toplevel())
        self.app, self.cap_mode, self.on_done = app, cap_mode, on_done
        self.rel = tuple(current) if current else None
        self.photo, self.dw, self.dh, self._p0 = None, self.VIEW_W, self.VIEW_H, None
        top = ttk.Frame(self)
        top.pack(fill="x", padx=6, pady=6)
        self.inst_var = tk.StringVar()
        self.inst_box = ttk.Combobox(top, textvariable=self.inst_var, width=28, state="readonly",
                                     postcommand=self._refresh)
        self.inst_box.pack(side="left")
        ttk.Button(top, text="Snap instance", command=self.capture_now).pack(side="left", padx=6)
        self.canvas = tk.Canvas(self, width=self.VIEW_W, height=self.VIEW_H, bg="#202020", highlightthickness=0)
        self.canvas.pack(padx=6)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Button(bar, text="Use this area", command=self.accept).pack(side="left")
        ttk.Button(bar, text="Clear (whole window)", command=self.clear).pack(side="left", padx=6)
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="left")
        ttk.Label(self, foreground="gray", text="The area is saved as a proportion of the window, so it fits "
                  "every instance. The instance you snapped is remembered too.").pack(anchor="w", padx=6, pady=(0, 6))
        self._refresh()
        if self.inst_var.get():
            self.capture_now()

    def _pid(self):
        sel = self.inst_var.get()
        return int(sel.split(" ")[0]) if sel[:1].isdigit() else None

    def _refresh(self):
        items = [f"{pid} - {label}" for pid, label in self.app.list_instances()]
        self.inst_box["values"] = items
        if self.inst_var.get() not in items:
            self.inst_var.set(items[0] if items else "")

    def capture_now(self):
        pid = self._pid()
        if pid is None:
            messagebox.showinfo("Set OCR area", "Open a Roblox instance first.", parent=self)
            return
        try:
            hwnd = find_hwnd(pid)
            if not hwnd:
                raise RuntimeError("Couldn't find that instance's window.")
            frame = capture(hwnd, self.cap_mode)
        except Exception as e:
            messagebox.showerror("Set OCR area", str(e), parent=self)
            return
        fh, fw = frame.shape[:2]
        scale = min(self.VIEW_W / fw, self.VIEW_H / fh)
        self.dw, self.dh = max(1, int(fw * scale)), max(1, int(fh * scale))
        self.photo = vision.ImageTk.PhotoImage(vision.Image.fromarray(frame[:, :, ::-1]).resize((self.dw, self.dh)))
        self.canvas.config(width=self.dw, height=self.dh)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        self._draw()
        if is_blank(frame):
            messagebox.showwarning("Set OCR area", "The picture is black. Try the 'Screen' capture mode and "
                                   "make sure the window isn't minimized.", parent=self)

    def _draw(self):
        self.canvas.delete("sel")
        if self.rel:
            x0, y0, x1, y1 = self.rel
            self.canvas.create_rectangle(x0 * self.dw, y0 * self.dh, x1 * self.dw, y1 * self.dh,
                                         outline="#00ff66", width=2, tags="sel")

    def _press(self, e):
        self._p0 = (e.x, e.y)

    def _drag(self, e):
        if self._p0:
            self.canvas.delete("sel")
            self.canvas.create_rectangle(*self._p0, e.x, e.y, outline="#00ff66", width=2, tags="sel")

    def _release(self, e):
        if not self._p0:
            return
        x0, x1 = sorted((min(max(self._p0[0], 0), self.dw), min(max(e.x, 0), self.dw)))
        y0, y1 = sorted((min(max(self._p0[1], 0), self.dh), min(max(e.y, 0), self.dh)))
        self._p0 = None
        if x1 - x0 >= 8 and y1 - y0 >= 8:
            self.rel = (x0 / self.dw, y0 / self.dh, x1 / self.dw, y1 / self.dh)
        self._draw()

    def accept(self):
        if not self.rel:
            messagebox.showinfo("Set OCR area", "Drag a box over the area first (or press Clear).", parent=self)
            return
        pid = self._pid()
        label = dict(self.app.list_instances()).get(pid)
        self.on_done(self.rel, instance_key(pid, label) if pid is not None else None)
        self.destroy()

    def clear(self):
        self.on_done(None, None)
        self.destroy()


class InstancePicker(tk.Toplevel):
    """Choose which instances the brief focus visits."""

    def __init__(self, parent, app, chosen, on_done):
        super().__init__(parent)
        self.title("Brief focus - choose instances")
        self.transient(parent.winfo_toplevel())
        self.on_done = on_done
        running = {instance_key(pid, label) for pid, label in app.list_instances()}
        self.keys = list(dict.fromkeys(sorted(running) + [k for k in chosen]))
        self.box = tk.Listbox(self, height=10, width=52, selectmode="extended", exportselection=False)
        self.box.pack(padx=8, pady=8)
        for i, k in enumerate(self.keys):
            desc = app.describe(k)
            self.box.insert("end", k + (f"   ({desc})" if desc else "") + ("" if k in running else "   - not running"))
            if k in chosen:
                self.box.selection_set(i)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(bar, text="Select all", command=lambda: self.box.selection_set(0, "end")).pack(side="left")
        ttk.Button(bar, text="Clear", command=lambda: self.box.selection_clear(0, "end")).pack(side="left", padx=6)
        ttk.Button(bar, text="Save", command=self.save).pack(side="right")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="right", padx=6)

    def save(self):
        self.on_done([self.keys[i] for i in self.box.curselection() if i < len(self.keys)])
        self.destroy()


# ---------------------------------------------------------------- the tab
class EventTab(ttk.Frame):
    def __init__(self, parent, app, data_dir):
        super().__init__(parent)
        self.app = app
        self.dir = os.path.join(data_dir, "event_detector")
        os.makedirs(self.dir, exist_ok=True)
        self.role_path = os.path.join(self.dir, "role_id.txt")
        self.dead = False
        self.stop = threading.Event()
        self.thread = None
        self._save_job = None
        self._ocr_released = False
        self.cur_row = None
        self.ocr = ocr_acquire()
        if not DEPS_OK:
            ttk.Label(self, padding=16, justify="left", text=(
                "Missing packages: " + DEPS_ERR + "\n\nInstall them, then restart:\n"
                "    python -m pip install opencv-python numpy pillow rapidocr-onnxruntime")).pack(anchor="w")
            return
        data = app.cfg.get("event_detector")
        if data is None:                                     # first run: carry over the earlier version's records
            data = migrate_old(app.cfg.get("events") or {})
        self.custom_cols = list(data.get("custom", []))
        self.rows = [self._new_row(r) for r in (data.get("rows") or [{}])]
        shared = app.cfg.get("event_area")                   # set from the disconnect detector's capture, or here
        area = shared if shared is not None else {"region": data.get("region"), "key": data.get("area_key")}
        self.region = tuple(area["region"]) if area.get("region") else None
        self.area_key = area.get("key")
        self.bf_keys = list(data.get("bf_keys", []))
        self._build(data)
        self._render_grid()
        self._load_role_file()
        self._update_area_label()
        self.hk = HotkeyListener(lambda _hid: self.after(0, self._toggle_watch), self.log)
        self.hk.start(self._hotkey_specs())

    # ---- records
    def _new_row(self, data=None):
        data = data or {}
        row = {"name": tk.StringVar(value=data.get("name", "")),
               "custom": [tk.StringVar(value=v) for v in data.get("custom", [])],
               "role": tk.StringVar(value=data.get("role", "")),
               "kw": tk.StringVar(value=data.get("kw", ""))}
        while len(row["custom"]) < len(self.custom_cols):
            row["custom"].append(tk.StringVar())
        row["custom"] = row["custom"][:len(self.custom_cols)]
        for v in [row["name"], row["role"], row["kw"]] + row["custom"]:
            v.trace_add("write", self._dirty)
        return row

    @staticmethod
    def _row_has_data(row):
        return any(v.get().strip() for v in [row["name"], row["role"], row["kw"]] + row["custom"])

    def add_row(self):
        row = self._new_row()
        self.rows.append(row)
        self.cur_row = row
        self._render_grid()
        self._dirty()

    def remove_row(self):
        """Removes the record you last clicked in (or the last one)."""
        row = self.cur_row if self.cur_row in self.rows else (self.rows[-1] if self.rows else None)
        if row is None:
            messagebox.showinfo("Event detector", "There are no records to remove.")
            return
        name = row["name"].get().strip() or "this record"
        if self._row_has_data(row) and not messagebox.askyesno("Event detector", f"Remove '{name}'?"):
            return
        self.rows.remove(row)
        self.cur_row = None
        self._render_grid()
        self._dirty()

    def add_col(self):
        name = (simpledialog.askstring("Add column", "Name for the new column (for example Zone, Level, Notes):",
                                       parent=self) or "").strip()
        if not name:
            return
        if name.lower() in (c.lower() for c in self.custom_cols):
            messagebox.showinfo("Event detector", f"There is already a column called '{name}'.")
            return
        self.custom_cols.append(name)
        for row in self.rows:
            v = tk.StringVar()
            v.trace_add("write", self._dirty)
            row["custom"].append(v)
        self._render_grid()
        self._dirty()

    def remove_col(self):
        if not self.custom_cols:
            messagebox.showinfo("Event detector", "There are no custom columns to remove.")
            return
        name = simpledialog.askstring("Remove column", "Name of the custom column to remove:",
                                      initialvalue=self.custom_cols[-1], parent=self)
        if name is None:
            return
        matches = [i for i, c in enumerate(self.custom_cols) if c.lower() == name.strip().lower()]
        if not matches:
            messagebox.showinfo("Event detector", f"There is no custom column called '{name.strip()}'.")
            return
        i = matches[-1]
        if any(r["custom"][i].get().strip() for r in self.rows) and not messagebox.askyesno(
                "Event detector", f"Remove the column '{self.custom_cols[i]}' and everything typed in it?"):
            return
        self.custom_cols.pop(i)
        for row in self.rows:
            row["custom"].pop(i)
        self._render_grid()
        self._dirty()

    # ---- layout
    def _build(self, data):
        top = ttk.Frame(self)
        top.pack(fill="x", pady=4)
        ttk.Label(top, text="Discord webhook URL").pack(side="left", padx=4)
        url = ""
        if self.app.cfg.get("event_webhook"):
            try:
                url = self.app.unprotect_text(self.app.cfg["event_webhook"])
            except Exception:
                url = ""
        self.url_var = tk.StringVar(value=url)
        self.url_entry = ttk.Entry(top, textvariable=self.url_var, width=52, show="\u2022")
        self.url_entry.pack(side="left")
        self.show_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="show", variable=self.show_var,
                        command=lambda: self.url_entry.config(show="" if self.show_var.get() else "\u2022")
                        ).pack(side="left", padx=4)
        ttk.Button(top, text="Test webhook", command=self.test_webhook).pack(side="left", padx=4)

        ttk.Label(self, foreground="gray", justify="left", text=(
            "Each record: Event Name | your custom columns | Role ID | Keyword.   Keyword: | or comma = alternatives, "
            "& = all words must appear (boss & spawned).\nRole ID: a Discord role ID, a Name from role_id.txt below, "
            "or u:ID for a user - several separated by commas. Custom column values are added to the message."
            )).pack(anchor="w", padx=4)

        self.grid_box = ScrollFrame(self)
        self.grid_box.pack(fill="both", expand=True, pady=3)

        bar = ttk.Frame(self)
        bar.pack(fill="x")
        for text, cmd in [("Add record", self.add_row), ("Remove record", self.remove_row),
                          ("Add column", self.add_col), ("Remove column", self.remove_col)]:
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=4)
        ttk.Label(bar, foreground="gray", text="(Remove record removes the one you last clicked in)").pack(side="left", padx=6)

        rf = ttk.LabelFrame(self, text="role_id.txt  (type here - it is saved to the file automatically)")
        rf.pack(fill="x", padx=4, pady=3)
        self.role_text = tk.Text(rf, height=4, wrap="none")
        self.role_text.pack(side="left", fill="x", expand=True, padx=4, pady=4)
        self.role_text.bind("<KeyRelease>", self._dirty)
        rb = ttk.Frame(rf)
        rb.pack(side="left", padx=4)
        ttk.Button(rb, text="Open file", command=self.open_role_file).pack(fill="x", pady=1)
        ttk.Button(rb, text="Reload from file", command=self._load_role_file).pack(fill="x", pady=1)

        self.int_var = tk.StringVar(value=data.get("interval", "10"))
        self.cd_var = tk.StringVar(value=data.get("cooldown", "120"))
        self.share_var = tk.BooleanVar(value=data.get("share", True))
        self.gone_var = tk.BooleanVar(value=data.get("need_gone", True))
        self.only_var = tk.BooleanVar(value=data.get("only_snapped", False))
        self.cap_var = tk.StringVar(value=data.get("cap", next(iter(CAP_MODES))))
        if self.cap_var.get() not in CAP_MODES:
            self.cap_var.set(next(iter(CAP_MODES)))
        self.hk_var = tk.StringVar(value=data.get("hotkey", "F3"))
        for v in (self.url_var, self.int_var, self.cd_var, self.share_var, self.gone_var, self.only_var,
                  self.cap_var, self.hk_var):
            v.trace_add("write", self._dirty)

        o1 = ttk.Frame(self)
        o1.pack(fill="x", pady=2)
        ttk.Label(o1, text="Check every (s)").pack(side="left", padx=(6, 2))
        ttk.Entry(o1, textvariable=self.int_var, width=5).pack(side="left")
        ttk.Label(o1, text="Same event counts again after (s)").pack(side="left", padx=(12, 2))
        ttk.Entry(o1, textvariable=self.cd_var, width=6).pack(side="left")
        ttk.Checkbutton(o1, text="Shared by all instances", variable=self.share_var).pack(side="left", padx=8)
        ttk.Checkbutton(o1, text="Text must disappear first", variable=self.gone_var).pack(side="left")

        o2 = ttk.Frame(self)
        o2.pack(fill="x", pady=2)
        ttk.Button(o2, text="Set area...", command=self.set_area).pack(side="left", padx=(6, 4))
        ttk.Checkbutton(o2, text="Only scan the instance the area was set on", variable=self.only_var).pack(side="left")
        ttk.Combobox(o2, textvariable=self.cap_var, values=list(CAP_MODES), width=30, state="readonly").pack(side="left", padx=8)
        self.area_lbl = ttk.Label(self, foreground="gray")
        self.area_lbl.pack(anchor="w", padx=6)

        self.desc_var = tk.BooleanVar(value=data.get("use_desc", False))
        self.desc_var.trace_add("write", self._dirty)
        o5 = ttk.Frame(self)
        o5.pack(fill="x", pady=2)
        ttk.Checkbutton(o5, text="First custom column uses the instance's description (the column keeps its name)",
                        variable=self.desc_var, command=self._render_grid).pack(side="left", padx=(6, 0))

        self.bf_var = tk.BooleanVar(value=data.get("bf_on", False))
        self.bf_int_var = tk.StringVar(value=data.get("bf_every", "60"))
        self.bf_hover_var = tk.StringVar(value=data.get("bf_hover", "1.5"))
        for v in (self.bf_var, self.bf_int_var, self.bf_hover_var):
            v.trace_add("write", self._dirty)
        o4 = ttk.Frame(self)
        o4.pack(fill="x", pady=2)
        ttk.Checkbutton(o4, text="Brief focus", variable=self.bf_var).pack(side="left", padx=(6, 8))
        ttk.Label(o4, text="every (s)").pack(side="left", padx=(0, 2))
        ttk.Entry(o4, textvariable=self.bf_int_var, width=6).pack(side="left")
        ttk.Label(o4, text="hover for (s)").pack(side="left", padx=(10, 2))
        ttk.Entry(o4, textvariable=self.bf_hover_var, width=5).pack(side="left")
        ttk.Button(o4, text="Choose instances...", command=self.choose_focus_instances).pack(side="left", padx=8)
        ttk.Button(o4, text="Test now", command=self.test_brief_focus).pack(side="left")
        self.bf_lbl = ttk.Label(self, foreground="gray")
        self.bf_lbl.pack(anchor="w", padx=6)
        self._update_bf_label()

        o3 = ttk.Frame(self)
        o3.pack(fill="x", pady=3)
        ttk.Button(o3, text="Start watching", command=self.start_watch).pack(side="left", padx=4)
        ttk.Button(o3, text="Stop", command=self.stop_watch).pack(side="left")
        ttk.Button(o3, text="Scan once (no pings)", command=self.scan_once).pack(side="left", padx=8)
        ttk.Label(o3, text="Hotkey start / stop").pack(side="left", padx=(12, 2))
        box = ttk.Entry(o3, textvariable=self.hk_var, width=12, state="readonly")
        box.pack(side="left")
        box.bind("<KeyPress>", self._capture_key)

        self.log_box = tk.Text(self, height=5, state="disabled", wrap="word")
        self.log_box.pack(fill="both", expand=True, pady=3)
        ttk.Label(self, foreground="gray", text="Record changes apply the next time you press Start watching. "
                  "Scan once shows what the OCR reads - use it to pick keywords.").pack(anchor="w", padx=4)

    def _render_grid(self):
        inner = self.grid_box.inner
        for w in inner.winfo_children():
            w.destroy()
        n = len(self.custom_cols)
        heads = ["Event Name"] + self.custom_cols + ["Role ID", "Keyword", ""]
        for c, h in enumerate(heads):
            ttk.Label(inner, text=h, font=("TkDefaultFont", 9, "bold")).grid(row=0, column=c, padx=2, sticky="w")

        def entry(row, var, r, c, width):
            e = ttk.Entry(inner, textvariable=var, width=width)
            e.grid(row=r, column=c, padx=2, pady=1)
            e.bind("<FocusIn>", lambda ev, rw=row: setattr(self, "cur_row", rw))
            return e

        for r, row in enumerate(self.rows, start=1):
            entry(row, row["name"], r, 0, 16)
            for i, v in enumerate(row["custom"]):
                e = entry(row, v, r, 1 + i, 14)
                if i == 0 and self.desc_var.get():           # filled from the instance description instead
                    e.config(state="disabled")
            entry(row, row["role"], r, 1 + n, 22)
            entry(row, row["kw"], r, 2 + n, 28)
            ttk.Button(inner, text="\u2715", width=3,
                       command=lambda rw=row: self._remove_this(rw)).grid(row=r, column=3 + n, padx=2)

    def _remove_this(self, row):
        self.cur_row = row
        self.remove_row()

    # ---- saving
    def _dirty(self, *_):
        if self.dead:
            return
        try:
            if self._save_job:
                self.after_cancel(self._save_job)
            self._save_job = self.after(800, self._save)
        except tk.TclError:
            pass

    def _save(self):
        if not DEPS_OK or not hasattr(self, "rows"):
            return
        cfg = self.app.cfg
        cfg["event_detector"] = {
            "custom": list(self.custom_cols),
            "rows": [{"name": r["name"].get(), "custom": [v.get() for v in r["custom"]],
                      "role": r["role"].get(), "kw": r["kw"].get()} for r in self.rows],
            "interval": self.int_var.get(), "cooldown": self.cd_var.get(), "share": bool(self.share_var.get()),
            "need_gone": bool(self.gone_var.get()), "only_snapped": bool(self.only_var.get()),
            "cap": self.cap_var.get(), "hotkey": self.hk_var.get(),
            "region": list(self.region) if self.region else None, "area_key": self.area_key,
            "bf_on": bool(self.bf_var.get()), "bf_every": self.bf_int_var.get(), "bf_hover": self.bf_hover_var.get(),
            "bf_keys": list(self.bf_keys), "use_desc": bool(self.desc_var.get()),
        }
        cfg["event_area"] = {"region": list(self.region) if self.region else None, "key": self.area_key}
        url = self.url_var.get().strip()
        if url:
            try:
                cfg["event_webhook"] = self.app.protect_text(url)
            except Exception:
                pass
        else:
            cfg.pop("event_webhook", None)
        self._write_role_file()
        self.app.save()

    # ---- role_id.txt
    def _load_role_file(self):
        if not os.path.exists(self.role_path):
            with open(self.role_path, "w", encoding="utf-8") as f:
                f.write(ROLE_TEMPLATE)
        with open(self.role_path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        self.role_text.delete("1.0", "end")
        self.role_text.insert("1.0", text)

    def _write_role_file(self):
        try:
            with open(self.role_path, "w", encoding="utf-8") as f:
                f.write(self.role_text.get("1.0", "end-1c"))
        except (OSError, tk.TclError):
            pass

    def open_role_file(self):
        self._write_role_file()
        try:
            os.startfile(self.role_path)
        except OSError as e:
            messagebox.showerror("Event detector", f"Couldn't open the file: {e}")

    # ---- OCR area
    def set_area(self):
        AreaPicker(self, self.app, CAP_MODES[self.cap_var.get()], self.region, self._area_chosen)

    def _area_chosen(self, rel, key):
        self.region = tuple(rel) if rel else None
        self.area_key = key if rel else None
        self._update_area_label()
        self._dirty()

    def apply_area(self, rel, key):
        """Called when the area is set from the disconnect detector's capture."""
        self._area_chosen(rel, key)
        self.log("Read area updated from the disconnect detector's capture.")

    def _update_area_label(self):
        r = self.region
        self.area_lbl.config(text=(
            f"OCR reads {r[0] * 100:.0f}-{r[2] * 100:.0f}% across, {r[1] * 100:.0f}-{r[3] * 100:.0f}% down the window"
            f" (set on {self.area_key})." if r else "OCR reads the whole window (press 'Set area...' to narrow it)."))

    # ---- hotkey
    def _hotkey_specs(self):
        text = self.hk_var.get().strip()
        if not text:
            return {}
        parsed = parse_hotkey(text)
        if parsed is None:
            self.log(f"Hotkey '{text}' isn't supported.")
            return {}
        return {1: (parsed[0], parsed[1], text)}

    def _capture_key(self, event):
        action, spec = hotkey_from_event(event)
        if action == "ignore":
            return "break"
        if action == "invalid":
            self.log(f"'{spec}' can't be used as a hotkey.")
            return "break"
        self.hk_var.set(spec if action == "set" else "")
        self.hk.update(self._hotkey_specs())
        return "break"

    def _toggle_watch(self):
        self.bell()
        if self.thread and self.thread.is_alive():
            self.stop_watch()
        else:
            self.start_watch()

    # ---- logging
    def log(self, msg):
        def _add():
            if self.dead:
                return
            try:
                self.log_box.configure(state="normal")
                self.log_box.insert("end", time.strftime("%H:%M:%S ") + msg + "\n")
                self.log_box.see("end")
                self.log_box.configure(state="disabled")
            except tk.TclError:
                pass
        try:
            self.after(0, _add)
        except (tk.TclError, RuntimeError):
            pass

    # ---- watching
    @staticmethod
    def _num(var, default, low=0.0):
        try:
            return max(low, float(var.get()))
        except ValueError:
            return default

    def _snapshot(self):
        aliases = parse_role_file(self.role_text.get("1.0", "end-1c"))
        events, problems = [], []
        for row in self.rows:
            kw = row["kw"].get().strip()
            if not keyword_groups(kw):
                continue
            name = row["name"].get().strip() or kw
            roles, users, unknown = resolve_targets(row["role"].get(), aliases)
            problems += [f"'{name}': '{u}' isn't a role ID or a name in role_id.txt - not pinged" for u in unknown]
            events.append({"name": name, "kw": kw, "roles": roles, "users": users,
                           "custom": [(h, v.get().strip()) for h, v in zip(self.custom_cols, row["custom"])]})
        bf = {"on": bool(self.bf_var.get()), "every": self._num(self.bf_int_var, 60.0, 5.0),
              "hover": self._num(self.bf_hover_var, 1.5, 0.3), "keys": list(self.bf_keys)}
        if bf["on"] and not bf["keys"]:
            problems.append("Brief focus is on but no instances are chosen - press 'Choose instances...'")
        use_desc = bool(self.desc_var.get())
        if use_desc and not self.custom_cols:
            problems.append("'First custom column uses the instance's description' is on, but there are no custom "
                            "columns - press 'Add column'")
        return {"events": events, "problems": problems, "bf": bf, "use_desc": use_desc, "url": self.url_var.get().strip(),
                "interval": self._num(self.int_var, 10.0, 3.0), "cooldown": self._num(self.cd_var, 120.0),
                "share": bool(self.share_var.get()), "need_gone": bool(self.gone_var.get()),
                "only_key": self.area_key if self.only_var.get() else None, "area": self.region,
                "cap": CAP_MODES[self.cap_var.get()]}

    # ---- brief focus
    def _update_bf_label(self):
        self.bf_lbl.config(text="Brief focus visits: " + (", ".join(self.bf_keys) if self.bf_keys else "no instances chosen")
                           + "  (while watching, at the interval above; it focuses each one, hovers the read area, "
                           "then gives your window back)")

    def choose_focus_instances(self):
        InstancePicker(self, self.app, self.bf_keys, self._focus_instances_chosen)

    def _focus_instances_chosen(self, keys):
        self.bf_keys = list(keys)
        self._update_bf_label()
        self._dirty()

    def _brief_focus(self, pid, snap, stop):
        """Focus the instance, hover the middle of the read area for a moment, give focus back. Lowest priority (4)."""
        hwnd = find_hwnd(pid)
        if not hwnd:
            raise RuntimeError("window not found")
        if not COORD.acquire(4, stop):                       # the disconnect detector and both clickers go first
            return False
        try:
            state = focus_begin(hwnd)
            try:
                region = snap["area"] or (0.0, 0.0, 1.0, 1.0)
                w, h = client_size(hwnd)
                if not move_in_focus(hwnd, (region[0] + region[2]) / 2 * w, (region[1] + region[3]) / 2 * h):
                    raise RuntimeError("cursor wouldn't move to the read area")
                end = time.time() + snap["bf"]["hover"]
                while time.time() < end:
                    if abort_pressed():
                        stop.set()
                        break
                    if stop.is_set() or COORD.should_yield(4):
                        break
                    time.sleep(0.1)
            finally:
                focus_end(state, hwnd)
        finally:
            COORD.release()
        return True

    def _focus_pass(self, labels, snap, cache, stop, announce=False):
        done = 0
        for pid, label in labels.items():
            if stop.is_set():
                break
            if instance_key(pid, label) not in snap["bf"]["keys"] or COORD.is_disconnected(pid):
                continue
            try:
                if self._brief_focus(pid, snap, stop):
                    done += 1
                    cache.pop(pid, None)                     # read it fresh now that it has been shown
            except Exception as e:
                self.log(f"[{pid}] {label}: brief focus failed - {e}")
        if announce:
            self.log(f"Brief focus: visited {done} instance(s).")
        return done

    def test_brief_focus(self):
        snap = self._snapshot()
        if not snap["bf"]["keys"]:
            messagebox.showinfo("Event detector", "Press 'Choose instances...' and pick at least one instance first.")
            return
        threading.Thread(target=lambda: self._focus_pass(dict(self.app.list_instances()), snap, {}, threading.Event(),
                                                         announce=True), daemon=True).start()

    def _with_description(self, ev, pid, label, snap):
        """With the option on, the first custom column's value is the description of the instance the event was
        seen on (an instance without a description keeps the typed value)."""
        if snap.get("use_desc") and ev.get("custom"):
            desc = self.app.describe(instance_key(pid, label)).strip()
            if desc:
                return dict(ev, custom=[(ev["custom"][0][0], desc)] + list(ev["custom"][1:]))
        return ev

    def _send(self, url, content, roles, users):
        try:
            send_webhook(url, content, roles, users)
            self.log("Webhook sent.")
        except Exception as e:
            self.log(f"Webhook failed: {e}")

    def test_webhook(self):
        url = self.url_var.get().strip()
        if not valid_webhook(url):
            messagebox.showinfo("Event detector", "That doesn't look like a Discord webhook URL "
                                "(https://discord.com/api/webhooks/...).")
            return
        threading.Thread(target=self._send, args=(url, "MultiRBX event detector: test message (no pings).", [], []),
                         daemon=True).start()

    def start_watch(self):
        if self.thread and self.thread.is_alive():
            self.log("Already watching.")
            return
        snap = self._snapshot()
        for p in snap["problems"]:
            self.log(p)
        if not snap["events"]:
            messagebox.showinfo("Event detector", "Add at least one record with a keyword.")
            return
        if not valid_webhook(snap["url"]):
            messagebox.showinfo("Event detector", "Enter a valid Discord webhook URL first.")
            return
        self._save()
        self.stop.clear()
        self.thread = threading.Thread(target=self._watch_loop, args=(snap, False), daemon=True)
        self.thread.start()
        self.log(f"Watching every {snap['interval']:.0f}s for {len(snap['events'])} record(s).")

    def stop_watch(self):
        self.stop.set()

    def scan_once(self):
        snap = self._snapshot()
        if not snap["events"]:
            messagebox.showinfo("Event detector", "Add at least one record with a keyword.")
            return
        for p in snap["problems"]:
            self.log(p)
        threading.Thread(target=self._watch_loop, args=(snap, True), daemon=True).start()

    def _read(self, frame, pid, area, cache, once):
        small = cv2.resize(frame, (64, 36), interpolation=cv2.INTER_AREA).astype(np.int16)
        prev = cache.get(pid)
        if not once and prev is not None and float(np.abs(small - prev[0]).mean()) < 1.0:
            return prev[1]                         # picture unchanged since the last read - skip the OCR
        crop = crop_rel(frame, area)
        if crop.shape[1] > 1600:
            f = 1600 / crop.shape[1]
            crop = cv2.resize(crop, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        text = norm(" ".join(t for t, _, _ in self.ocr.read(crop)))
        cache[pid] = (small, text)
        return text

    def _watch_loop(self, snap, once):
        if not once:
            try:   # below-normal priority so the games always win
                kernel32.SetThreadPriority(kernel32.GetCurrentThread(), -1)
            except Exception:
                pass
        events = snap["events"]
        cache, active, last_ping, last_err = {}, {}, {}, {}
        bf = snap["bf"] if snap["bf"]["on"] and snap["bf"]["keys"] and not once else None
        next_focus, first_focus = time.time(), True
        while not self.stop.is_set():
            labels = dict(self.app.list_instances())
            if bf and time.time() >= next_focus:
                self._focus_pass(labels, snap, cache, self.stop, announce=first_focus)
                first_focus, next_focus = False, time.time() + bf["every"]
            for pid in [p for p in cache if p not in labels]:
                cache.pop(pid)
            active = {k: v for k, v in active.items() if k[1] in labels}
            if once and not labels:
                self.log("No Roblox instances are running.")
            for pid, label in labels.items():
                if self.stop.is_set():
                    break
                if snap["only_key"] and instance_key(pid, label) != snap["only_key"]:
                    continue
                if COORD.is_disconnected(pid):               # priority 1: nothing to read on a disconnected window
                    continue
                try:
                    frame = capture(find_hwnd(pid), snap["cap"])
                    if is_blank(frame):
                        raise RuntimeError("picture is black - try the 'Screen' capture mode and keep the window open")
                    text = self._read(frame, pid, snap["area"], cache, once)
                    last_err.pop(pid, None)
                    if once:
                        self.log(f"[{pid}] {label} reads: {text[:240] or '(nothing)'}")
                    for i, ev in enumerate(events):
                        hit = event_matches(text, ev["kw"])
                        akey = (i, pid)
                        was = active.get(akey, False)
                        active[akey] = hit
                        if once:
                            if hit:
                                self.log(f"[{pid}] '{ev['name']}' matches - would ping")
                            continue
                        if not hit or (snap["need_gone"] and was):
                            continue
                        tag = i if snap["share"] else akey
                        now = time.time()
                        if tag in last_ping and now - last_ping[tag] < snap["cooldown"]:
                            continue                          # the same event is not counted again yet
                        last_ping[tag] = now
                        self.log(f"EVENT '{ev['name']}' on {label} - sending webhook")
                        self.after(0, lambda n=ev["name"], l=label: self.app.notify_event(n, l))
                        threading.Thread(target=self._send, daemon=True,
                                         args=(snap["url"], build_message(self._with_description(ev, pid, label, snap), label),
                                               ev["roles"], ev["users"])).start()
                except Exception as e:
                    if last_err.get(pid) != str(e):
                        last_err[pid] = str(e)
                        self.log(f"[{pid}] {e}")
            if once:
                return
            self.stop.wait(min(snap["interval"], max(0.5, next_focus - time.time())) if bf else snap["interval"])
        self.log("Event detector stopped.")

    def shutdown(self):
        """Toggle switched off: stop, save, and release the hotkey, pictures and OCR model."""
        self._save()
        self.dead = True
        if getattr(self, "hk", None):
            self.hk.stop()
        self.stop.set()
        if not self._ocr_released:
            self._ocr_released = True
            ocr_release()
