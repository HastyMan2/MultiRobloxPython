"""
Macros for MultiRBX: record your keyboard and mouse in one game, then replay it on all or some of the games.

Recording only picks up what you do while a Roblox window is in front, and only in the window you started in.
Mouse positions are saved as proportions of the window, so a macro fits other window sizes.

Playing is the lowest priority of everything that takes the mouse and focus (see vision.COORD). Normally each
game's turn is finished before the others get in. You can instead let them pause it mid-run: the macro lets go
of every key, waits until they have been quiet for the pause you set, then carries on (or starts that game
over). A game's CPU and RAM limits are lifted for its turn and put back afterwards.
"""
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import re
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

import ui
import vision
from vision import (COORD, HotkeyListener, abort_pressed, client_size, find_hwnd, focus_begin, focus_end,
                    instance_key, parse_hotkey)

PRIORITY = 5                  # everything else gets the mouse first
LIFT_SETTLE = 1.0
FORMAT = "multirbx-macro"
MAX_EVENTS, MAX_SECONDS = 100000, 3600.0
BLOCKED_KEYS = {0x12, 0x13, 0x5B, 0x5C, 0x5D, 0xA4, 0xA5}   # Alt, Pause, Windows and menu keys: never replayed
BUTTONS = {"l": (0x0002, 0x0004), "r": (0x0008, 0x0010), "m": (0x0020, 0x0040)}
MOUSE_WHEEL, MOUSE_MOVE = 0x0800, 0x0001
RESUME_TEXT = {"Carry on where it stopped": "continue", "Start that game over": "restart"}


# ---------------------------------------------------------------- recording (no Windows calls in here)
class Recorder:
    """Collects events with their times. finish() tidies them into a macro."""

    def __init__(self, skip_keys=()):
        self.skip = set(skip_keys) | BLOCKED_KEYS
        self.events = []
        self.t0 = None
        self._last_move = -1.0

    def add(self, now, kind, *data):
        if kind in ("kd", "ku") and data[0] in self.skip:
            return
        if len(self.events) >= MAX_EVENTS:
            return
        if self.t0 is None:
            if kind in ("mv", "rel", "ku", "mu"):   # mouse wobble or a stray release before the first action
                return
            self.t0 = now
        t = round(now - self.t0, 3)
        if kind == "mv":
            if t - self._last_move < 0.015:
                return
            self._last_move = t
        self.events.append([t, kind, *data])

    def finish(self, now=None):
        """-> (events, length in seconds). Drops releases without a press and repeats; releases what is held."""
        out, keys, buttons = [], set(), {}
        for ev in self.events:
            kind = ev[1]
            if kind == "kd":
                if ev[2] in keys:              # key auto-repeat
                    continue
                keys.add(ev[2])
            elif kind == "ku":
                if ev[2] not in keys:
                    continue
                keys.discard(ev[2])
            elif kind == "md":
                buttons[ev[2]] = ev[3:5]
            elif kind == "mu":
                if ev[2] not in buttons:
                    continue
                del buttons[ev[2]]
            out.append(ev)
        end = out[-1][0] if out else 0.0
        if now is not None and self.t0 is not None:
            end = max(end, round(now - self.t0, 3))
        out += [[end, "ku", vk] for vk in sorted(keys)]
        out += [[end, "mu", b, *xy] for b, xy in buttons.items()]
        return out, min(end, MAX_SECONDS)


# ---------------------------------------------------------------- files
def _number(v, low, high):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not low <= v <= high:
        raise ValueError("a value is out of range")
    return v


def check_macro(data):
    """Validate one macro read from a file (it may come from someone else). -> clean copy, or ValueError."""
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise ValueError("this isn't a macro")
    name = str(data.get("name") or "").strip()[:60]
    if not name:
        raise ValueError("a macro has no name")
    if len(data["events"]) > MAX_EVENTS:
        raise ValueError(f"'{name}' is too long")
    events, last = [], 0.0
    for ev in data["events"]:
        if not isinstance(ev, list) or len(ev) < 3:
            raise ValueError(f"'{name}' has a damaged step")
        t, kind = _number(ev[0], last, MAX_SECONDS), ev[1]
        last = t
        if kind in ("kd", "ku") and len(ev) == 3:
            vk = int(_number(ev[2], 1, 254))
            if vk not in BLOCKED_KEYS:
                events.append([t, kind, vk])
        elif kind in ("md", "mu") and len(ev) == 5 and ev[2] in BUTTONS:
            events.append([t, kind, ev[2], _number(ev[3], 0, 1), _number(ev[4], 0, 1)])
        elif kind == "mv" and len(ev) == 4:
            events.append([t, kind, _number(ev[2], 0, 1), _number(ev[3], 0, 1)])
        elif kind == "rel" and len(ev) == 4:
            events.append([t, kind, int(_number(ev[2], -5000, 5000)), int(_number(ev[3], -5000, 5000))])
        elif kind == "wh" and len(ev) == 5:
            events.append([t, kind, int(_number(ev[2], -2400, 2400)), _number(ev[3], 0, 1), _number(ev[4], 0, 1)])
        else:
            raise ValueError(f"'{name}' has a step this version doesn't know")
    length = _number(data.get("length", last), 0, MAX_SECONDS)
    return {"name": name, "length": max(length, last), "events": events}


