"""
Key clicker for MultiRBX.

A library of named SNAPSHOTS, each one a routine:
  1. optionally, a spot in the window where the cursor is placed (without one the cursor is not moved),
  2. the key(s) pressed there,
  3. optionally a left click at the spot a set number of seconds after the key press (needs a spot),
  and how often the routine repeats.
A snapshot can run on a timer, or only when a PICTURE is seen in the instance (optionally inside a chosen area):
then the key is pressed when the picture matches, and again after the repeat time while it is still there.
Snapshots are assigned to instances - an instance can have several, and the same snapshot can be assigned to
more than one instance. Instances are worked in a priority order (the hierarchy), using click method 3 style
focus: the instance is brought forward, the routine runs, then your window and cursor are restored.

Priority between features (see vision.COORD):  1 disconnect detector,  2 item clicker,  3 key clicker.
The key clicker waits for / yields to the item clicker and the disconnect detector, and skips any instance
the disconnect detector has flagged.
"""
import os
import re
import threading
import time
import uuid
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import samples
import ui
import vision
from vision import (CAP_MODES, COORD, DEPS_ERR, DEPS_OK, HotkeyListener, abort_pressed, capture, click_in_focus,
                    client_size, find_hwnd, focus_begin, focus_end, instance_key, is_blank,
                    find_template, merge_order, move_in_focus, parse_hotkey, parse_key_sequence, press_keys_focused,
                    template_scale)

if DEPS_OK:
    cv2, np = vision.cv2, vision.np

LONG_WAIT = 1.5          # delays longer than this give focus back to you while waiting
SPOT_COLOR = "#ff3b3b"
DEFAULT_SNAPSHOT = {"keys": "E", "click": False, "delay": "1.0", "every": "10", "trigger": "timer"}
TRIGGER_TEXT = {"timer": "on a timer", "picture": "when a picture is seen"}


# ready-made routines: id -> (name, description, settings, sample picture or None)
ROUTINES = {
    "jump": ("Jump every 60 s", "Presses Space on a timer.", {"keys": "Space", "every": "60"}, None),
    "use": ("Press E every 10 s", "Presses E on a timer.", {"keys": "E", "every": "10"}, None),
    "slot": ("Slot 1, then click", "Presses 1, clicks your spot 1 s later.",
             {"keys": "1", "click": True, "delay": "1.0", "every": "15"}, None),
    "click": ("Click a spot every 30 s", "Left click only. Set a spot.",
              {"keys": "", "click": True, "delay": "0.2", "every": "30"}, None),
    "prompt": ("Press E on prompt", "Waits for an interact prompt.",
               {"keys": "E", "every": "5", "trigger": "picture"}, "prompt_e"),
}


# ---------------------------------------------------------------- pure helpers
def to_float(value, default, low=0.0):
    try:
        return max(low, float(value))
    except (TypeError, ValueError):
        return default


def spot_pixel(spot, size):
    """spot: proportions (0..1) of the window; size: (width, height) of its client area."""
    return spot[0] * size[0], spot[1] * size[1]


def new_file_name(name):
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)[:30] + f"_{uuid.uuid4().hex[:8]}.png"


def snapshot_summary(name, snap):
    keys = (snap.get("keys") or "").strip() or "(no key)"
    click = f" + left click after {snap.get('delay', '1.0')}s" if snap.get("click") else ""
    if snap.get("trigger") == "picture":
        when = f"when picture seen (again after {snap.get('every', '10')}s)"
        if snap.get("pic_file") and snap.get("pic_ref_w") and snap.get("pic_ref_h") and not snap.get("pic_sample"):
            when += f"  [snapped at {snap['pic_ref_w']}x{snap['pic_ref_h']}]"
        missing = "" if snap.get("pic_file") else "  [no picture yet]"
    else:
        when, missing = f"every {snap.get('every', '10')}s", ""
    if snap.get("spot"):
        where = ""
    elif snap.get("click"):
        where = "  [left click needs a spot]"
    else:
        where = "  [cursor not moved]"
    return f"{name}:  {keys}{click}, {when}{where}{missing}"


def picture_seen(frame, pic, thr, shape):
    """Is the trigger picture in this window picture? -> (seen, score).
    pic: {'tmpl', 'ref_w', 'area'} - the snapshot is rescaled to this window's size, and when an area is set
    (proportions of the window) only that part is searched."""
    fh, fw = frame.shape[:2]
    tmpl = pic["tmpl"]
    s = template_scale(fw, pic["ref_w"])
    if s != 1.0:
        th, tw = tmpl.shape[:2]
        tmpl = cv2.resize(tmpl, (max(1, int(tw * s)), max(1, int(th * s))),
                          interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_LINEAR)
    area = pic.get("area")
    if area:
        crop = frame[int(area[1] * fh):int(area[3] * fh), int(area[0] * fw):int(area[2] * fw)]
        if crop.size:
            frame = crop
    r = find_template(frame, tmpl, 0, shape)          # already scaled, so no further rescaling here
    score = r[2] if r else 0.0
    return score >= thr, score


