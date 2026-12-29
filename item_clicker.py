"""
Item clicker for MultiRBX.

A library of named SNAPSHOTS, each one:
  1. a picture to look for (captured from an instance),
  2. the spot to click when the picture is seen (inside the picture),
  3. an optional spot to click when the picture is NOT seen.
Snapshots are assigned to instances - an instance can have several, and the same snapshot can be assigned to
more than one instance. Instances are worked in a priority order (the hierarchy). The clicker stays on an
instance - focus it once, click the item again and again (click method 3: focus & hold) - until none of that
instance's snapshots are seen any more, and only then moves on to the next instance in the hierarchy.

Same capture / matching code as the disconnect detector (vision.py).
"""
import os
import re
import threading
import time
import uuid
import tkinter as tk
from collections import Counter
from tkinter import messagebox, simpledialog, ttk

import samples
import ui
import vision
from vision import (CAP_MODES, COORD, DEPS_ERR, DEPS_OK, HotkeyListener, abort_pressed, capture, click_in_focus,
                    find_hwnd, find_template, focus_begin, focus_end, instance_key, is_blank,
                    merge_order, parse_hotkey, template_scale)

if DEPS_OK:
    cv2, np = vision.cv2, vision.np

COLORS = {"match": "#00ff66", "click": "#3399ff", "fallback": "#ff9933"}
SNAP_FIELDS = ("file", "ref_w", "ref_h", "match", "click", "fallback")


TIMING_PRESETS = {   # click every, wait after not-seen, not-seen clicks, max per instance, idle pause
    "Balanced (default)": ("0.35", "0.8", "1", "60", "3"), "Fast clicking": ("0.15", "0.5", "1", "30", "1"),
    "Slow or laggy PC": ("0.8", "2", "1", "90", "6"),
}
MATCH_PRESETS = {"Normal (0.85)": ("0.85", False), "Strict (0.92)": ("0.92", False),
                 "Changing background (shape only, 0.75)": ("0.75", True)}