def read_macro_file(path):
    """-> list of checked macros. A file holds one macro or several."""
    if os.path.getsize(path) > 20 * 1024 * 1024:
        raise ValueError("the file is too big")
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or data.get("format") != FORMAT or not isinstance(data.get("macros"), list):
        raise ValueError("this isn't a MultiRBX macro file")
    return [check_macro(m) for m in data["macros"]]


def write_macro_file(path, macros):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"format": FORMAT, "version": 1,
                   "macros": [{k: m[k] for k in ("name", "length", "events")} for m in macros]}, fh)
    os.replace(tmp, path)


def unique_name(name, taken):
    base, n = name, 2
    while name in taken:
        name, n = f"{base} ({n})", n + 1
    return name


def describe(macro):
    keys = sum(e[1] == "kd" for e in macro["events"])
    clicks = sum(e[1] == "md" for e in macro["events"])
    return f"{macro['length']:.1f}s, {keys} key press(es), {clicks} click(s)"


# ---------------------------------------------------------------- Windows hooks (recording)
class _KB(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD), ("time", wt.DWORD),
                ("extra", ctypes.c_size_t)]


class _MS(ctypes.Structure):
    _fields_ = [("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD), ("time", wt.DWORD),
                ("extra", ctypes.c_size_t)]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)


class InputHook:
    """Watches your real keyboard and mouse while recording. Input made by programs is ignored."""

    def __init__(self, recorder, pids, on_error):
        self.recorder, self.pids, self.on_error = recorder, set(pids), on_error
        self.hwnd, self.tid, self.thread = 0, 0, None
        self.right_down = False
        self.ready = threading.Event()

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.ready.wait(2)

    def stop(self):
        if self.tid:
            vision.user32.PostThreadMessageW(self.tid, vision.WM_QUIT, 0, 0)
        if self.thread:
            self.thread.join(1.0)

    def _target(self):
        """The game being recorded, if it is the window in front right now."""
        hwnd = vision.user32.GetForegroundWindow()
        if not hwnd:
            return 0
        if not self.hwnd:
            pid = wt.DWORD()
            vision.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in self.pids:
                return 0
            self.hwnd = hwnd
        return self.hwnd if hwnd == self.hwnd else 0

    def _spot(self, hwnd, pt):
        """Screen point -> proportions of the game window, or None when it is outside."""
        p = wt.POINT(pt.x, pt.y)
        vision.user32.ScreenToClient(hwnd, ctypes.byref(p))
        w, h = client_size(hwnd)
        if w <= 0 or h <= 0 or not (0 <= p.x < w and 0 <= p.y < h):
            return None
        return round(p.x / w, 5), round(p.y / h, 5)

    def on_key(self, msg, vk, flags):
        if flags & 0x10 or not self._target():               # 0x10: injected
            return
        self.recorder.add(time.monotonic(), "kd" if msg in (0x100, 0x104) else "ku", int(vk))

    def on_mouse(self, msg, pt, data, flags):
        if flags & 0x01:                                     # injected
            return
        hwnd = self._target()
        if not hwnd:
            return
        now = time.monotonic()
        if msg == 0x200:                                     # move
            if self.right_down:                              # camera drag: keep the movement, not the place
                cur = wt.POINT()
                vision.user32.GetCursorPos(ctypes.byref(cur))
                dx, dy = pt.x - cur.x, pt.y - cur.y
                if dx or dy:
                    self.recorder.add(now, "rel", dx, dy)
                return
            spot = self._spot(hwnd, pt)
            if spot:
                self.recorder.add(now, "mv", *spot)
            return
        buttons = {0x201: ("md", "l"), 0x202: ("mu", "l"), 0x204: ("md", "r"), 0x205: ("mu", "r"),
                   0x207: ("md", "m"), 0x208: ("mu", "m")}
        if msg in buttons:
            kind, button = buttons[msg]
            if button == "r":
                self.right_down = kind == "md"
            spot = self._spot(hwnd, pt)
            if spot:
                self.recorder.add(now, kind, button, *spot)
        elif msg == 0x20A:                                   # wheel
            spot = self._spot(hwnd, pt)
            if spot:
                self.recorder.add(now, "wh", ctypes.c_short((data >> 16) & 0xFFFF).value, *spot)

    def _run(self):
        hooks, u = [], None
        try:
            u = ctypes.WinDLL("user32", use_last_error=True)
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            u.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wt.DWORD]
            u.SetWindowsHookExW.restype = ctypes.c_void_p
            u.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.WPARAM, wt.LPARAM]
            u.CallNextHookEx.restype = ctypes.c_ssize_t
            u.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
            k.GetModuleHandleW.restype = ctypes.c_void_p

            def keyboard(code, wparam, lparam):
                try:
                    if code == 0:
                        d = _KB.from_address(lparam)
                        self.on_key(wparam, d.vkCode, d.flags)
                except Exception:
                    pass                                     # never block your keyboard
                return u.CallNextHookEx(None, code, wparam, lparam)

            def mouse(code, wparam, lparam):
                try:
                    if code == 0:
                        d = _MS.from_address(lparam)
                        self.on_mouse(wparam, d.pt, d.mouseData, d.flags)
                except Exception:
                    pass
                return u.CallNextHookEx(None, code, wparam, lparam)

            procs = [HOOKPROC(keyboard), HOOKPROC(mouse)]    # must stay referenced while hooked
            msg = wt.MSG()
            vision.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)     # creates the message queue
            self.tid = vision.kernel32.GetCurrentThreadId()
            module = k.GetModuleHandleW(None)
            for hook_id, proc in zip((13, 14), procs):
                handle = u.SetWindowsHookExW(hook_id, proc, module, 0)
                if not handle:
                    raise OSError("Windows refused to watch the keyboard and mouse")
                hooks.append(handle)
            self.ready.set()
            while vision.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass
        except Exception as e:
            self.on_error(f"Recording failed: {e}")
        finally:
            for handle in hooks:
                u.UnhookWindowsHookEx(handle)
            self.tid = 0
            self.ready.set()