def migrate_profiles(data):
    """Older versions kept one routine per instance ('profiles'). Turn each into a named snapshot assigned
    to that instance. Returns True when something was converted."""
    old = data.pop("profiles", None)
    if not old:
        return False
    snaps, assign, enabled = (data.setdefault("snapshots", {}), data.setdefault("assign", {}),
                              data.setdefault("enabled", {}))
    for key, prof in old.items():
        snaps.setdefault(key, {f: prof.get(f, DEFAULT_SNAPSHOT.get(f)) for f in ("spot", "keys", "click", "delay", "every", "trigger")})
        assign.setdefault(key, [key])
        enabled.setdefault(key, prof.get("enabled", True))
    return True


def build_routines(order, assign, snapshots, enabled):
    """Instances (in hierarchy order) x their assigned snapshots -> runtime routines + problems to report."""
    out, problems = [], []
    for key in order:
        if not enabled.get(key, True):
            continue
        for name in assign.get(key, []):
            snap = snapshots.get(name)
            if not snap:
                problems.append(f"{key}: snapshot '{name}' no longer exists - skipped")
                continue
            seq = parse_key_sequence(snap.get("keys", ""))
            if seq is None:
                problems.append(f"{key}: snapshot '{name}' has an unknown key in '{snap.get('keys')}' - skipped")
                continue
            click = bool(snap.get("click"))
            if not seq and not click:
                problems.append(f"{key}: snapshot '{name}' has no key and no click - skipped")
                continue
            if click and not snap.get("spot"):
                problems.append(f"{key}: snapshot '{name}' has a left click but no spot to click - skipped")
                continue
            trigger = snap.get("trigger", "timer")
            if trigger == "picture" and not snap.get("pic_file"):
                problems.append(f"{key}: snapshot '{name}' waits for a picture but none is set - skipped")
                continue
            out.append({"key": key, "name": name, "spot": tuple(snap["spot"]) if snap.get("spot") else None, "seq": seq,
                        "keys": snap.get("keys", ""), "click": click, "delay": to_float(snap.get("delay"), 1.0),
                        "every": to_float(snap.get("every"), 10.0, 1.0), "trigger": trigger,
                        "pic_file": snap.get("pic_file"), "pic_ref_w": snap.get("pic_ref_w", 0),
                        "pic_area": snap.get("pic_area")})
    return out, problems


# ---------------------------------------------------------------- spot picker
class SpotPicker(tk.Toplevel):
    """Capture an instance and click on the picture where the cursor should be placed."""
    VIEW_W, VIEW_H = 760, 430

    def __init__(self, parent, app, pid, label, cap_mode, current, on_done):
        super().__init__(parent)
        self.title(f"Key clicker spot - {label}")
        self.transient(parent.winfo_toplevel())
        self.app, self.pid, self.cap_mode, self.on_done = app, pid, cap_mode, on_done
        self.spot = tuple(current) if current else None
        self.photo, self.dw, self.dh = None, self.VIEW_W, self.VIEW_H

        top = ttk.Frame(self)
        top.pack(fill="x", padx=6, pady=6)
        ttk.Button(top, text="Capture this instance", command=self.capture_now).pack(side="left")
        ttk.Label(top, foreground="gray", text="Click (or drag) on the picture where the cursor should go."
                  ).pack(side="left", padx=10)
        self.canvas = tk.Canvas(self, width=self.VIEW_W, height=self.VIEW_H, bg="#202020", highlightthickness=0)
        self.canvas.pack(padx=6)
        self.canvas.bind("<Button-1>", self._click)
        self.canvas.bind("<B1-Motion>", self._click)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Button(bar, text="Save spot", command=self.save).pack(side="left")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="left", padx=6)
        self.size_text = tk.StringVar()
        ttk.Label(bar, textvariable=self.size_text).pack(side="right")
        self.capture_now()

    def capture_now(self):
        try:
            hwnd = find_hwnd(self.pid)
            if not hwnd:
                raise RuntimeError("Couldn't find that instance's window.")
            frame = capture(hwnd, self.cap_mode)
        except Exception as e:
            messagebox.showerror("Key clicker", str(e), parent=self)
            return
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
            messagebox.showwarning("Key clicker", "The picture is black. Try the 'Screen' capture mode and "
                                   "make sure the window isn't minimized.", parent=self)

    def _draw(self):
        self.canvas.delete("spot")
        if self.spot:
            x, y = self.spot[0] * self.dw, self.spot[1] * self.dh
            self.canvas.create_oval(x - 10, y - 10, x + 10, y + 10, outline=SPOT_COLOR, width=2, tags="spot")
            self.canvas.create_line(x - 16, y, x + 16, y, fill=SPOT_COLOR, width=2, tags="spot")
            self.canvas.create_line(x, y - 16, x, y + 16, fill=SPOT_COLOR, width=2, tags="spot")

    def _click(self, e):
        self.spot = (min(max(e.x, 0), self.dw) / self.dw, min(max(e.y, 0), self.dh) / self.dh)
        self._draw()

    def save(self):
        if not self.spot:
            messagebox.showinfo("Key clicker", "Click on the picture to place the spot first.", parent=self)
            return
        self.on_done(list(self.spot))
        self.destroy()


