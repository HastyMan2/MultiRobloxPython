"""Action detector: when a saved picture shows up in a game, replay recorded movements on that game."""
import base64
import json
import os
import threading
import time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import cv2
import numpy as np

import macro_recorder as mr
from event_detector import InstancePicker, ShotPicker
from vision import COORD, abort_pressed, capture, find_hwnd, find_template, instance_key

PRIORITY = 1.5          # after the disconnect detector (1), before the clickers and macros


class ActionTab(ttk.Frame):
    def __init__(self, parent, app, data_dir):
        super().__init__(parent)
        self.app, self.path = app, os.path.join(data_dir, "actions.json")
        data = self._load()
        self.actions = data.get("actions", [])
        self.stop_event, self.thread, self.hook, self.recorder = threading.Event(), None, None, None
        self.match_var = tk.StringVar(value=data.get("match", "0.85"))
        self.every_var = tk.StringVar(value=data.get("every", "2"))
        self.cool_var = tk.StringVar(value=data.get("cooldown", "15"))
        self.restart_var = tk.BooleanVar(value=data.get("restart", True))

        self.tree = ttk.Treeview(self, columns=("on", "picture", "moves", "games"), height=7)
        for col, text, width in (("#0", "Action", 160), ("on", "On", 40), ("picture", "Picture", 70),
                                 ("moves", "Movements", 130), ("games", "Games", 200)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width)
        self.tree.pack(fill="x", padx=8, pady=8)
        self.rec_button = self._buttons((("New...", self.new), ("Set picture...", self.set_picture),
                                         ("Record movements", self.toggle_record)))[2]
        self._buttons((("Games...", self.choose_games), ("On / off", self.toggle_on), ("Delete", self.delete)))
        opts = ttk.Frame(self)
        opts.pack(fill="x", padx=8, pady=6)
        for text, var in (("Match (0-1)", self.match_var), ("Check every (s)", self.every_var),
                          ("Cooldown per game (s)", self.cool_var)):
            ttk.Label(opts, text=text).pack(side="left")
            ttk.Entry(opts, textvariable=var, width=6).pack(side="left", padx=(4, 14))
        ttk.Checkbutton(self, text="Restart the macro afterwards", variable=self.restart_var,
                        command=self._save).pack(anchor="w", padx=8)
        self._buttons((("Start watching", self.start), ("Stop", self.stop)))
        self.status = tk.StringVar(value="Stopped.")
        ttk.Label(self, textvariable=self.status, wraplength=600).pack(anchor="w", padx=8, pady=6)
        self._refresh()

    def _buttons(self, items):
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=8, pady=2)
        made = [ttk.Button(bar, text=text, command=command) for text, command in items]
        for button in made:
            button.pack(side="left", padx=(0, 6))
        return made

    # ---- storage
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            try:
                os.replace(self.path, self.path + ".bak")        # never overwrite a file we couldn't read
            except OSError:
                pass
            return {}

    def _save(self):
        data = {"actions": self.actions, "match": self.match_var.get(), "every": self.every_var.get(),
                "cooldown": self.cool_var.get(), "restart": bool(self.restart_var.get())}
        try:
            with open(self.path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(self.path + ".tmp", self.path)
        except OSError as e:
            self.status.set(f"Couldn't save: {e}")

    def _refresh(self, pick=None):
        pick = pick if pick is not None else self._index()
        self.tree.delete(*self.tree.get_children())
        for i, a in enumerate(self.actions):
            self.tree.insert("", "end", iid=str(i), text=a["name"], values=(
                "yes" if a["on"] else "no", "set" if a.get("png") else "-",
                f"{a['length']:.1f}s" if a.get("events") else "-", ", ".join(a["games"]) or "All games"))
        if pick is not None and pick < len(self.actions):
            self.tree.selection_set(str(pick))

    def _index(self):
        picked = self.tree.selection()
        return int(picked[0]) if picked else None

    def _one(self):
        """The highlighted action, if it can be edited right now."""
        i = self._index()
        if self.watching() or self.hook:
            self.status.set("Stop watching or recording first.")
        elif i is None:
            self.status.set("Click an action in the list first.")
        else:
            return self.actions[i]
        return None

    def _changed(self):
        self._save()
        self._refresh()

    # ---- editing
    def new(self):
        if self.watching() or self.hook:
            self.status.set("Stop watching or recording first.")
            return
        name = (simpledialog.askstring("New action", "Name:", parent=self) or "").strip()[:60]
        if name:
            self.actions.append({"name": name, "on": True, "games": []})
            self._save()
            self._refresh(len(self.actions) - 1)

    def delete(self):
        a = self._one()
        if a and messagebox.askyesno("Action detector", f"Delete '{a['name']}'?"):
            self.actions.remove(a)
            self._changed()

    def toggle_on(self):
        a = self._one()
        if a:
            a["on"] = not a["on"]
            self._changed()

    def choose_games(self):
        a = self._one()
        if a:
            def done(keys):
                a["games"] = list(keys or [])
                self._changed()
            InstancePicker(self, self.app, a["games"], done).title("Games for this action (none = all)")

    def set_picture(self):
        a = self._one()
        if not a:
            return

        def done(crop, ref):
            ok, buf = cv2.imencode(".png", crop)
            if ok:
                a["png"] = base64.b64encode(buf.tobytes()).decode()
                a["ref_w"] = int(ref[0]) if ref else 0
                self._changed()
        ShotPicker(self, self.app, "bg", done)

    def toggle_record(self):
        if self.hook:
            hook, recorder, a = self.hook, self.recorder, self.recording
            self.hook = self.recorder = None
            in_game = bool(hook._target()) if hook.hwnd else False
            hook.stop()
            events, length = recorder.finish(time.monotonic() if in_game else None)
            self.rec_button.configure(text="Record movements")
            if events:
                a["events"], a["length"] = events, length
                self._changed()
                self.status.set("Movements saved.")
            else:
                self.status.set("Nothing was recorded. Click into a game before doing your moves.")
            return
        a = self._one()
        macros = getattr(self.app, "macros", None)
        if not a:
            return
        if macros and (macros.playing() or macros.hook):
            self.status.set("Stop the macro first.")
            return
        pids = [pid for pid, _label in self.app.list_instances()]
        if not pids:
            self.status.set("Open a game first.")
            return
        self.recording, self.recorder = a, mr.Recorder(())
        self.hook = mr.InputHook(self.recorder, pids, lambda text: self.after(0, lambda: self._say(text)))
        self.hook.start()
        self.rec_button.configure(text="Stop recording")
        self.status.set("RECORDING - do your moves in one game, then press Stop recording.")

    # ---- watching
    def watching(self):
        return bool(self.thread and self.thread.is_alive())

    def start(self):
        if self.watching() or self.hook:
            return

        def number(var, default, low):
            try:
                return max(low, float(var.get().replace(",", ".")))
            except ValueError:
                return default
        ready = []
        for a in self.actions:
            if a["on"] and a.get("png") and a.get("events"):
                img = cv2.imdecode(np.frombuffer(base64.b64decode(a["png"]), np.uint8), cv2.IMREAD_COLOR)
                if img is not None:
                    ready.append(dict(a, tmpl=img))
        if not ready:
            self.status.set("Give at least one switched-on action a picture and recorded movements.")
            return
        self._save()
        settings = (ready, min(1.0, number(self.match_var, 0.85, 0.3)), number(self.every_var, 2.0, 0.5),
                    number(self.cool_var, 15.0, 0.0), bool(self.restart_var.get()))
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._watch, args=settings + (self.stop_event,), daemon=True)
        self.thread.start()
        self.status.set("Watching...")

    def stop(self):
        self.stop_event.set()

    def _say(self, text):
        try:
            self.after(0, lambda: self.status.set(text))
        except (tk.TclError, RuntimeError):
            pass

    def _watch(self, actions, match, every, cooldown, restart, stop):
        last = {}                                        # (game, action) -> when it last ran
        while not stop.is_set() and not abort_pressed():
            for pid, label in self.app.list_instances():
                key, frame = instance_key(pid, label), None
                for n, a in enumerate(actions):
                    if stop.is_set() or COORD.is_disconnected(pid):
                        break
                    if (a["games"] and key not in a["games"]) or time.time() - last.get((key, n), 0) < cooldown:
                        continue
                    try:
                        if frame is None:
                            frame = capture(find_hwnd(pid), "bg")
                        hit = find_template(frame, a["tmpl"], a.get("ref_w", 0))
                        if hit and hit[2] >= match:
                            self._say(f"{key}: saw '{a['name']}', playing its movements")
                            why = self._act(pid, a, restart, stop)
                            last[(key, n)] = time.time()
                            self._say(f"{key}: " + (why or f"finished '{a['name']}'"))
                            break                        # the picture is out of date now
                    except Exception as e:
                        self._say(f"{key}: {e}")
                        break
            stop.wait(every)
        self._say("Stopped.")

    def _act(self, pid, action, restart, stop):
        macros = getattr(self.app, "macros", None)
        if macros and macros.hook:
            return "skipped while a macro is being recorded"
        if macros and restart:
            macros.action_starting(pid)                  # the macro steps aside and will start over
        done = False
        try:
            if self.app.lift_limits(pid):
                stop.wait(macros._settings()["warmup"] if macros else 1.0)
            why = mr.play_on(pid, action, stop, 0, "restart", self._say, False, priority=PRIORITY)
            done = why is None
            return why
        finally:
            self.app.restore_limits(pid)
            if macros and restart:
                self.after(0, lambda: macros.action_finished(done))

    def shutdown(self):
        self.stop_event.set()
        if self.hook:
            self.hook.stop()
            self.hook = None
        if self.thread:
            self.thread.join(1.5)