# ---------------------------------------------------------------- playing
class Held:
    """Keys and buttons the macro is holding down, so they can always be let go."""

    def __init__(self):
        self.keys, self.buttons = [], []

    def release(self):
        for vk in reversed(self.keys):
            vision._keybd(vk, True)
        for button in self.buttons:
            vision.user32.mouse_event(BUTTONS[button][1], 0, 0, 0, 0)

    def press_again(self):
        for button in self.buttons:
            vision.user32.mouse_event(BUTTONS[button][0], 0, 0, 0, 0)
        for vk in self.keys:
            vision._keybd(vk, False)


def _point(hwnd, x, y):
    w, h = client_size(hwnd)
    pt = wt.POINT(min(int(x * w), w - 1), min(int(y * h), h - 1))
    vision.user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return pt.x, pt.y


def _glide(hwnd, x, y):
    sx, sy = _point(hwnd, x, y)
    vision.user32.SetCursorPos(sx, sy)
    vision.user32.mouse_event(MOUSE_MOVE, 1, 0, 0, 0)        # so the game notices the new position
    vision.user32.mouse_event(MOUSE_MOVE, -1, 0, 0, 0)
    vision.user32.SetCursorPos(sx, sy)


def send(hwnd, ev, held):
    """Do one recorded step in the window that is in front."""
    kind = ev[1]
    if kind == "kd":
        vision._keybd(ev[2], False)
        held.keys.append(ev[2])
    elif kind == "ku":
        vision._keybd(ev[2], True)
        if ev[2] in held.keys:
            held.keys.remove(ev[2])
    elif kind == "md":
        vision.move_cursor_verified(*_point(hwnd, ev[3], ev[4]))
        vision.user32.mouse_event(BUTTONS[ev[2]][0], 0, 0, 0, 0)
        held.buttons.append(ev[2])
    elif kind == "mu":
        if ev[2] != "r":                                     # a camera drag ends wherever it got to
            _glide(hwnd, ev[3], ev[4])
        vision.user32.mouse_event(BUTTONS[ev[2]][1], 0, 0, 0, 0)
        if ev[2] in held.buttons:
            held.buttons.remove(ev[2])
    elif kind == "mv":
        _glide(hwnd, ev[2], ev[3])
    elif kind == "rel":
        vision.user32.mouse_event(MOUSE_MOVE, ev[2], ev[3], 0, 0)
    elif kind == "wh":
        _glide(hwnd, ev[3], ev[4])
        vision.user32.mouse_event(MOUSE_WHEEL, 0, 0, ev[2], 0)


def wait_for_quiet(stop, settle, say=None, priority=PRIORITY):
    """Wait until no other feature wants the mouse and `settle` seconds have passed since the last one did."""
    told = False
    while not stop.is_set():
        if abort_pressed():
            stop.set()
            break
        if COORD.quiet_for(priority) >= settle:
            return True
        if say and not told:
            say("Paused while another feature uses the games...")
            told = True
        stop.wait(0.05)
    return False


