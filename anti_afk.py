"""
Anti-AFK for MultiRBX. Every so often it brings each open game forward for a moment, clicks (or just moves the
mouse to) the spot you chose, then gives your window and cursor back. It lives on the Disconnect alerts page
but runs whether or not disconnect alerts are switched on.
"""
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import ui
import vision
from vision import (COORD, HotkeyListener, abort_pressed, client_size, find_hwnd, focus_begin, focus_end,
                    parse_hotkey)

PRIORITY = 4            # disconnect detector and both clickers get the mouse first
MIN_MINUTES = 0.25


def parse_minutes(text):
    """'15' -> 15.0 minutes. ValueError if it isn't a number of at least MIN_MINUTES."""
    value = float(str(text).strip().replace(",", "."))
    if not MIN_MINUTES <= value <= 24 * 60:
        raise ValueError(text)
    return value


def visit(pid, spot, click, stop):
    """One brief focus of one game. -> None if it worked, otherwise why not."""
    hwnd = find_hwnd(pid)
    if not hwnd:
        return "its window wasn't found"
    if not COORD.acquire(PRIORITY, stop):
        return "stopped"
    try:
        state = focus_begin(hwnd)
        try:
            if vision.user32.GetForegroundWindow() != hwnd:       # never click whatever else is on top
                return "Windows didn't let it come to the front"
            w, h = client_size(hwnd)
            x, y = spot[0] * w, spot[1] * h
            done = vision.click_in_focus(hwnd, x, y) if click else vision.move_in_focus(hwnd, x, y)
            if not done:
                return "the cursor wouldn't go to the spot"
            time.sleep(0.2)
        finally:
            focus_end(state, hwnd)
    finally:
        COORD.release()
    return None


class AntiAfk(ttk.Frame):
    def __init__(self, parent, app, save_cfg):
        super().__init__(parent)
        self.app, self.save_cfg = app, save_cfg
        data = app.cfg.setdefault("anti_afk", {})
        self.spot = data.get("spot")
        self.stop_event, self.thread = None, None
        self.snap = {}                       # what the worker thread reads (it must not touch Tk variables)

        self.min_var = tk.StringVar(value=data.get("minutes", "15"))
        self.click_var = tk.BooleanVar(value=data.get("click", True))
        self.hk_var = tk.StringVar(value=app.cfg.get("hotkeys", {}).get("afk", "F2"))
        self.status = tk.StringVar(value="Off")
        self.spot_text = tk.StringVar()

        box = ui.card(self, "Anti-AFK", "Briefly focuses each open game so Roblox doesn't kick you for being idle "
                                        "(it does that after 20 minutes). Works even with disconnect alerts off.")
        row = ttk.Frame(box, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 4))
        ttk.Label(row, text="Every (minutes)", style="Side.TLabel").pack(side="left")
        ttk.Entry(row, textvariable=self.min_var, width=6).pack(side="left", padx=6)
        ttk.Checkbutton(row, text="Left click at the spot", variable=self.click_var,
                        style="Side.TCheckbutton").pack(side="left", padx=10)
        ttk.Label(row, textvariable=self.spot_text, style="SideMuted.TLabel").pack(side="left", padx=10)
        ui.toolbar(box, ("Start", self.start, True), ("Stop", self.stop), ("Set spot...", self.set_spot))
        ttk.Label(box, textvariable=self.status, style="SideMuted.TLabel").pack(anchor="w", pady=(6, 0))

        for var in (self.min_var, self.click_var):
            var.trace_add("write", self._changed)
        self._changed()
        self.hk = HotkeyListener(lambda _hid: self.after(0, self.toggle), self.say)
        self.hk.start(self._hotkey_specs())

    # ---- settings
    def _hotkey_specs(self):
        text = self.hk_var.get().strip()
        parsed = parse_hotkey(text) if text else None
        return {1: (parsed[0], parsed[1], text)} if parsed else {}

    def _changed(self, *_):
        data = self.app.cfg.setdefault("anti_afk", {})
        data.update(minutes=self.min_var.get(), click=bool(self.click_var.get()), spot=self.spot)
        self.save_cfg(self.app.cfg)
        try:
            self.snap["minutes"] = parse_minutes(self.min_var.get())
        except ValueError:
            pass                                             # half-typed: keep the last good value
        self.snap.update(click=data["click"], spot=self.spot)
        self.spot_text.set(f"Spot: {self.spot[0]:.0%} across, {self.spot[1]:.0%} down" if self.spot
                           else "Spot: not set")

    def set_spot(self):
        running = self.app.list_instances()
        if not running:
            messagebox.showinfo("Anti-AFK", "Open a game first, so there is a picture to pick the spot on.")
            return
        pid, label = running[0]
        try:
            from key_clicker import SpotPicker
            picker = SpotPicker(self, self.app, pid, label, "bg", self.spot, self._spot_saved)
            picker.title(f"Anti-AFK spot - {label}")
        except Exception as e:
            messagebox.showerror("Anti-AFK", f"Couldn't open the spot picker: {e}")

    def _spot_saved(self, spot):
        self.spot = list(spot)
        self._changed()

    # ---- running
    def say(self, text):
        """Safe to call from any thread."""
        self.after(0, lambda: self.status.set(text))

    def running(self):
        return self.stop_event is not None and not self.stop_event.is_set()

    def toggle(self):
        self.stop() if self.running() else self.start()

    def start(self):
        if self.running():
            return
        try:
            self.snap["minutes"] = parse_minutes(self.min_var.get())
        except ValueError:
            self.status.set(f"Enter the minutes as a number, at least {MIN_MINUTES}.")
            self.bell()
            return
        if not self.spot:
            self.status.set("Press 'Set spot...' first.")
            self.bell()
            return
        self.stop_event = threading.Event()
        self.status.set("On")
        self.thread = threading.Thread(target=self._run, args=(self.stop_event,), daemon=True)
        self.thread.start()

    def stop(self):
        if self.running():
            self.stop_event.set()
            self.status.set("Off")

    def _run(self, stop):
        while not stop.is_set():
            try:
                self._round(stop)
            except Exception as e:
                self.say(f"On, but the last round failed: {e}")
            last = time.time()
            while not stop.is_set() and time.time() - last < self.snap["minutes"] * 60:
                if abort_pressed():
                    stop.set()
                    self.say("Off (stopped with Pause/Break)")
                stop.wait(0.2)

    def _round(self, stop):
        done, failed = 0, []
        for pid, label in self.app.list_instances():
            if abort_pressed():
                stop.set()
                self.say("Off (stopped with Pause/Break)")
            if stop.is_set():
                return
            if COORD.is_disconnected(pid):
                continue
            why = visit(pid, self.snap["spot"], self.snap["click"], stop)
            if why is None:
                done += 1
            elif why != "stopped":
                failed.append(f"{label}: {why}")
        if not stop.is_set():
            note = f"On. {time.strftime('%H:%M')}: visited {done} game(s)"
            self.say(note + (". " + "; ".join(failed) if failed else "."))