# ---------------------------------------------------------------- pure helpers (unit-testable)
def new_file_name(name):
    """Unique file name for a snapshot picture (renaming a snapshot never has to touch its file)."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)[:30] + f"_{uuid.uuid4().hex[:8]}.png"


def box_center(box):
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def click_offset(match_box, click_box):
    """Where to click, as a fraction of the matched picture (0..1 across, 0..1 down). Centre if unset."""
    if not click_box:
        return 0.5, 0.5
    cx, cy = box_center(click_box)
    return (cx - match_box[0]) / (match_box[2] - match_box[0]), (cy - match_box[1]) / (match_box[3] - match_box[1])


def click_point(center, tmpl_size, scale, rel):
    """center: where the picture was found in the window; tmpl_size: (w, h) of the saved picture."""
    w, h = tmpl_size[0] * scale, tmpl_size[1] * scale
    return center[0] - w / 2 + rel[0] * w, center[1] - h / 2 + rel[1] * h


def migrate_profiles(data):
    """Older versions kept one setup per instance ('profiles'). Turn each into a named snapshot assigned
    to that instance. Returns True when something was converted."""
    old = data.pop("profiles", None)
    if not old:
        return False
    snaps, assign, enabled = (data.setdefault("snapshots", {}), data.setdefault("assign", {}),
                              data.setdefault("enabled", {}))
    for key, prof in old.items():
        if prof.get("file"):
            snaps.setdefault(key, {f: prof.get(f) for f in SNAP_FIELDS})
            assign.setdefault(key, [key])
            enabled.setdefault(key, prof.get("enabled", True))
    return True


# ---------------------------------------------------------------- picker window
class ItemPicker(tk.Toplevel):
    """Capture one instance, then drag three boxes on the picture:
       green  = the picture to look for,  blue = where to click when it is seen,
       orange = where to click when it is NOT seen."""
    VIEW_W, VIEW_H = 760, 430

    def __init__(self, parent, app, pid, label, cap_mode, profile, on_done):
        super().__init__(parent)
        self.title(f"Item clicker setup - {label}")
        self.transient(parent.winfo_toplevel())
        self.app, self.pid, self.cap_mode, self.on_done = app, pid, cap_mode, on_done
        profile = profile or {}
        self.boxes = {k: (tuple(profile[k]) if profile.get(k) else None) for k in COLORS}
        self.has_template, self.match_dirty = bool(profile.get("file")), False
        self.frame, self.photo, self.dw, self.dh, self._p0 = None, None, self.VIEW_W, self.VIEW_H, None

        top = ttk.Frame(self)
        top.pack(fill="x", padx=6, pady=6)
        ttk.Button(top, text="Capture this instance", command=self.capture_now).pack(side="left")
        self.which = tk.StringVar(value="match")
        for value, text in [("match", "1. Picture to look for (green)"),
                            ("click", "2. Click here when it's seen (blue)"),
                            ("fallback", "3. Click here when it's NOT seen (orange)")]:
            ttk.Radiobutton(top, text=text, variable=self.which, value=value).pack(side="left", padx=8)

        self.canvas = tk.Canvas(self, width=self.VIEW_W, height=self.VIEW_H, bg="#202020", highlightthickness=0)
        self.canvas.pack(padx=6)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Button(bar, text="Save", command=self.save).pack(side="left")
        ttk.Button(bar, text="Clear the selected box", command=self.clear_box).pack(side="left", padx=6)
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="left")
        self.size_text = tk.StringVar()
        ttk.Label(bar, textvariable=self.size_text).pack(side="right")
        ttk.Label(self, foreground="gray", justify="left", text=(
            "Pick a box type above, then drag it on the picture. Box 2 can sit anywhere inside the picture to find "
            "(no box 2 = click its centre).\nBox 3 is optional and is a fixed spot in the window. Everything is saved "
            "as proportions, so it fits this instance at any window size.")).pack(anchor="w", padx=6, pady=(0, 6))
        self.capture_now()

    def capture_now(self):
        try:
            hwnd = find_hwnd(self.pid)
            if not hwnd:
                raise RuntimeError("Couldn't find that instance's window.")
            frame = capture(hwnd, self.cap_mode)
        except Exception as e:
            messagebox.showerror("Item clicker", str(e), parent=self)
            return
        self.frame = frame
        fh, fw = frame.shape[:2]
        self.size_text.set(f"Snapped at {fw}x{fh}")
        scale = min(self.VIEW_W / fw, self.VIEW_H / fh)
        self.dw, self.dh = max(1, int(fw * scale)), max(1, int(fh * scale))
        self.photo = vision.ImageTk.PhotoImage(vision.Image.fromarray(frame[:, :, ::-1]).resize((self.dw, self.dh)))
        self.canvas.config(width=self.dw, height=self.dh)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        self._draw()
        if is_blank(frame):
            messagebox.showwarning("Item clicker", "The picture is black. Try the 'Screen' capture mode and "
                                   "make sure the window isn't minimized.", parent=self)

    def _draw(self):
        self.canvas.delete("box")
        for n, (name, color) in enumerate(COLORS.items(), start=1):
            b = self.boxes[name]
            if b:
                self.canvas.create_rectangle(b[0] * self.dw, b[1] * self.dh, b[2] * self.dw, b[3] * self.dh,
                                             outline=color, width=2, tags="box")
                self.canvas.create_text(b[0] * self.dw + 8, b[1] * self.dh + 8, text=str(n), fill=color,
                                        font=("TkDefaultFont", 11, "bold"), tags="box")

    def _press(self, e):
        self._p0 = (e.x, e.y)

    def _drag(self, e):
        if self._p0:
            self.canvas.delete("drag")
            self.canvas.create_rectangle(*self._p0, e.x, e.y, outline=COLORS[self.which.get()], width=2,
                                         dash=(4, 3), tags="drag")

    def _release(self, e):
        if not self._p0:
            return
        x0, x1 = sorted((min(max(self._p0[0], 0), self.dw), min(max(e.x, 0), self.dw)))
        y0, y1 = sorted((min(max(self._p0[1], 0), self.dh), min(max(e.y, 0), self.dh)))
        self._p0 = None
        self.canvas.delete("drag")
        if x1 - x0 >= 6 and y1 - y0 >= 6:
            which = self.which.get()
            self.boxes[which] = (x0 / self.dw, y0 / self.dh, x1 / self.dw, y1 / self.dh)
            if which == "match":
                self.match_dirty = True
        self._draw()

    def clear_box(self):
        which = self.which.get()
        if which == "match":
            messagebox.showinfo("Item clicker", "The green box is required - drag a new one to replace it.", parent=self)
            return
        self.boxes[which] = None
        self._draw()

    def save(self):
        b = self.boxes
        if not b["match"]:
            messagebox.showinfo("Item clicker", "Drag the green box (the picture to look for) first.", parent=self)
            return
        crop, ref = None, None
        if self.match_dirty or not self.has_template:
            if self.frame is None:
                messagebox.showinfo("Item clicker", "Capture the instance first.", parent=self)
                return
            fh, fw = self.frame.shape[:2]
            x0, y0, x1, y1 = (int(round(b["match"][0] * fw)), int(round(b["match"][1] * fh)),
                              int(round(b["match"][2] * fw)), int(round(b["match"][3] * fh)))
            crop = self.frame[y0:y1, x0:x1].copy()
            if crop.shape[0] < 6 or crop.shape[1] < 6:
                messagebox.showinfo("Item clicker", "The green box is too small.", parent=self)
                return
            ref = (fw, fh)
        self.on_done({"match": list(b["match"]), "click": list(b["click"]) if b["click"] else None,
                      "fallback": list(b["fallback"]) if b["fallback"] else None, "crop": crop, "ref": ref})
        self.destroy()


# ---------------------------------------------------------------- the tab
class ItemTab(ttk.Frame):
    def __init__(self, parent, app, data_dir):
        super().__init__(parent)
        self.app = app
        self.dir = os.path.join(data_dir, "item_clicker")
        os.makedirs(self.dir, exist_ok=True)
        self.stop = threading.Event()
        self.thread = None
        self.dead = False
        self._save_job = self._tick_job = None
        self._rows, self._lib_rows = [], []
        if not DEPS_OK:
            ttk.Label(self, padding=16, justify="left", text=(
                "Missing packages: " + DEPS_ERR + "\n\nInstall them, then restart:\n"
                "    python -m pip install opencv-python numpy pillow")).pack(anchor="w")
            return
        self.data = app.cfg.setdefault("item_clicker", {})
        migrate_profiles(self.data)
        for k in ("order",):
            self.data.setdefault(k, [])
        for k in ("snapshots", "assign", "enabled"):
            self.data.setdefault(k, {})
        self._build(self.data.setdefault("settings", {}))
        self.hk = HotkeyListener(lambda _hid: self.after(0, self._toggle), self.log)
        self.hk.start(self._hotkey_specs())
        self._refresh()
        self._refresh_lib()
        self._tick_job = self.after(5000, self._tick)

    # ---- layout
    def _build(self, st):
        self.cap_var = tk.StringVar(value=st.get("cap", next(iter(CAP_MODES))))
        if self.cap_var.get() not in CAP_MODES:
            self.cap_var.set(next(iter(CAP_MODES)))
        self.thr_var = tk.StringVar(value=st.get("thr", "0.85"))
        self.shape_var = tk.BooleanVar(value=st.get("shape", False))
        self.idle_var = tk.StringVar(value=st.get("idle", "3"))
        self.gap_var = tk.StringVar(value=st.get("gap", "0.35"))
        self.visit_var = tk.StringVar(value=st.get("visit", "60"))
        self.fb_var = tk.StringVar(value=st.get("fb", "1"))
        self.settle_var = tk.StringVar(value=st.get("settle", "0.8"))
        self.hk_var = tk.StringVar(value=self.app.cfg.get("hotkeys", {}).get(   # changed on the Hotkeys page
            "item", self.data.get("hotkey", "F8")))

        side, main = ui.page(self)

        box = ui.card(main, "1. What should be clicked?", "Capture it from a game (select the game in step 2 first), "
                                                          "or start from a sample.")
        self.lib = tk.Listbox(box, height=4, selectmode="extended", exportselection=False, relief="flat", bg=ui.BG)
        self.lib.pack(fill="x")
        ui.toolbar(box, ("Capture new...", self.new_snapshot, True), ("Use a sample...", self.choose_sample))
        ui.toolbar(box, ("Edit...", self.edit_snapshot), ("Rename...", self.rename_snapshot),
                   ("Delete", self.delete_snapshot), ("\u25b2", lambda: self._move_snapshot(-1)),
                   ("\u25bc", lambda: self._move_snapshot(1)))

        box = ui.card(main, "2. In which games?", "Highlight a picture above, select a game, then press Add. "
                                                  "The top game goes first.")
        cols = [("prio", "Order", 45), ("inst", "Game", 100), ("run", "Running", 60),
                ("snaps", "Pictures", 160), ("on", "On", 40), ("desc", "Note", 100)]
        self.tree = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings", height=5, selectmode="browse")
        for cid, text, w in cols:
            self.tree.heading(cid, text=text)
            self.tree.column(cid, width=ui.px(self, w), anchor="w")
        self.tree.pack(fill="x")
        ui.toolbar(box, ("Add picture to game", self.assign_highlighted, True),
                   ("Remove from game", self.unassign_highlighted), ("Test", self.test_match))
        ui.toolbar(box, ("Move up", lambda: self._move(-1)), ("Move down", lambda: self._move(1)),
                   ("On / off", self.toggle_enabled), ("Remove all", self.clear_assignments))

        box = ui.card(main, "3. Run it", "Your mouse is used while it clicks. Pause/Break stops it at once.")
        ui.toolbar(box, ("Start", self.start, True), ("Stop", self.stop_run))
        self.log_box = tk.Text(box, height=6, state="disabled", wrap="word", relief="flat", bg=ui.BG)
        self.log_box.pack(fill="x", pady=(8, 0))

        box = side.section("Basics")
        side.presets(box, "Speed", TIMING_PRESETS, lambda v: [x.set(y) for x, y in zip(
            (self.gap_var, self.settle_var, self.fb_var, self.visit_var, self.idle_var), v)])
        side.presets(box, "Accuracy", MATCH_PRESETS, lambda v: (self.thr_var.set(v[0]), self.shape_var.set(v[1])))

        box = side.section("Fine tuning", opened=False)
        side.entry(box, "Match at least", self.thr_var, 6)
        side.check(box, "Shape only (ignore background)", self.shape_var)
        for label, var in (("Click every (s)", self.gap_var), ("Wait after not-seen click (s)", self.settle_var),
                           ("Not-seen clicks before moving on", self.fb_var),
                           ("Max seconds per game", self.visit_var), ("Pause when idle (s)", self.idle_var)):
            side.entry(box, label, var, 6)
        side.combo(box, "Capture mode", self.cap_var, CAP_MODES)

        for v in (self.cap_var, self.thr_var, self.shape_var, self.idle_var, self.gap_var, self.visit_var,
                  self.fb_var, self.settle_var, self.hk_var):
            v.trace_add("write", self._dirty)

    def choose_sample(self):
        ui.gallery_popup(self, "Sample pictures", samples.gallery_items("item", "disconnect"), "Add this picture",
                         self.use_sample, "These are drawings, not screenshots of your game. If one doesn't match, "
                                          "press Edit and capture your own.")

    def use_sample(self, sample_id):
        name = "Sample " + samples.title_of(sample_id)
        if name not in self.data["snapshots"]:
            fname = new_file_name(name)
            w, h = samples.save(sample_id, os.path.join(self.dir, fname))
            bw, bh = w / samples.NOMINAL_W / 2, h / samples.NOMINAL_H / 2
            self.data["snapshots"][name] = {"file": fname, "ref_w": samples.NOMINAL_W, "ref_h": samples.NOMINAL_H,
                                            "match": [0.5 - bw, 0.5 - bh, 0.5 + bw, 0.5 + bh],
                                            "click": None, "fallback": None, "sample": True}
            self._flush()
        self._refresh_lib()
        self._pick_snapshot(name)
        self.log(f"Added '{name}' to the library - select an instance, then 'Add picture to game'.")

    def _pick_snapshot(self, name):
        self.lib.selection_clear(0, "end")
        if name in self._lib_rows:
            self.lib.selection_set(self._lib_rows.index(name))

    # ---- settings / saving
    def _dirty(self, *_):
        if self.dead:
            return
        try:
            if self._save_job:
                self.after_cancel(self._save_job)
            self._save_job = self.after(800, self._flush)
        except tk.TclError:
            pass

    def _flush(self):
        if not DEPS_OK or not hasattr(self, "data"):
            return
        self.data["settings"] = {"cap": self.cap_var.get(), "thr": self.thr_var.get(), "shape": self.shape_var.get(),
                                 "idle": self.idle_var.get(), "gap": self.gap_var.get(), "visit": self.visit_var.get(),
                                 "fb": self.fb_var.get(), "settle": self.settle_var.get()}
        self.data["hotkey"] = self.hk_var.get()
        self.app.save()

    @staticmethod
    def _num(var, default, low=0.0):
        try:
            return max(low, float(var.get()))
        except ValueError:
            return default

    # ---- instance list
    def _running(self):
        return {instance_key(pid, label): (pid, label) for pid, label in self.app.list_instances()}

    def _refresh(self):
        running = self._running()
        order = merge_order(self.data["order"], running, self.data["assign"])
        if order != self.data["order"]:
            self.data["order"] = order
            self._dirty()
        keep = self._selected_key()
        self._rows = order
        self.tree.delete(*self.tree.get_children())
        for i, key in enumerate(order):
            names = self.data["assign"].get(key, [])
            self.tree.insert("", "end", iid=str(i), values=(
                i + 1, key, "yes" if key in running else "no", ", ".join(names) or "-",
                ("on" if self.data["enabled"].get(key, True) else "off") if names else "-", self.app.describe(key)))
        if keep in order:
            self.tree.selection_set(str(order.index(keep)))

    def _tick(self):
        if self.dead:
            return
        try:
            self._refresh()
            self._tick_job = self.after(5000, self._tick)
        except tk.TclError:
            pass

    def _selected_key(self):
        sel = self.tree.selection()
        if sel and int(sel[0]) < len(self._rows):
            return self._rows[int(sel[0])]
        return None

    def _need_selection(self):
        key = self._selected_key()
        if key is None:
            messagebox.showinfo("Item clicker", "Select an instance in the list first.")
        return key

    def _move(self, delta):
        key = self._selected_key()
        if key is None:
            return
        order = self.data["order"]
        i, j = order.index(key), order.index(key) + delta
        if 0 <= j < len(order):
            order[i], order[j] = order[j], order[i]
            self._dirty()
            self._refresh()
            self.tree.selection_set(str(j))

    def toggle_enabled(self):
        key = self._need_selection()
        if key is None:
            return
        if not self.data["assign"].get(key):
            messagebox.showinfo("Item clicker", "Assign at least one snapshot to this instance first.")
            return
        self.data["enabled"][key] = not self.data["enabled"].get(key, True)
        self._dirty()
        self._refresh()

    def clear_assignments(self):
        key = self._need_selection()
        if key and self.data["assign"].pop(key, None) is not None:
            self._dirty()
            self._refresh()
            self._refresh_lib()

    # ---- snapshot library
    def _refresh_lib(self):
        keep = set(self._highlighted())
        self._lib_rows = list(self.data["snapshots"])
        self.lib.delete(0, "end")
        for n in self._lib_rows:
            used = sum(n in v for v in self.data["assign"].values())
            meta = self.data["snapshots"][n]
            size = (f"    [{meta['ref_w']}x{meta['ref_h']}]"
                    if meta.get("ref_w") and meta.get("ref_h") and not meta.get("sample") else "")
            self.lib.insert("end", f"{n}{size}    (assigned to {used} instance{'s' if used != 1 else ''})")
        for i, n in enumerate(self._lib_rows):
            if n in keep:
                self.lib.selection_set(i)

    def _highlighted(self):
        return [self._lib_rows[i] for i in self.lib.curselection() if i < len(self._lib_rows)]

    def _one_snapshot(self):
        names = self._highlighted()
        if len(names) != 1:
            messagebox.showinfo("Item clicker", "Highlight exactly one snapshot in the library first.")
            return None
        return names[0]

    def _capture_target(self):
        """The running instance selected in the list - snapshots are captured from it."""
        key = self._need_selection()
        if key is None:
            return None, None
        inst = self._running().get(key)
        if not inst:
            messagebox.showinfo("Item clicker", "That instance isn't running - start it first so it can be captured.")
            return None, None
        return key, inst

    def new_snapshot(self):
        key, inst = self._capture_target()
        if key is None:
            return
        name = (simpledialog.askstring("New snapshot", "Name for the snapshot (for example Chest, Boss button):",
                                       parent=self) or "").strip()
        if not name:
            return
        if name in self.data["snapshots"] and not messagebox.askyesno(
                "Item clicker", f"A snapshot called '{name}' already exists. Replace it?"):
            return
        ItemPicker(self, self.app, inst[0], f"{key} - {name}", CAP_MODES[self.cap_var.get()],
                   self._editable(name) if name in self.data["snapshots"] else None, lambda res, n=name, k=key: self._snapshot_saved(n, res, k))

    def edit_snapshot(self):
        name = self._one_snapshot()
        key, inst = self._capture_target() if name else (None, None)
        if name and key:
            ItemPicker(self, self.app, inst[0], f"{key} - {name}", CAP_MODES[self.cap_var.get()],
                       self._editable(name), lambda res, n=name: self._snapshot_saved(n, res, None))

    def _editable(self, name):
        """A sample has no real position on screen, so editing one starts with empty boxes."""
        meta = self.data["snapshots"][name]
        return dict(meta, match=None, click=None) if meta.get("sample") else meta

    def _snapshot_saved(self, name, res, origin):
        meta = self.data["snapshots"].setdefault(name, {})
        if res["crop"] is not None:
            old = meta.get("file")
            fname = new_file_name(name)
            ok, buf = cv2.imencode(".png", res["crop"])
            buf.tofile(os.path.join(self.dir, fname))
            meta["file"], meta["ref_w"], meta["ref_h"] = fname, res["ref"][0], res["ref"][1]
            meta.pop("sample", None)
            if old:
                self._remove_file(old)
        meta["match"], meta["click"], meta["fallback"] = res["match"], res["click"], res["fallback"]
        size = f" (snapped at {meta['ref_w']}x{meta['ref_h']})" if res["crop"] is not None else ""
        self.log(f"Saved snapshot '{name}'{size}.")
        if origin and not self.data["assign"].get(origin):       # first snapshot of an instance: assign it
            self.data["assign"][origin] = [name]
            self.data["enabled"].setdefault(origin, True)
            self.log(f"Assigned '{name}' to {origin}.")
        self._flush()
        self._refresh()
        self._refresh_lib()

    def _remove_file(self, fname):
        try:
            os.remove(os.path.join(self.dir, fname))
        except OSError:
            pass

    def rename_snapshot(self):
        old = self._one_snapshot()
        if not old:
            return
        new = (simpledialog.askstring("Rename snapshot", f"New name for '{old}':", initialvalue=old, parent=self) or "").strip()
        if not new or new == old:
            return
        if new in self.data["snapshots"]:
            messagebox.showinfo("Item clicker", f"There is already a snapshot called '{new}'.")
            return
        self.data["snapshots"] = {(new if n == old else n): m for n, m in self.data["snapshots"].items()}
        for key, names in self.data["assign"].items():
            self.data["assign"][key] = [new if n == old else n for n in names]
        self._dirty()
        self._refresh()
        self._refresh_lib()

    def delete_snapshot(self):
        name = self._one_snapshot()
        if not name or not messagebox.askyesno("Item clicker", f"Delete snapshot '{name}'? It is also removed "
                                               "from every instance it is assigned to."):
            return
        meta = self.data["snapshots"].pop(name, {})
        if meta.get("file"):
            self._remove_file(meta["file"])
        for key in list(self.data["assign"]):
            self.data["assign"][key] = [n for n in self.data["assign"][key] if n != name]
            if not self.data["assign"][key]:
                del self.data["assign"][key]
        self._dirty()
        self._refresh()
        self._refresh_lib()

    def _move_snapshot(self, delta):
        name = self._one_snapshot()
        if not name:
            return
        names = list(self.data["snapshots"])
        i, j = names.index(name), names.index(name) + delta
        if 0 <= j < len(names):
            names[i], names[j] = names[j], names[i]
            self.data["snapshots"] = {n: self.data["snapshots"][n] for n in names}
            self._dirty()
            self._refresh_lib()
            self.lib.selection_set(j)

    def assign_highlighted(self):
        key, names = self._need_selection(), self._highlighted()
        if key is None:
            return
        if not names:
            messagebox.showinfo("Item clicker", "Highlight one or more snapshots in the library first.")
            return
        current = self.data["assign"].setdefault(key, [])
        current.extend(n for n in names if n not in current)
        self.data["enabled"].setdefault(key, True)
        self._dirty()
        self._refresh()
        self._refresh_lib()

    def unassign_highlighted(self):
        key, names = self._need_selection(), self._highlighted()
        if key is None or not names:
            return
        left = [n for n in self.data["assign"].get(key, []) if n not in names]
        if left:
            self.data["assign"][key] = left
        else:
            self.data["assign"].pop(key, None)
        self._dirty()
        self._refresh()
        self._refresh_lib()

    def _runtime_snapshot(self, name, meta):
        img = cv2.imdecode(np.fromfile(os.path.join(self.dir, meta["file"]), np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise RuntimeError(f"snapshot '{name}': the saved picture is missing - save it again.")
        return {"name": name, "tmpl": img, "ref_w": meta.get("ref_w", 0),
                "rel": click_offset(meta["match"], meta.get("click")),
                "fallback": box_center(meta["fallback"]) if meta.get("fallback") else None}

    def _runtime_profiles(self, keys):
        """Instances (in hierarchy order) -> {'key', 'snaps': [runtime snapshots in assignment order]}."""
        profiles, problems, cache = [], [], {}
        for key in keys:
            names = self.data["assign"].get(key) or []
            if not names or not self.data["enabled"].get(key, True):
                continue
            snaps = []
            for n in names:
                meta = self.data["snapshots"].get(n)
                if not meta or not meta.get("file"):
                    problems.append(f"{key}: snapshot '{n}' no longer exists - skipped")
                    continue
                if n not in cache:
                    try:
                        cache[n] = self._runtime_snapshot(n, meta)
                    except Exception as e:
                        problems.append(str(e))
                        continue
                snaps.append(cache[n])
            if snaps:
                profiles.append({"key": key, "snaps": snaps})
        return profiles, problems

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

    def _toggle(self):
        self.bell()
        if self.thread and self.thread.is_alive():
            self.stop_run()
        else:
            self.start()

    # ---- matching + clicking
    def _find(self, frame, snap_rt, thr, shape):
        """One snapshot -> (click point in the window or None, match score)"""
        r = find_template(frame, snap_rt["tmpl"], snap_rt["ref_w"], shape)
        if r is None:
            return None, 0.0
        if r[2] < thr:
            return None, r[2]
        th, tw = snap_rt["tmpl"].shape[:2]
        scale = template_scale(frame.shape[1], snap_rt["ref_w"])
        return click_point((r[0], r[1]), (tw, th), scale, snap_rt["rel"]), r[2]

    def _find_any(self, frame, rp, thr, shape):
        """First of the instance's snapshots (in assignment order) that is seen -> (point, snapshot, score)."""
        best = 0.0
        for s in rp["snaps"]:
            pt, score = self._find(frame, s, thr, shape)
            best = max(best, score)
            if pt is not None:
                return pt, s, score
        return None, None, best

    def test_match(self):
        key = self._need_selection()
        if key is None:
            return
        profiles, problems = self._runtime_profiles([key] if self.data["assign"].get(key) else [])
        inst = self._running().get(key)
        if not profiles:
            messagebox.showinfo("Item clicker", problems[0] if problems else
                                "Assign at least one snapshot to this instance (and leave it enabled).")
            return
        if not inst:
            messagebox.showinfo("Item clicker", "That instance isn't running.")
            return
        rp = profiles[0]
        thr, shape, cap = self._num(self.thr_var, 0.85), self.shape_var.get(), CAP_MODES[self.cap_var.get()]

        def work():
            try:
                frame = capture(find_hwnd(inst[0]), cap)
                if is_blank(frame):
                    raise RuntimeError("picture is black - try the 'Screen' capture mode")
                for s in rp["snaps"]:
                    hit, score = self._find(frame, s, thr, shape)
                    if hit:
                        self.log(f"[{key}] '{s['name']}' FOUND (score {score:.2f}) - would click {hit[0]:.0f},{hit[1]:.0f}")
                    else:
                        extra = "; has a not-seen spot" if s["fallback"] else ""
                        self.log(f"[{key}] '{s['name']}' not found (best {score:.2f}, needs {thr:.2f}){extra}")
            except Exception as e:
                self.log(f"[{key}] test failed: {e}")
        threading.Thread(target=work, daemon=True).start()

    def _snapshot(self):
        profiles, problems = self._runtime_profiles(self.data["order"])
        return {"profiles": profiles, "problems": problems, "cap": CAP_MODES[self.cap_var.get()],
                "thr": self._num(self.thr_var, 0.85), "shape": self.shape_var.get(),
                "idle": self._num(self.idle_var, 3.0, 0.5), "gap": self._num(self.gap_var, 0.35, 0.1),
                "max_visit": self._num(self.visit_var, 60.0, 5.0), "max_fb": int(self._num(self.fb_var, 1.0)),
                "settle": self._num(self.settle_var, 0.8, 0.1)}

    def start(self):
        if self.thread and self.thread.is_alive():
            self.log("Already running.")
            return
        snap = self._snapshot()
        for p in snap["problems"]:
            self.log(p)
        if not snap["profiles"]:
            messagebox.showinfo("Item clicker", "Assign at least one snapshot to an instance first "
                                "(and leave that instance enabled).")
            return
        self._flush()
        self.stop.clear()
        self.thread = threading.Thread(target=self._run, args=(snap,), daemon=True)
        self.thread.start()
        self.log("Started. Order: " + "  >  ".join(p["key"] for p in snap["profiles"]))

    def stop_run(self):
        self.stop.set()

    def _run(self, snap):
        last_err = {}
        while not self.stop.is_set():
            running = self._running()
            did = False
            for rp in snap["profiles"]:                      # hierarchy order, every pass starts at the top
                if self.stop.is_set():
                    break
                inst = running.get(rp["key"])
                if not inst or COORD.is_disconnected(inst[0]):      # priority 1: skip instances that disconnected
                    continue
                try:
                    did = self._visit(inst[0], rp, snap) > 0 or did
                    last_err.pop(rp["key"], None)
                except Exception as e:
                    if last_err.get(rp["key"]) != str(e):
                        last_err[rp["key"]] = str(e)
                        self.log(f"[{rp['key']}] {e}")
            if not did:
                self.stop.wait(snap["idle"])
        self.log("Stopped.")

    @staticmethod
    def _nothing_to_do(hit, rp, snap):
        return hit is None and (not any(s["fallback"] for s in rp["snaps"]) or snap["max_fb"] <= 0)

    def _visit(self, pid, rp, snap):
        """Work one instance until none of its snapshots are seen. Returns how many clicks were made."""
        hwnd = find_hwnd(pid)
        if not hwnd:
            raise RuntimeError("window not found")
        frame = capture(hwnd, snap["cap"])
        if is_blank(frame):
            raise RuntimeError("picture is black - try the 'Screen' capture mode and keep the window open")
        hit, _, _ = self._find_any(frame, rp, snap["thr"], snap["shape"])
        if self._nothing_to_do(hit, rp, snap):
            return 0                                          # nothing to do here - don't even take focus
        if not COORD.acquire(2, self.stop):                   # priority 2: the disconnect detector (1) goes first
            return 0
        try:
            frame = capture(hwnd, snap["cap"])                # the screen may have changed while we waited
            if is_blank(frame):
                raise RuntimeError("picture is black - try the 'Screen' capture mode and keep the window open")
            hit, s, _ = self._find_any(frame, rp, snap["thr"], snap["shape"])
            if self._nothing_to_do(hit, rp, snap):
                return 0
            return self._work(hwnd, rp, snap, frame, hit, s)
        finally:
            COORD.release()

    def _work(self, hwnd, rp, snap, frame, hit, seen):
        fallbacks = [s["fallback"] for s in rp["snaps"] if s["fallback"]]
        state = focus_begin(hwnd)                             # method 3: focus once ...
        by_name, spots, fb_run, fails = Counter(), 0, 0, 0
        why, started = "no detections", time.time()
        try:
            while True:
                if abort_pressed():
                    self.stop.set()
                    why = "aborted with Pause/Break"
                    break
                if self.stop.is_set():
                    why = "stopped"
                    break
                if COORD.should_yield(2):
                    why = "yielded to the disconnect detector"
                    break
                if time.time() - started > snap["max_visit"]:
                    why = f"time limit ({snap['max_visit']:.0f}s)"
                    break
                if hit is not None:                           # ... click what is seen until it is all gone ...
                    if click_in_focus(hwnd, hit[0], hit[1]):
                        by_name[seen["name"]] += 1
                        fb_run = fails = 0
                    else:
                        fails += 1
                    time.sleep(snap["gap"])
                else:                                         # nothing seen: click the not-seen spots in turn
                    if fb_run >= snap["max_fb"]:
                        break
                    fh, fw = frame.shape[:2]
                    spot = fallbacks[fb_run % len(fallbacks)]
                    fb_run += 1
                    if click_in_focus(hwnd, spot[0] * fw, spot[1] * fh):
                        spots += 1
                    else:
                        fails += 1
                    time.sleep(snap["settle"])
                if fails >= 3:
                    why = "cursor wouldn't move to the target"
                    break
                frame = capture(hwnd, snap["cap"])
                if is_blank(frame):
                    why = "picture went black"
                    break
                hit, seen, _ = self._find_any(frame, rp, snap["thr"], snap["shape"])
        finally:
            focus_end(state, hwnd)                            # ... then give focus back
        items = sum(by_name.values())
        detail = " (" + ", ".join(f"{n} x{c}" for n, c in by_name.items()) + ")" if len(by_name) > 1 else ""
        self.log(f"[{rp['key']}] {items} item click(s){detail}, {spots} not-seen click(s) - {why}")
        return items + spots

    def shutdown(self):
        """Toggle switched off: stop, save, release the hotkey."""
        self._flush()
        self.dead = True
        self.stop.set()
        if getattr(self, "hk", None):
            self.hk.stop()
        for job in (self._save_job, self._tick_job):
            if job:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