def play_on(pid, macro, stop, settle, resume, say, interrupt=True, priority=PRIORITY, urgent=None, restart_now=None):
    """Play the macro on one game. interrupt: other features may pause it mid-run. -> None when it finished, 'stopped', or why it couldn't."""
    events, length = macro["events"], macro["length"]
    pos, i, held, lost = 0.0, 0, Held(), 0
    while True:
        if not wait_for_quiet(stop, settle, say, priority):
            return "stopped"
        if restart_now and restart_now():                          # an action ran on this game: start over
            pos, i, held = 0.0, 0, Held()
        hwnd = find_hwnd(pid)
        if not hwnd:
            return "its window wasn't found"
        if not COORD.acquire(priority, stop):
            return "stopped"
        interrupted = False
        try:
            state = focus_begin(hwnd)
            try:
                if vision.user32.GetForegroundWindow() != hwnd:      # never type into whatever else is on top
                    lost += 1
                    if lost >= 3:
                        return "Windows didn't let it come to the front"
                    interrupted = True
                else:
                    held.press_again()
                    start = time.monotonic() - pos
                    say(f"Playing '{macro['name']}'")
                    while True:
                        if stop.is_set() or abort_pressed():
                            stop.set()
                            return "stopped"
                        if ((interrupt or (urgent and urgent())) and COORD.should_yield(priority)) or vision.user32.GetForegroundWindow() != hwnd:
                            interrupted = True
                            break
                        pos = time.monotonic() - start
                        while i < len(events) and events[i][0] <= pos:
                            send(hwnd, events[i], held)
                            i += 1
                        if i >= len(events) and pos >= length:
                            return None
                        due = events[i][0] if i < len(events) else length
                        time.sleep(min(0.01, max(0.0, due - pos)))
            finally:
                held.release()                                       # while the game is still in front
                focus_end(state, hwnd)
        finally:
            COORD.release()
        if interrupted and resume == "restart":
            pos, i, held = 0.0, 0, Held()
        stop.wait(0.2)