# ---------------------------------------------------------------- trigger picture picker
class TriggerPicker(tk.Toplevel):
    """Capture an instance, drag a green box around the picture that should trigger the key, and optionally a
    yellow box: the only part of the window to look in."""
    VIEW_W, VIEW_H = 760, 430
    COLORS = {"pic": "#00ff66", "area": "#ffd23f"}

    def __init__(self, parent, app, pid, label, cap_mode, snap, on_done):
        super().__init__(parent)
        self.title(f"Key clicker trigger picture - {label}")
        self.transient(parent.winfo_toplevel())
        self.app, self.pid, self.cap_mode, self.on_done = app, pid, cap_mode, on_done
        self.boxes = {"pic": tuple(snap["pic_box"]) if snap.get("pic_box") else None,
                      "area": tuple(snap["pic_area"]) if snap.get("pic_area") else None}
        self.has_template, self.pic_dirty = bool(snap.get("pic_file")), False
        self.frame, self.photo, self.dw, self.dh, self._p0 = None, None, self.VIEW_W, self.VIEW_H, None

        top = ttk.Frame(self)
        top.pack(fill="x", padx=6, pady=6)
        ttk.Button(top, text="Capture this instance", command=self.capture_now).pack(side="left")
        self.which = tk.StringVar(value="pic")
        for value, text in [("pic", "1. Picture that triggers the key (green)"),
                            ("area", "2. Only look inside this area (yellow, optional)")]:
            ttk.Radiobutton(top, text=text, variable=self.which, value=value).pack(side="left", padx=8)
        self.canvas = tk.Canvas(self, width=self.VIEW_W, height=self.VIEW_H, bg="#202020", highlightthickness=0)
        self.canvas.pack(padx=6)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Button(bar, text="Save", command=self.save).pack(side="left")
        ttk.Button(bar, text="Clear the yellow area", command=self.clear_area).pack(side="left", padx=6)
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="left")
        self.size_text = tk.StringVar()
        ttk.Label(bar, textvariable=self.size_text).pack(side="right")
        ttk.Label(self, foreground="gray", justify="left", text=(
            "Capture the instance while the thing you want to react to is on screen, then drag the green box "
            "around it.\nA yellow area makes the search faster and avoids look-alikes elsewhere in the window. "
            "Both are saved as proportions, so they fit any window size.")).pack(anchor="w", padx=6, pady=(0, 6))
        self.capture_now()

    def capture_now(self):
        try:
            hwnd = find_hwnd(self.pid)
            if not hwnd:
                raise RuntimeError("Couldn't find that instance's window.")
            frame = capture(hwnd, self.cap_mode)
        except Exception as e:
            messagebox.showerror("Key clicker", str(e), parent=self)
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
            messagebox.showwarning("Key clicker", "The picture is black. Try the 'Screen' capture mode and "
                                   "make sure the window isn't minimized.", parent=self)

    def _draw(self):
        self.canvas.delete("box")
        for name, color in self.COLORS.items():
            b = self.boxes[name]
            if b:
                self.canvas.create_rectangle(b[0] * self.dw, b[1] * self.dh, b[2] * self.dw, b[3] * self.dh,
                                             outline=color, width=2, tags="box")

    def _press(self, e):
        self._p0 = (e.x, e.y)

    def _drag(self, e):
        if self._p0:
            self.canvas.delete("drag")
            self.canvas.create_rectangle(*self._p0, e.x, e.y, outline=self.COLORS[self.which.get()], width=2,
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
            if which == "pic":
                self.pic_dirty = True
        self._draw()

    def clear_area(self):
        self.boxes["area"] = None
        self._draw()

    def save(self):
        b = self.boxes
        if not b["pic"]:
            messagebox.showinfo("Key clicker", "Drag the green box (the picture that triggers the key) first.", parent=self)
            return
        crop, ref = None, None
        if self.pic_dirty or not self.has_template:
            if self.frame is None:
                messagebox.showinfo("Key clicker", "Capture the instance first.", parent=self)
                return
            fh, fw = self.frame.shape[:2]
            x0, y0, x1, y1 = (int(round(b["pic"][0] * fw)), int(round(b["pic"][1] * fh)),
                              int(round(b["pic"][2] * fw)), int(round(b["pic"][3] * fh)))
            crop = self.frame[y0:y1, x0:x1].copy()
            if crop.shape[0] < 6 or crop.shape[1] < 6:
                messagebox.showinfo("Key clicker", "The green box is too small.", parent=self)
                return
            ref = (fw, fh)
        self.on_done({"pic_box": list(b["pic"]), "pic_area": list(b["area"]) if b["area"] else None,
                      "crop": crop, "ref": ref})
        self.destroy()


# ---------------------------------------------------------------- the tab
class KeyTab(ttk.Frame):
    def __init__(self, parent, app, data_dir):
        super().__init__(parent)
        self.app = app
        self.stop = threading.Event()
        self.thread = None
        self.dead = False
        self._loading = False
        self._save_job = self._tick_job = None
        self.dir = os.path.join(data_dir, "key_clicker")
        os.makedirs(self.dir, exist_ok=True)
        self._rows, self._lib_rows = [], []
        if not DEPS_OK:
            ttk.Label(self, padding=16, justify="left", text=(
                "Missing packages: " + DEPS_ERR + "\n\nInstall them, then restart:\n"
                "    python -m pip install opencv-python numpy pillow")).pack(anchor="w")
            return
        self.data = app.cfg.setdefault("key_clicker", {})
        migrate_profiles(self.data)
        self.data.setdefault("order", [])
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
        self.keys_var, self.click_var = tk.StringVar(value="E"), tk.BooleanVar(value=False)
        self.delay_var, self.every_var = tk.StringVar(value="1.0"), tk.StringVar(value="10")
        self.trig_var = tk.StringVar(value="timer")
        self.cap_var = tk.StringVar(value=st.get("cap", next(iter(CAP_MODES))))
        if self.cap_var.get() not in CAP_MODES:
            self.cap_var.set(next(iter(CAP_MODES)))
        self.hk_var = tk.StringVar(value=self.app.cfg.get("hotkeys", {}).get(   # changed on the Hotkeys page
            "key", self.data.get("hotkey", "F4")))
        self.thr_var = tk.StringVar(value=st.get("thr", "0.85"))
        self.shape_var = tk.BooleanVar(value=st.get("shape", False))
        self.check_var = tk.StringVar(value=st.get("check", "1.0"))

        side, main = ui.page(self)

        box = ui.card(main, "1. What should be pressed?", "Pick a ready-made one, or make your own.")
        self.lib = tk.Listbox(box, height=4, selectmode="extended", exportselection=False, relief="flat", bg=ui.BG)
        self.lib.pack(fill="x")
        self.lib.bind("<<ListboxSelect>>", self._on_lib_select)
        ui.toolbar(box, ("Ready-made...", self.choose_routine, True), ("New...", self.new_blank_snapshot),
                   ("New with spot...", self.new_snapshot))
        ui.toolbar(box, ("Rename...", self.rename_snapshot), ("Delete", self.delete_snapshot),
                   ("\u25b2", lambda: self._move_snapshot(-1)), ("\u25bc", lambda: self._move_snapshot(1)))

        box = ui.card(main, "Edit the highlighted one")
        side.wide_entry(box, "Key(s) to press, e.g. E or Space (commas = in order)", self.keys_var)
        side.entry(box, "Repeat every (seconds)", self.every_var, 6)
        side.radio(box, "Run on a timer", self.trig_var, "timer")
        side.radio(box, "Only when a picture is seen", self.trig_var, "picture")
        ui.toolbar(box, ("Set picture...", self.set_picture), ("Sample picture...", self.choose_sample),
                   ("Test picture", self.test_picture))
        self.pic_lbl = side.label(box, "", muted=True)
        side.check(box, "Also left click afterwards (needs a spot)", self.click_var)
        side.entry(box, "Click after (seconds)", self.delay_var, 6)
        ui.toolbar(box, ("Set spot...", self.set_spot), ("Clear spot", self.clear_spot))

        box = ui.card(main, "2. In which games?", "Highlight a key press above, select a game, then press Add.")
        cols = [("prio", "Order", 45), ("inst", "Game", 100), ("run", "Running", 60),
                ("snaps", "Key presses", 160), ("on", "On", 40), ("desc", "Note", 100)]
        self.tree = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings", height=5, selectmode="browse")
        for cid, text, w in cols:
            self.tree.heading(cid, text=text)
            self.tree.column(cid, width=ui.px(self, w), anchor="w")
        self.tree.pack(fill="x")
        ui.toolbar(box, ("Add to game", self.assign_highlighted, True),
                   ("Remove from game", self.unassign_highlighted), ("Run once", self.run_once))
        ui.toolbar(box, ("Move up", lambda: self._move(-1)), ("Move down", lambda: self._move(1)),
                   ("On / off", self.toggle_enabled), ("Remove all", self.clear_assignments))

        box = ui.card(main, "3. Run it", "Your mouse and keyboard are used while it presses. Pause/Break stops it.")
        ui.toolbar(box, ("Start", self.start, True), ("Stop", self.stop_run))
        self.log_box = tk.Text(box, height=6, state="disabled", wrap="word", relief="flat", bg=ui.BG)
        self.log_box.pack(fill="x", pady=(8, 0))

        box = side.section("Basics")

        box = side.section("Picture matching", opened=False)
        side.entry(box, "Match at least", self.thr_var, 6)
        side.check(box, "Shape only (ignore background)", self.shape_var)
        side.entry(box, "Look for pictures every (s)", self.check_var, 6)
        side.combo(box, "Capture mode", self.cap_var, CAP_MODES)

        for v in (self.keys_var, self.click_var, self.delay_var, self.every_var, self.trig_var):
            v.trace_add("write", self._form_changed)
        for v in (self.cap_var, self.hk_var, self.thr_var, self.shape_var, self.check_var):
            v.trace_add("write", self._dirty)

    def choose_routine(self):
        ui.gallery_popup(self, "Ready-made key presses", [
            {"key": k, "title": r[0], "text": r[1], "icon": r[2]["keys"] or "Click",
             "png": samples.png_bytes(r[3]) if r[3] else None} for k, r in ROUTINES.items()],
            "Add this one", self.use_routine)

    def choose_sample(self):
        if self._one_snapshot():
            ui.gallery_popup(self, "Sample pictures", samples.gallery_items("key", "item"), "Wait for this picture",
                             self.use_sample, "These are drawings. If one doesn't match, use 'Set picture...'.")

    def _set_sample_picture(self, name, sample_id):
        snap = self.data["snapshots"][name]
        if snap.get("pic_file"):
            self._remove_file(snap["pic_file"])
        fname = new_file_name(name)
        samples.save(sample_id, os.path.join(self.dir, fname))
        snap.update(pic_file=fname, pic_ref_w=samples.NOMINAL_W, pic_ref_h=samples.NOMINAL_H,
                    pic_box=None, pic_area=None, pic_sample=True, trigger="picture")

    def _show_snapshot(self, name):
        self._flush()
        self._refresh_lib()
        self.lib.selection_clear(0, "end")
        self.lib.selection_set(self._lib_rows.index(name))
        self._on_lib_select()

    def use_routine(self, routine_id):
        title, _desc, settings, picture = ROUTINES[routine_id]
        name, n = title, 2
        while name in self.data["snapshots"]:
            name, n = f"{title} ({n})", n + 1
        self.data["snapshots"][name] = dict(DEFAULT_SNAPSHOT, spot=None, **settings)
        if picture:
            self._set_sample_picture(name, picture)
        self._show_snapshot(name)
        extra = " It needs a spot: press 'Set spot...'." if settings.get("click") else ""
        self.log(f"Added '{name}' - assign it to an instance.{extra}")

    def use_sample(self, sample_id):
        name = self._one_snapshot()
        if name:
            self._set_sample_picture(name, sample_id)
            self._show_snapshot(name)
            self.log(f"'{name}' now waits for the sample picture '{samples.title_of(sample_id)}'.")

    # ---- saving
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
                                 "check": self.check_var.get()}
        self.data["hotkey"] = self.hk_var.get()
        self.app.save()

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
            messagebox.showinfo("Key clicker", "Select an instance in the list first.")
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
            messagebox.showinfo("Key clicker", "Assign at least one snapshot to this instance first.")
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
    def _lib_text(self, name):
        used = sum(name in v for v in self.data["assign"].values())
        return f"{snapshot_summary(name, self.data['snapshots'][name])}    (assigned to {used})"

    def _refresh_lib(self):
        keep = set(self._highlighted())
        self._lib_rows = list(self.data["snapshots"])
        self.lib.delete(0, "end")
        for n in self._lib_rows:
            self.lib.insert("end", self._lib_text(n))
        for i, n in enumerate(self._lib_rows):
            if n in keep:
                self.lib.selection_set(i)

    def _highlighted(self):
        return [self._lib_rows[i] for i in self.lib.curselection() if i < len(self._lib_rows)]

    def _one_snapshot(self):
        names = self._highlighted()
        if len(names) != 1:
            messagebox.showinfo("Key clicker", "Highlight exactly one snapshot in the library first.")
            return None
        return names[0]

    def _on_lib_select(self, _event=None):
        names = self._highlighted()
        if len(names) != 1:
            return
        snap = self.data["snapshots"][names[0]]
        self._loading = True
        try:
            self.keys_var.set(snap.get("keys", ""))
            self.click_var.set(bool(snap.get("click")))
            self.delay_var.set(str(snap.get("delay", "1.0")))
            self.every_var.set(str(snap.get("every", "10")))
            self.trig_var.set(snap.get("trigger", "timer"))
        finally:
            self._loading = False
        self._update_pic_label(snap)

    def _form_changed(self, *_):
        if self._loading or self.dead:
            return
        names = self._highlighted()
        if len(names) != 1 or names[0] not in self.data["snapshots"]:
            return
        snap = self.data["snapshots"][names[0]]
        snap["keys"], snap["click"] = self.keys_var.get(), bool(self.click_var.get())
        snap["delay"], snap["every"] = self.delay_var.get(), self.every_var.get()
        snap["trigger"] = self.trig_var.get()
        self._update_pic_label(snap)
        i = self._lib_rows.index(names[0])
        self.lib.delete(i)
        self.lib.insert(i, self._lib_text(names[0]))
        self.lib.selection_set(i)
        self._dirty()

    def _capture_target(self):
        """The running instance selected in the list - the spot is picked on a capture of it."""
        key = self._need_selection()
        if key is None:
            return None, None
        inst = self._running().get(key)
        if not inst:
            messagebox.showinfo("Key clicker", "That instance isn't running - start it first so it can be captured.")
            return None, None
        return key, inst

    def new_snapshot(self):
        key, inst = self._capture_target()
        if key is None:
            return
        name = (simpledialog.askstring("New snapshot", "Name for the snapshot (for example Use item, Plant):",
                                       parent=self) or "").strip()
        if not name:
            return
        prev = self.data["snapshots"].get(name)
        if prev and not messagebox.askyesno("Key clicker", f"A snapshot called '{name}' already exists. Replace its spot?"):
            return
        SpotPicker(self, self.app, inst[0], f"{key} - {name}", CAP_MODES[self.cap_var.get()],
                   prev.get("spot") if prev else None, lambda spot, n=name, k=key: self._spot_saved(n, spot, k))

    def new_blank_snapshot(self):
        """A snapshot without a cursor spot: it only presses its key(s)."""
        name = (simpledialog.askstring("New snapshot", "Name for the snapshot (no spot - the cursor is not moved):",
                                       parent=self) or "").strip()
        if not name:
            return
        if name in self.data["snapshots"] and not messagebox.askyesno(
                "Key clicker", f"A snapshot called '{name}' already exists. Replace it?"):
            return
        self.data["snapshots"][name] = dict(DEFAULT_SNAPSHOT, spot=None)
        origin = self._selected_key()
        if origin and not self.data["assign"].get(origin):
            self.data["assign"][origin] = [name]
            self.data["enabled"].setdefault(origin, True)
            self.log(f"Assigned '{name}' to {origin}.")
        self.log(f"Saved snapshot '{name}' - set its key(s) under 'Edit the highlighted one'.")
        self._flush()
        self._refresh()
        self._refresh_lib()
        self.lib.selection_clear(0, "end")
        self.lib.selection_set(self._lib_rows.index(name))
        self._on_lib_select()

    def clear_spot(self):
        name = self._one_snapshot()
        if name:
            self.data["snapshots"][name]["spot"] = None
            self._dirty()
            self._refresh_lib()
            self.lib.selection_set(self._lib_rows.index(name))

    def set_spot(self):
        name = self._one_snapshot()
        key, inst = self._capture_target() if name else (None, None)
        if name and key:
            SpotPicker(self, self.app, inst[0], f"{key} - {name}", CAP_MODES[self.cap_var.get()],
                       self.data["snapshots"][name].get("spot"), lambda spot, n=name: self._spot_saved(n, spot, None))

    def _spot_saved(self, name, spot, origin):
        snap = self.data["snapshots"].setdefault(name, dict(DEFAULT_SNAPSHOT))
        snap["spot"] = spot
        for k, v in DEFAULT_SNAPSHOT.items():
            snap.setdefault(k, v)
        self.log(f"Saved snapshot '{name}'.")
        if origin and not self.data["assign"].get(origin):      # first snapshot of an instance: assign it
            self.data["assign"][origin] = [name]
            self.data["enabled"].setdefault(origin, True)
            self.log(f"Assigned '{name}' to {origin}.")
        self._flush()
        self._refresh()
        self._refresh_lib()
        self.lib.selection_clear(0, "end")
        self.lib.selection_set(self._lib_rows.index(name))
        self._on_lib_select()

    def rename_snapshot(self):
        old = self._one_snapshot()
        if not old:
            return
        new = (simpledialog.askstring("Rename snapshot", f"New name for '{old}':", initialvalue=old, parent=self) or "").strip()
        if not new or new == old:
            return
        if new in self.data["snapshots"]:
            messagebox.showinfo("Key clicker", f"There is already a snapshot called '{new}'.")
            return
        self.data["snapshots"] = {(new if n == old else n): m for n, m in self.data["snapshots"].items()}
        for key, names in self.data["assign"].items():
            self.data["assign"][key] = [new if n == old else n for n in names]
        self._dirty()
        self._refresh()
        self._refresh_lib()

    def delete_snapshot(self):
        name = self._one_snapshot()
        if not name or not messagebox.askyesno("Key clicker", f"Delete snapshot '{name}'? It is also removed "
                                               "from every instance it is assigned to."):
            return
        gone = self.data["snapshots"].pop(name, None) or {}
        if gone.get("pic_file"):
            self._remove_file(gone["pic_file"])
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
            messagebox.showinfo("Key clicker", "Highlight one or more snapshots in the library first.")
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

    # ---- trigger picture
    def _update_pic_label(self, snap):
        if snap.get("trigger") != "picture":
            self.pic_lbl.config(text="")
        elif not snap.get("pic_file"):
            self.pic_lbl.config(text="no picture yet - press 'Set picture / area...'")
        else:
            self.pic_lbl.config(text="picture saved, searching " + ("the chosen area" if snap.get("pic_area")
                                                                  else "the whole window"))

    def _remove_file(self, fname):
        try:
            os.remove(os.path.join(self.dir, fname))
        except OSError:
            pass

    def _load_picture(self, fname, ref_w, area):
        img = cv2.imdecode(np.fromfile(os.path.join(self.dir, fname), np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise RuntimeError(f"the saved picture {fname} is missing - set it again")
        return {"tmpl": img, "ref_w": ref_w, "area": area}

    def set_picture(self):
        name = self._one_snapshot()
        key, inst = self._capture_target() if name else (None, None)
        if name and key:
            TriggerPicker(self, self.app, inst[0], f"{key} - {name}", CAP_MODES[self.cap_var.get()],
                          self.data["snapshots"][name], lambda res, n=name: self._picture_saved(n, res))

    def _picture_saved(self, name, res):
        snap = self.data["snapshots"][name]
        if res["crop"] is not None:
            old = snap.get("pic_file")
            fname = new_file_name(name)
            ok, buf = cv2.imencode(".png", res["crop"])
            buf.tofile(os.path.join(self.dir, fname))
            snap["pic_file"], snap["pic_ref_w"], snap["pic_ref_h"] = fname, res["ref"][0], res["ref"][1]
            snap.pop("pic_sample", None)
            if old:
                self._remove_file(old)
        snap["pic_box"], snap["pic_area"] = res["pic_box"], res["pic_area"]
        snap["trigger"] = "picture"
        size = f" (snapped at {snap['pic_ref_w']}x{snap['pic_ref_h']})" if res["crop"] is not None else ""
        self.log(f"Saved the trigger picture for '{name}'{size}.")
        self._flush()
        self._refresh_lib()
        self.lib.selection_clear(0, "end")
        self.lib.selection_set(self._lib_rows.index(name))
        self._on_lib_select()

    def _settings_snapshot(self):
        return {"cap": CAP_MODES[self.cap_var.get()], "thr": to_float(self.thr_var.get(), 0.85),
                "shape": bool(self.shape_var.get()), "check": to_float(self.check_var.get(), 1.0, 0.3)}

    def test_picture(self):
        name = self._one_snapshot()
        key, inst = self._capture_target() if name else (None, None)
        if not (name and key):
            return
        snap = self.data["snapshots"][name]
        if not snap.get("pic_file"):
            messagebox.showinfo("Key clicker", "This snapshot has no picture yet - press 'Set picture / area...'.")
            return
        st = self._settings_snapshot()

        def work():
            try:
                pic = self._load_picture(snap["pic_file"], snap.get("pic_ref_w", 0), snap.get("pic_area"))
                frame = capture(find_hwnd(inst[0]), st["cap"])
                if is_blank(frame):
                    raise RuntimeError("picture is black - try the 'Screen' capture mode")
                seen, score = picture_seen(frame, pic, st["thr"], st["shape"])
                self.log(f"[{key}] '{name}' picture score {score:.2f} (needs {st['thr']:.2f}) - "
                         + ("SEEN: the key would be pressed" if seen else "not seen"))
            except Exception as e:
                self.log(f"[{key}] test failed: {e}")
        threading.Thread(target=work, daemon=True).start()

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

    # ---- running
    def _routines(self, keys, enabled=None):
        return build_routines(keys, self.data["assign"], self.data["snapshots"],
                              enabled if enabled is not None else self.data["enabled"])

    def start(self):
        if self.thread and self.thread.is_alive():
            self.log("Already running.")
            return
        routines, problems = self._routines(self.data["order"])
        routines = self._attach_pictures(routines, problems)
        for p in problems:
            self.log(p)
        if not routines:
            messagebox.showinfo("Key clicker", "Assign at least one complete snapshot (a key, or a spot + left click) "
                                "to an instance first, and leave that instance enabled.")
            return
        self._flush()
        self.stop.clear()
        self.thread = threading.Thread(target=self._run, args=(routines, self._settings_snapshot()), daemon=True)
        self.thread.start()
        names = []
        for r in routines:
            if r["key"] not in names:
                names.append(r["key"])
        pics = sum(r["trigger"] == "picture" for r in routines)
        self.log("Started. Order: " + "  >  ".join(names) + (f"  ({pics} waiting for a picture)" if pics else ""))

    def _attach_pictures(self, routines, problems):
        """Load the trigger pictures; routines whose picture can't be read are dropped with a message."""
        out = []
        for r in routines:
            if r["trigger"] == "picture":
                try:
                    r = dict(r, pic=self._load_picture(r["pic_file"], r["pic_ref_w"], r["pic_area"]))
                except Exception as e:
                    problems.append(f"{r['key']}: snapshot '{r['name']}': {e} - skipped")
                    continue
            out.append(r)
        return out

    def stop_run(self):
        self.stop.set()

    def run_once(self):
        key = self._need_selection()
        if key is None:
            return
        routines, problems = self._routines([key], {key: True})
        if not routines:
            messagebox.showinfo("Key clicker", problems[0] if problems else "Assign a snapshot to this instance first.")
            return
        inst = self._running().get(key)
        if not inst:
            messagebox.showinfo("Key clicker", "That instance isn't running.")
            return
        self.stop.clear()

        def work():
            try:
                for rp in routines:
                    if not self.stop.is_set():
                        self._act(inst[0], rp)
            except Exception as e:
                self.log(f"[{key}] {e}")
        threading.Thread(target=work, daemon=True).start()

    def _seen(self, pid, rp, st, frames):
        """Is this routine's trigger picture in the instance right now? (one capture per instance per pass)"""
        frame = frames.get(pid)
        if frame is None:
            hwnd = find_hwnd(pid)
            if not hwnd:
                raise RuntimeError("window not found")
            frame = capture(hwnd, st["cap"])
            if is_blank(frame):
                raise RuntimeError("picture is black - try the 'Screen' capture mode and keep the window open")
            frames[pid] = frame
        return picture_seen(frame, rp["pic"], st["thr"], st["shape"])[0]

    def _run(self, routines, st):
        due, last_err = {}, {}
        has_timer = any(r["trigger"] == "timer" for r in routines)
        pause = min(st["check"], 0.5) if has_timer else st["check"]
        while not self.stop.is_set():
            running = self._running()
            frames = {}
            for rp in routines:                                  # hierarchy order, then assignment order
                if self.stop.is_set():
                    break
                inst = running.get(rp["key"])
                if not inst or COORD.is_disconnected(inst[0]):   # priority 1: skip disconnected instances
                    continue
                tag = (rp["key"], rp["name"])
                if due.get(tag, 0) > time.time():
                    continue
                try:
                    if rp["trigger"] == "picture" and not self._seen(inst[0], rp, st, frames):
                        last_err.pop(tag, None)
                        continue                                 # picture not there: nothing to press
                    done = self._act(inst[0], rp)
                    frames.pop(inst[0], None)                    # the screen changed while we acted
                    due[tag] = time.time() + (rp["every"] if done else 1.5)
                    last_err.pop(tag, None)
                except Exception as e:
                    due[tag] = time.time() + 5
                    if last_err.get(tag) != str(e):
                        last_err[tag] = str(e)
                        self.log(f"[{rp['key']}] {rp['name']}: {e}")
            self.stop.wait(pause)
        self.log("Stopped.")

    def _wait(self, seconds, holding):
        """Interruptible wait. Returns 'ok', 'stopped', 'aborted' or 'yield' (a higher priority feature wants in)."""
        end = time.time() + seconds
        while time.time() < end:
            if abort_pressed():
                self.stop.set()
                return "aborted"
            if self.stop.is_set():
                return "stopped"
            if holding and COORD.should_yield(3):
                return "yield"
            time.sleep(min(0.1, max(0.0, end - time.time())))
        return "ok"

    def _act(self, pid, rp):
        """One run of a routine. True when it completed, False when it was cut short."""
        hwnd = find_hwnd(pid)
        if not hwnd:
            raise RuntimeError("window not found")
        later_click = rp["click"] and rp["delay"] > LONG_WAIT      # long delay: don't hold focus while waiting
        if not COORD.acquire(3, self.stop):                        # priority 3: everything else goes first
            return False
        try:
            state = focus_begin(hwnd)
            try:
                x = y = None
                if rp["spot"]:                                     # the spot is optional: no spot, no cursor move
                    x, y = spot_pixel(rp["spot"], client_size(hwnd))
                    if not move_in_focus(hwnd, x, y):
                        raise RuntimeError("cursor wouldn't move to the spot")
                    time.sleep(0.12)                               # let the game register the hover
                if rp["seq"]:
                    press_keys_focused(rp["seq"])
                if rp["click"] and not later_click:
                    if self._wait(rp["delay"], True) != "ok":
                        return False
                    if not click_in_focus(hwnd, x, y):
                        raise RuntimeError("cursor wouldn't move to the spot for the click")
            finally:
                focus_end(state, hwnd)
        finally:
            COORD.release()
        if later_click:
            if self._wait(rp["delay"], False) != "ok":
                return False
            if not COORD.acquire(3, self.stop):
                return False
            try:
                hwnd = find_hwnd(pid) or hwnd
                state = focus_begin(hwnd)
                try:
                    x, y = spot_pixel(rp["spot"], client_size(hwnd))
                    if not click_in_focus(hwnd, x, y):
                        raise RuntimeError("cursor wouldn't move to the spot for the click")
                finally:
                    focus_end(state, hwnd)
            finally:
                COORD.release()
        self.log(f"[{rp['key']}] {rp['name']}: pressed {rp['keys'] or '(no key)'}"
                 + (f", left-clicked after {rp['delay']:g}s" if rp["click"] else ""))
        return True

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