# ---------------------------------------------------------------- the page
class MacroTab(ttk.Frame):
    def __init__(self, parent, app, data_dir, save_cfg):
        super().__init__(parent)
        self.app, self.save_cfg = app, save_cfg
        self.path = os.path.join(data_dir, "macros.json")
        self.data = app.cfg.setdefault("macros", {})
        self.data.setdefault("hotkeys", {})              # macro name -> hotkey text
        self.data.setdefault("assign", {})               # game (account) -> its own macro
        self.stop_event = threading.Event()
        self.thread, self.hook, self.recorder, self.dead = None, None, None, False
        self._rows, self._game_rows, self._ids, self._assign_rows = [], [], {}, []
        self.load_failed = False
        self.macros = {}
        self._load()
        self.restart, self.urgent, self.last = set(), 0, None    # used by the action detector

        self.hk_var = tk.StringVar(value=app.cfg.get("hotkeys", {}).get("record", "F10"))
        self.hk_all = tk.StringVar(value=app.cfg.get("hotkeys", {}).get("assigned", ""))
        self.mode_var = tk.StringVar(value=self.data.get("mode", "all"))
        self.loop_var = tk.BooleanVar(value=self.data.get("loop", True))
        self.settle_var = tk.StringVar(value=self.data.get("settle", "3"))
        self.interrupt_var = tk.BooleanVar(value=self.data.get("interrupt", False))
        self.gap_var = tk.StringVar(value=self.data.get("gap", "1"))
        self.warmup_var = tk.StringVar(value=self.data.get("warmup", f"{LIFT_SETTLE:g}"))
        self.round_var = tk.StringVar(value=self.data.get("round", "5"))
        resume = self.data.get("resume", "continue")
        self.resume_var = tk.StringVar(value=next((t for t, v in RESUME_TEXT.items() if v == resume),
                                                  next(iter(RESUME_TEXT))))
        self.key_var = tk.StringVar()
        self.status = tk.StringVar(value="Ready")

        side, main = ui.page(self)

        box = ui.card(main, "1. Record", "Press the record hotkey in a game, do your moves, press it again. "
                                         "Only what you do in that game is recorded.")
        ui.toolbar(box, ("Record / stop recording", self.toggle_record, True))
        ttk.Label(box, textvariable=self.status, style="SideMuted.TLabel").pack(anchor="w", pady=(6, 0))

        box = ui.card(main, "2. Your macros", "Saved on this PC as soon as you record them.")
        self.list = tk.Listbox(box, height=5, selectmode="extended", exportselection=False, relief="flat", bg=ui.BG)
        self.list.pack(fill="x")
        self.list.bind("<<ListboxSelect>>", lambda e: self._on_pick())
        ui.toolbar(box, ("Rename...", self.rename), ("Delete", self.delete), ("Export...", self.export),
                   ("Import...", self.import_file))
        row = ttk.Frame(box, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 0))
        ttk.Label(row, text="Play hotkey for the highlighted one", style="Side.TLabel").pack(side="left")
        entry = ttk.Entry(row, textvariable=self.key_var, width=22, state="readonly")
        entry.pack(side="left", padx=6)
        entry.bind("<FocusIn>", lambda e: app.suspend_hotkeys())
        entry.bind("<FocusOut>", lambda e: app.apply_hotkeys())
        entry.bind("<KeyPress>", self._capture_key)
        ttk.Button(row, text="Clear", command=lambda: self.assign_hotkey("")).pack(side="left")

        box = ui.card(main, "3. Which games?")
        ttk.Radiobutton(box, text="Cycle through all open games", variable=self.mode_var, value="all",
                        style="Side.TRadiobutton").pack(anchor="w")
        ttk.Radiobutton(box, text="Cycle through the games selected below", variable=self.mode_var,
                        value="selected", style="Side.TRadiobutton").pack(anchor="w")
        self.games = tk.Listbox(box, height=5, selectmode="multiple", exportselection=False, relief="flat", bg=ui.BG)
        self.games.pack(fill="x", pady=(4, 0))
        self.games.bind("<<ListboxSelect>>", lambda e: self._save_games())

        box = ui.card(main, "4. A different macro per game (optional)",
                      "Highlight a macro in step 2, select one or more games here, then assign it.")
        self.assign_tree = ttk.Treeview(box, columns=("game", "macro"), show="headings", height=5,
                                        selectmode="extended")
        for col, text, width in (("game", "Game", 180), ("macro", "Its macro", 220)):
            self.assign_tree.heading(col, text=text)
            self.assign_tree.column(col, width=ui.px(self, width), anchor="w")
        self.assign_tree.pack(fill="x")
        ui.toolbar(box, ("Assign highlighted macro", self.assign_macro), ("Remove its macro", self.unassign_macro))

        box = ui.card(main, "5. Play", "Uses your mouse and keyboard. Pause/Break stops it.")
        ui.toolbar(box, ("Play highlighted", self.play, True), ("Play assigned", self.play_assigned, True),
                   ("Stop", self.stop_play))
        ttk.Label(box, text="Play highlighted: one macro on every chosen game. Play assigned: each chosen game "
                            "plays its own, and games without one are skipped.",
                  style="SideMuted.TLabel", justify="left", wraplength=ui.px(main, 500)).pack(anchor="w", pady=(4, 0))
        self.log_box = tk.Text(box, height=6, state="disabled", wrap="word", relief="flat", bg=ui.BG)
        self.log_box.pack(fill="x", pady=(8, 0))

        box = side.section("Other features")
        side.label(box, "When disconnect auto-click, Auto clicker, Auto keys, Anti-AFK or Discord alerts need "
                        "a game:", muted=True)
        side.radio(box, "Finish this game's macro first", self.interrupt_var, False)
        side.radio(box, "Pause the macro mid-run", self.interrupt_var, True)
        side.label(box, "Pausing mid-run: unstable results expected.", muted=True)
        side.entry(box, "Pause after they act (s)", self.settle_var, 5)
        side.combo(box, "After a pause", self.resume_var, RESUME_TEXT)

        box = side.section("Cycling")
        side.check(box, "Keep cycling until stopped", self.loop_var)
        side.entry(box, "Delay after lifting limits (s)", self.warmup_var, 5)
        side.entry(box, "Wait between games (s)", self.gap_var, 5)
        side.entry(box, "Wait between rounds (s)", self.round_var, 5)

        for var in (self.mode_var, self.loop_var, self.settle_var, self.gap_var, self.round_var, self.resume_var,
                    self.interrupt_var, self.warmup_var):
            var.trace_add("write", self._save_settings)
        self.hk = HotkeyListener(lambda hid: self.after(0, lambda: self._hotkey(hid)), self.log)
        self.hk.start(self._hotkey_specs())
        self._refresh()
        self._refresh_games()
        self._tick_job = self.after(3000, self._tick)

    # ---- saving
    def _load(self):
        if not os.path.exists(self.path):
            return
        try:
            self.macros = {m["name"]: m for m in read_macro_file(self.path)}
        except (OSError, ValueError) as e:                  # keep the damaged file; don't write over it
            self.load_failed = str(e)

    def _store(self):
        if self.load_failed:
            backup = self.path + ".damaged"
            try:
                os.replace(self.path, backup)
                self.log(f"The old macro file couldn't be read; it was kept as {backup}.")
            except OSError:
                pass
            self.load_failed = False
        try:
            write_macro_file(self.path, self.macros.values())
        except OSError as e:
            messagebox.showerror("Macros", f"Couldn't save the macros: {e}")

    def _save_settings(self, *_):
        self.data.update(mode=self.mode_var.get(), loop=bool(self.loop_var.get()), settle=self.settle_var.get(),
                         gap=self.gap_var.get(), round=self.round_var.get(), warmup=self.warmup_var.get(),
                         resume=RESUME_TEXT.get(self.resume_var.get(), "continue"), interrupt=bool(self.interrupt_var.get()))
        self.save_cfg(self.app.cfg)

    # ---- lists
    def _refresh(self, pick=None):
        keep = pick if pick is not None else self._highlighted()
        self._rows = list(self.macros)
        self.list.delete(0, "end")
        for i, name in enumerate(self._rows):
            key = self.data["hotkeys"].get(name)
            self.list.insert("end", f"{name}:  {describe(self.macros[name])}" + (f"   [{key}]" if key else ""))
            if name in keep:
                self.list.selection_set(i)
        self._on_pick()

    def _highlighted(self):
        return [self._rows[i] for i in self.list.curselection() if i < len(self._rows)]

    def _one(self):
        names = self._highlighted()
        if len(names) != 1:
            messagebox.showinfo("Macros", "Highlight one macro in the list first.")
            return None
        return names[0]

    def _on_pick(self):
        names = self._highlighted()
        self.key_var.set(self.data["hotkeys"].get(names[0], "") if len(names) == 1 else "")

    def _running(self):
        return {instance_key(pid, label): pid for pid, label in self.app.list_instances()}

    def _refresh_games(self):
        running = self._running()
        chosen = self.data.get("games", [])
        rows = list(running) + [k for k in chosen if k not in running]
        if rows == self._game_rows and getattr(self, "_game_open", None) == set(running):
            return
        self._game_rows, self._game_open = rows, set(running)
        self._fill_assign()
        self.games.delete(0, "end")
        for i, key in enumerate(rows):
            note = self.app.describe(key)
            self.games.insert("end", key + (f"  -  {note}" if note else "") + ("" if key in running else "  (closed)"))
            if key in chosen:
                self.games.selection_set(i)

    # ---- a macro per game
    def _fill_assign(self):
        running, assign = self._running(), self.data["assign"]
        keep = {self._assign_rows[int(i)] for i in self.assign_tree.selection() if int(i) < len(self._assign_rows)}
        self._assign_rows = list(running) + [k for k in assign if k not in running]
        self.assign_tree.delete(*self.assign_tree.get_children())
        for i, key in enumerate(self._assign_rows):
            note = self.app.describe(key)
            shown = key + (f"  -  {note}" if note else "") + ("" if key in running else "  (closed)")
            self.assign_tree.insert("", "end", iid=str(i), values=(shown, assign.get(key, "-")))
            if key in keep:
                self.assign_tree.selection_add(str(i))

    def _selected_for_assign(self):
        keys = [self._assign_rows[int(i)] for i in self.assign_tree.selection() if int(i) < len(self._assign_rows)]
        if not keys:
            messagebox.showinfo("Macros", "Select one or more games in the per-game list first.")
        return keys

    def assign_macro(self):
        name = self._one()
        keys = self._selected_for_assign() if name else []
        if keys:
            self.data["assign"].update({key: name for key in keys})
            self._assign_changed()

    def unassign_macro(self):
        keys = self._selected_for_assign()
        if keys:
            for key in keys:
                self.data["assign"].pop(key, None)
            self._assign_changed()

    def _assign_changed(self):
        self.save_cfg(self.app.cfg)
        self._fill_assign()
        if self.playing():
            self.log("Press Stop, then Play, to use the new assignments.")

    def _save_games(self):
        self.data["games"] = [self._game_rows[i] for i in self.games.curselection() if i < len(self._game_rows)]
        self.save_cfg(self.app.cfg)

    def _tick(self):
        if self.dead:
            return
        try:
            self._refresh_games()
            self._tick_job = self.after(3000, self._tick)
        except tk.TclError:
            pass

    # ---- hotkeys
    def _hotkey_specs(self):
        specs, self._ids = {}, {}
        wanted = [(1, None, self.hk_var.get()), (2, None, self.hk_all.get())]
        wanted += [(100 + n, name, text) for n, (name, text) in enumerate(self.data["hotkeys"].items())]
        for hid, name, text in wanted:
            parsed = parse_hotkey(text.strip()) if text.strip() else None
            if parsed:
                specs[hid] = (parsed[0], parsed[1], text.strip())
                self._ids[hid] = name
        return specs

    def _hotkey(self, hid):
        self.bell()
        if hid == 1:
            self.toggle_record()
        elif self.playing():
            self.stop_play()
        elif hid == 2:
            self.play_assigned()
        elif self._ids.get(hid) in self.macros:
            self.play(self._ids[hid])

    def hotkey_user(self, spec):
        """The macro that already uses this hotkey, or None."""
        return next((n for n, t in self.data["hotkeys"].items() if spec and t.lower() == spec.lower()), None)

    def _capture_key(self, event):
        action, spec = vision.hotkey_from_event(event)
        if action == "ignore":
            return "break"
        if action == "invalid" or spec.split("+")[-1].upper() == "PAUSE":
            self.status.set(f"{spec or 'Pause'} can't be used as a hotkey")
        else:
            vision.collect_hotkey(event.widget, spec if action == "set" else "",
                                  lambda text: self.assign_hotkey(text) and self.focus_set(), self.status.set)
        return "break"

    def assign_hotkey(self, spec):
        name = self._one()
        if not name:
            return False
        if spec:
            other = self.hotkey_user(spec)
            taken = other if other != name else None
            used = [v.get().lower() for v in self.app.hk_vars.values()]
            if taken or spec.lower() in used:
                messagebox.showinfo("Macros", f"{spec} is already used by {taken or 'another hotkey'}.")
                return False
            self.data["hotkeys"][name] = spec
        else:
            self.data["hotkeys"].pop(name, None)
        self.save_cfg(self.app.cfg)
        self._refresh([name])
        self.app.apply_hotkeys()
        return True

    # ---- record
    def toggle_record(self):
        if self.hook:
            self.stop_record()
        else:
            self.start_record()

    def start_record(self):
        if self.playing():
            self.status.set("Stop playback before recording.")
            return
        pids = [pid for pid, _label in self.app.list_instances()]
        if not pids:
            self.status.set("Open a game first.")
            self.bell()
            return
        parsed = parse_hotkey(self.hk_var.get().strip()) if self.hk_var.get().strip() else None
        keys = () if not parsed else ({v for _m, v in parsed[1]} if parsed[0] == vision.SEQUENCE else {parsed[1]})
        self.recorder = Recorder(set(keys))                      # the hotkey's own keys aren't recorded
        self.hook = InputHook(self.recorder, pids, lambda text: self.after(0, lambda: self._record_failed(text)))
        self.hook.start()
        self.status.set("RECORDING - do your moves in one game.")

    def _record_failed(self, text):
        self.hook = self.recorder = None
        self.status.set(text)

    def stop_record(self):
        hook, recorder, self.hook, self.recorder = self.hook, self.recorder, None, None
        in_game = bool(hook._target()) if hook.hwnd else False
        hook.stop()
        events, length = recorder.finish(time.monotonic() if in_game else None)
        if not events:
            self.status.set("Nothing was recorded. Click into a game before doing your moves.")
            return
        name = unique_name("Macro 1", self.macros) if "Macro 1" not in self.macros else \
            unique_name(f"Macro {len(self.macros) + 1}", self.macros)
        self.macros[name] = {"name": name, "length": length, "events": events}
        self._store()
        self._refresh([name])
        self.status.set(f"Saved '{name}': {describe(self.macros[name])}")

    # ---- manage
    def rename(self):
        old = self._one()
        if not old:
            return
        new = (simpledialog.askstring("Rename macro", f"New name for '{old}':", initialvalue=old, parent=self)
               or "").strip()[:60]
        if not new or new == old:
            return
        if new in self.macros:
            messagebox.showinfo("Macros", f"There is already a macro called '{new}'.")
            return
        self.macros = {(new if n == old else n): (dict(m, name=new) if n == old else m)
                       for n, m in self.macros.items()}
        if old in self.data["hotkeys"]:
            self.data["hotkeys"][new] = self.data["hotkeys"].pop(old)
            self.save_cfg(self.app.cfg)
            self.app.apply_hotkeys()
        self.data["assign"] = {k: (new if n == old else n) for k, n in self.data["assign"].items()}
        self.save_cfg(self.app.cfg)
        self._store()
        self._refresh([new])
        self._fill_assign()

    def delete(self):
        names = self._highlighted()
        if not names or not messagebox.askyesno("Macros", f"Delete {', '.join(names)}?"):
            return
        for name in names:
            self.macros.pop(name, None)
            self.data["hotkeys"].pop(name, None)
        self.data["assign"] = {k: n for k, n in self.data["assign"].items() if n not in names}
        self.save_cfg(self.app.cfg)
        self._store()
        self._refresh([])
        self._fill_assign()
        self.app.apply_hotkeys()

    def export(self):
        names = self._highlighted() or list(self.macros)
        if not names:
            messagebox.showinfo("Macros", "Record a macro first.")
            return
        path = filedialog.asksaveasfilename(title="Export macros", defaultextension=".json",
                                            initialfile="multirbx_macros.json",
                                            filetypes=[("MultiRBX macros", "*.json")])
        if not path:
            return
        try:
            write_macro_file(path, [self.macros[n] for n in names])
        except OSError as e:
            messagebox.showerror("Macros", f"Couldn't export: {e}")
            return
        self.log(f"Exported {len(names)} macro(s) to {path}")

    def import_file(self):
        path = filedialog.askopenfilename(title="Import macros", filetypes=[("MultiRBX macros", "*.json")])
        if not path:
            return
        try:
            found = read_macro_file(path)
        except (OSError, ValueError, RecursionError) as e:
            messagebox.showerror("Macros", f"Couldn't import: {e}")
            return
        names = []
        for macro in found:
            name = unique_name(macro["name"], self.macros)
            self.macros[name] = dict(macro, name=name)
            names.append(name)
        if names:
            self._store()
            self._refresh(names)
        self.log(f"Imported {len(names)} macro(s). Only play macros from people you trust.")

    # ---- play
    def playing(self):
        return bool(self.thread and self.thread.is_alive())

    def _settings(self):
        def seconds(var, default):
            try:
                return min(3600.0, max(0.0, float(var.get().strip().replace(",", "."))))
            except ValueError:
                return default
        return {"mode": self.mode_var.get(), "loop": bool(self.loop_var.get()), "games": list(self.data.get("games", [])),
                "settle": seconds(self.settle_var, 3.0), "gap": seconds(self.gap_var, 1.0),
                "round": seconds(self.round_var, 5.0), "warmup": seconds(self.warmup_var, LIFT_SETTLE),
                "resume": RESUME_TEXT.get(self.resume_var.get(), "continue"),
                "interrupt": bool(self.interrupt_var.get())}

    def play(self, name=None):
        if not self._ready_to_play():
            return
        name = name or self._one()
        if not name:
            return
        st = self._settings()
        if st["mode"] == "selected" and not st["games"]:
            messagebox.showinfo("Macros", "Select at least one game under 'Which games?'.")
            return
        self._launch(dict(self.macros[name]), st)

    def play_assigned(self):
        """Each game plays the macro assigned to it."""
        if not self._ready_to_play():
            return
        st = self._settings()
        per_game = {key: dict(self.macros[name]) for key, name in self.data["assign"].items()
                    if name in self.macros and (st["mode"] == "all" or key in st["games"])}
        if not per_game:
            messagebox.showinfo("Macros", "None of the chosen games has a macro assigned. See step 4.")
            return
        self._launch(None, st, per_game)

    def _ready_to_play(self):
        if self.hook:
            self.status.set("Stop recording before playing.")
            return False
        if self.playing():
            self.log("Already playing.")
            return False
        return True

    def action_starting(self, pid):
        """An action wants this game: step aside for it, then play this game's macro from the start."""
        self.urgent += 1
        if self.playing():
            self.restart.add(pid)

    def action_finished(self, ran):
        self.urgent = max(0, self.urgent - 1)
        # a macro that already finished is started again; one you stopped (stop_event set) stays stopped
        if ran and self.last and not self.dead and not self.playing() and not self.stop_event.is_set():
            self._launch(*self.last)

    def _launch(self, macro, st, per_game=None):
        self.last = (macro, st, per_game)
        self.restart.clear()
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(macro, st, self.stop_event, per_game), daemon=True)
        self.thread.start()

    def stop_play(self):
        self.stop_event.set()

    def _run(self, macro, st, stop, per_game=None):
        say = self._say
        try:
            while not stop.is_set():
                games = [(pid, label) for pid, label in self.app.list_instances()
                         if (st["mode"] == "all" or instance_key(pid, label) in st["games"])
                         and (per_game is None or instance_key(pid, label) in per_game)
                         and not COORD.is_disconnected(pid)]
                if not games:
                    self.log("No open game to play on.")
                    if not st["loop"]:
                        break
                for n, (pid, label) in enumerate(games):
                    if n and stop.wait(st["gap"]):
                        break
                    mine = macro if per_game is None else per_game[instance_key(pid, label)]
                    why = self._turn(pid, mine, st, stop)
                    if why == "stopped":
                        break
                    self.log(f"{instance_key(pid, label)}: " + (why or f"played '{mine['name']}'"))
                if not st["loop"] or stop.wait(max(1.0, st["round"])):
                    break
        except Exception as e:
            self.log(f"Playback stopped: {e}")
        say("Stopped." if stop.is_set() else "Finished.")

    def _turn(self, pid, macro, st, stop):
        """One game's turn, with its CPU/RAM limits lifted while it lasts."""
        if not wait_for_quiet(stop, st["settle"], self._say):
            return "stopped"
        try:
            if self.app.lift_limits(pid):
                stop.wait(st["warmup"])                     # give the game time to speed up again
            self.restart.discard(pid)                       # a new turn starts at the beginning anyway
            return play_on(pid, macro, stop, st["settle"], st["resume"], self._say, st["interrupt"],
                           urgent=lambda: self.urgent > 0,
                           restart_now=lambda: pid in self.restart and not self.restart.discard(pid))
        finally:
            self.app.restore_limits(pid)

    # ---- messages (safe from any thread)
    def _say(self, text):
        try:
            self.after(0, lambda: self.status.set(text))
        except (tk.TclError, RuntimeError):
            pass

    def log(self, msg):
        def add():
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
            self.after(0, add)
        except (tk.TclError, RuntimeError):
            pass

    def shutdown(self):
        """App closing: stop, and give playback a moment to let go of any held key."""
        self.dead = True
        self.stop_event.set()
        if self.hook:
            self.hook.stop()
            self.hook = None
        if self.thread:
            self.thread.join(1.5)
        self.hk.stop()
