"""Phone remote: a small web page served to paired phones on a private network. Off by default."""
import ctypes
import hashlib
import ipaddress
import json
import queue
import secrets
import socket
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tkinter import messagebox, simpledialog, ttk
from urllib.parse import parse_qs, urlsplit

import mirror
import ui

PORT = 8765
CODE_SECONDS, CODE_TRIES = 300, 5
KEYS = {"W": 0x57, "A": 0x41, "S": 0x53, "D": 0x44, "Space": 0x20, "E": 0x45, "1": 0x31, "2": 0x32, "3": 0x33,
        "Enter": 0x0D, "Esc": 0x1B, "Tab": 0x09, "Backspace": 0x08}
# this PC, home networks and Tailscale (100.64/10). Anything else is refused, even if a router forwards it.
PRIVATE = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                             "169.254.0.0/16", "100.64.0.0/10")]


def is_private(ip):
    return any(ipaddress.ip_address(ip) in net for net in PRIVATE)


def addresses():
    found = set()
    try:
        found.update(i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET))
    except OSError:
        pass
    return sorted(ip for ip in found if is_private(ip) and not ip.startswith(("127.", "169.254.")))


def keep_cookie(token):
    return f"mrbx={token}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict"


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def quietly(fn):
    """Run something from the PC app, collecting its pop-ups: nobody is at the PC to close them."""
    said, names = [], ("showinfo", "showwarning", "showerror")
    old = {n: getattr(messagebox, n) for n in names}
    try:
        for n in names:
            setattr(messagebox, n, lambda _title=None, message="", **_kw: said.append(str(message)))
        fn()
    except Exception as e:
        said.append(str(e))
    finally:
        for n, original in old.items():
            setattr(messagebox, n, original)
    return said


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False      # on Windows, reuse would let two programs share the port


class RemoteTab(ttk.Frame):
    def __init__(self, parent, app, save_cfg, find_window):
        super().__init__(parent)
        self.app, self.save_cfg, self.find_window = app, save_cfg, find_window
        self.data = app.cfg.setdefault("remote", {"on": False, "phones": []})
        self.server, self.code = None, None          # code: [digits, expires, tries left]
        self.jobs, self.shot_lock = queue.Queue(), threading.Lock()

        box = ui.card(self, "Phone remote", "Open the address in your phone's browser. Works on your home Wi-Fi "
                                            "or over Tailscale. Don't forward this port on your router.")
        self.on_var = tk.BooleanVar(value=self.data["on"])
        ttk.Checkbutton(box, text="Turn this on", variable=self.on_var, command=self.toggle).pack(anchor="w")
        self.info = tk.StringVar(value="Off.")
        ttk.Label(box, textvariable=self.info, style="SideMuted.TLabel", justify="left").pack(anchor="w", pady=6)

        box = ui.card(self, "Paired phones", "A code works once, for 5 minutes.")
        self.code_var = tk.StringVar()
        ttk.Label(box, textvariable=self.code_var, style="SideMuted.TLabel",
                  font=("TkDefaultFont", 18, "bold")).pack(anchor="w")
        self.tree = ttk.Treeview(box, columns=("name", "role", "added"), show="headings", height=5)
        for column, title in (("name", "Phone"), ("role", "Access"), ("added", "Paired on")):
            self.tree.heading(column, text=title)
        self.tree.pack(fill="x")
        ui.toolbar(box, ("Pair a phone", self.new_code, True), ("Make or unmake admin", self.flip_admin),
                   ("Remove selected", self.remove))
        self._list()
        self.after(100, self._pump)
        if self.data["on"]:
            self.toggle()

    # ---- PC side
    def toggle(self):
        self.shutdown()
        on = self.on_var.get()
        if on:
            try:
                self.server = Server(("0.0.0.0", PORT), Handler)
            except OSError as e:
                self.info.set(f"Couldn't start on port {PORT}: {e}")
                self.on_var.set(False)
                on = False
            else:
                self.server.tab = self
                threading.Thread(target=self.server.serve_forever, daemon=True).start()
                urls = [f"http://{ip}:{PORT}" + ("   (Tailscale)" if ipaddress.ip_address(ip) in PRIVATE[-1] else "")
                        for ip in addresses()]
                self.info.set("On. Open one of these on your phone:\n" + "\n".join(urls or ["No network found."])
                              + "\nIf Windows asks, allow Python on private networks only.")
        else:
            self.info.set("Off.")
        self.data["on"] = on
        self.save_cfg(self.app.cfg)
        self.app.mark_page("Phone remote", on)

    def shutdown(self):
        self.code = None
        self.code_var.set("")
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def new_code(self):
        if not self.server:
            self.code_var.set("Turn the remote on first.")
            return
        self.code = [f"{secrets.randbelow(10 ** 6):06d}", time.time() + CODE_SECONDS, CODE_TRIES]
        self.code_var.set(f"Code: {self.code[0]}")
        return self.code[0]

    def _list(self):
        self.tree.delete(*self.tree.get_children())
        for phone in self.data["phones"]:
            self.tree.insert("", "end", iid=phone["hash"], values=(phone["name"], "Admin" if phone.get("admin") else "Member",
                                                                    phone["added"]))

    def flip_admin(self):
        chosen = set(self.tree.selection())
        for phone in self.data["phones"]:
            if phone["hash"] in chosen:
                phone["admin"] = not phone.get("admin")
        self._changed()

    def is_admin(self, token):
        return any(p.get("admin") and p["hash"] == digest(token) for p in list(self.data["phones"]))

    def _changed(self):
        self.code = None                  # a code made before the change no longer counts
        self.code_var.set("")
        self.save_cfg(self.app.cfg)
        self._list()

    def remove(self):
        gone = set(self.tree.selection())
        self.data["phones"] = [p for p in self.data["phones"] if p["hash"] not in gone]
        self._changed()

    # ---- requests are answered on the Tk thread
    def ask(self, fn):
        job = {"fn": fn, "done": threading.Event(), "dead": False}
        self.jobs.put(job)
        if not job["done"].wait(5):
            job["dead"] = True                     # never run a tap late, after the phone gave up
            raise TimeoutError
        return job["out"]

    def _pump(self):
        self.after(100, self._pump)
        if self.code and time.time() > self.code[1]:
            self.code = None
            self.code_var.set("")
        while not self.jobs.empty():
            job = self.jobs.get()
            if not job["dead"]:
                job["out"] = job["fn"]()
                job["done"].set()

    def paired(self, token):
        return bool(token) and any(p["hash"] == digest(token) for p in list(self.data["phones"]))

    def pair(self, code, name):
        if not self.code or time.time() > self.code[1]:
            return None
        if not secrets.compare_digest(str(code).encode(), self.code[0].encode()):
            self.code[2] -= 1
            if not self.code[2]:
                self.code = None
                self.code_var.set("Too many wrong tries. Make a new code.")
            return None
        token = secrets.token_urlsafe(32)
        self.data["phones"].append({"hash": digest(token), "name": name, "added": time.strftime("%d %b %Y %H:%M")})
        self.code = None
        self.code_var.set(f"{name} paired.")
        self.save_cfg(self.app.cfg)
        self._list()
        return token

    # ---- what the phone can see and switch
    def controls(self):
        """id -> (title, running, start, stop, status variable or None). A feature that is off has running=None."""
        app, out = self.app, {}

        def thread_on(tab, thread="thread", flag="stop"):
            t = getattr(tab, thread)
            return bool(t and t.is_alive() and not getattr(tab, flag).is_set())

        def add(key, title, obj, running, start, stop):
            if obj is None:
                out[key] = (title, None, None, None, None)
            else:
                out[key] = (title, running(obj), getattr(obj, start), getattr(obj, stop),
                            getattr(obj, "status", None))

        watch, items, keys, events = (f.tab for f in app.features)
        add("afk", "Anti-AFK", app.afk, lambda o: o.running(), "start", "stop")
        add("macros", "Macros", app.macros, lambda o: o.playing(), "play_assigned", "stop_play")
        add("watch", "Disconnect alerts", watch, lambda o: thread_on(o, "det_thread", "det_stop"),
            "start_watch", "stop_watch")
        add("items", "Auto clicker", items, thread_on, "start", "stop_run")
        add("keys", "Auto keys", keys, thread_on, "start", "stop_run")
        add("events", "Discord alerts", events, thread_on, "start_watch", "stop_watch")
        add("actions", "Action detector", getattr(app, "actions", None), lambda o: o.watching(), "start", "stop")
        return out

    def state(self):
        app = self.app
        vision, watch = sys.modules.get("vision"), app.features[0].tab
        checking = bool(vision and watch and watch.det_thread and watch.det_thread.is_alive())
        games = []
        for pid in sorted(app.usage):
            link = "Connection not checked"
            if checking:
                link = "Disconnected" if vision.COORD.is_disconnected(pid) else "Connected"
            cpu, ram = app.usage[pid][:2]
            stats = f"CPU {cpu:.0f}%, RAM {ram:.0f} MB" + (f". Limit: {app.limits[pid]}" if pid in app.limits else "")
            row = str(pid)
            values = app.inst_tree.item(row, "values") if app.inst_tree.exists(row) else ()
            games.append({"pid": pid, "name": app.labels.get(pid, "Unnamed game"), "link": link, "stats": stats,
                          "label": app.labels.get(pid, ""), "note": values[2] if len(values) > 2 else ""})
        running = {g["name"] for g in games}
        macros = getattr(app.macros, "macros", {})
        return {"games": games, "launching": app.launching, "error": app.launch_error,
                "accounts": [{"name": a["name"], "open": a["name"] in running} for a in app.cfg.get("accounts", [])],
                "gpu": [bool(app.gpu_on.get()), app.gpu_max.get()],
                "place": app.place_var.get(), "link": app.code_var.get(),
                "controls": [{"id": k, "title": c[0], "on": c[1]} for k, c in self.controls().items()],
                "macros": sorted(macros)}

    def switch(self, key, on, macro):
        control = self.controls().get(key)
        if not control or control[1] is None:
            return {"error": "That feature is turned off on the PC."}
        _title, running, start, stop, status = control
        if running == on:
            return {}
        if not on:
            stop()
            return {}
        if key == "macros" and macro:
            if macro not in self.app.macros.macros:
                return {"error": "That macro no longer exists."}
            start = lambda: self.app.macros.play(macro)
        said = quietly(start)
        if self.controls()[key][1]:
            return {}
        return {"error": " ".join(said) or (status and status.get()) or "It didn't start. Check its page on the PC."}

    def manage(self, action, pid, values):
        """Run one of the Open games buttons on a game, using the values typed on the phone."""
        app, tree = self.app, self.app.inst_tree
        if action == "gpu" and len(values) == 2:
            percent = str(values[1]).strip()
            if not percent.isdigit() or not 5 <= int(percent) <= 100:
                return {"error": "Enter a GPU percentage from 5 to 100."}
            app.gpu_on.set(bool(values[0]))
            app.gpu_max.set(percent)
            app.cfg["gpu_limit_on"], app.cfg["gpu_limit"] = bool(values[0]), percent
            self.save_cfg(app.cfg)
            return {}
        pids = [str(p) for p in app.usage if pid in (p, "all") and tree.exists(str(p))]
        if not pids or (pid == "all" and action != "close"):
            return {"error": "That game has closed."}
        run = {"front": app.bring_instance_to_front, "close": app.kill_selected, "resize": app.resize_selected,
               "limits": app.apply_limits, "unlimit": app.clear_limits,
               "name": app.name_instance, "note": app.edit_instance_description}.get(action)
        fields = {"resize": (app.resize_w, app.resize_h), "limits": (app.cpu_lim, app.ram_lim)}.get(action, ())
        if not run or len(values) != len(fields):
            return {"error": "Bad request."}
        was, before = tree.selection(), [v.get() for v in fields]
        ask = simpledialog.askstring
        if action in ("name", "note"):            # these ask in a box on the PC: answer it with the phone's text
            if len(values) != 1:
                return {"error": "Bad request."}
            text, values = str(values[0]).strip()[:100], []
            simpledialog.askstring = lambda *_a, **_kw: text
        try:                                      # borrow the PC's selection and boxes, then put them back
            tree.selection_set(pids)
            for var, value in zip(fields, values):
                var.set(str(value))
            said = quietly(run)
        finally:
            simpledialog.askstring = ask
            for var, value in zip(fields, before):
                var.set(value)
            tree.selection_set([i for i in was if tree.exists(i)])
        if said:
            return {"error": " ".join(said)}
        return {"note": app.status.get().split("|")[-1].strip()} if action in ("front", "resize") else {}

    def launch(self, names, place, link):
        app = self.app
        if app.launching:
            return {"error": "Still launching. Wait for it to finish."}
        ids = [str(i) for i, a in enumerate(app.cfg.get("accounts", [])) if a["name"] in names]
        if not ids:
            return {"error": "Tick at least one account."}
        app.place_var.set(str(place).strip())
        app.code_var.set(str(link).strip())
        app.launch_error = ""
        app.acc_tree.selection_set(ids)
        said = quietly(app.launch_selected)
        return {"error": " ".join(said)} if said else {}

    def touch(self, pid, key, x, y, text=None):
        """A real click, key press or typed text in one game. The game stays in front, so a text box keeps focus."""
        import vision
        codes = []
        if text is not None:
            if not isinstance(text, str) or not 0 < len(text) <= 100:
                return {"error": "Type 1 to 100 characters."}
            for ch in text:                       # check everything before typing anything
                scan = vision.user32.VkKeyScanW(ord(ch)) & 0xFFFF if ord(ch) <= 0xFFFF else 0xFFFF
                if scan == 0xFFFF or scan >> 8 > 1:
                    return {"error": f"The PC's keyboard can't type {ch!r}. Nothing was sent."}
                codes.append((ch, scan >> 8, scan & 0xFF))
        elif key is None:
            x, y = float(x), float(y)
            if not (0 <= x <= 1 and 0 <= y <= 1):
                return {"error": "Bad request."}
        elif key not in KEYS:
            return {"error": "Bad request."}
        hwnd = self.find_window(pid)
        if not hwnd:
            return {"error": "That game has no window to control."}
        stop = threading.Event()
        timer = threading.Timer(4, stop.set)
        timer.start()
        got = vision.COORD.acquire(0, stop)        # ahead of the detectors and clickers
        timer.cancel()
        if not got:
            return {"error": "Another feature is using the mouse. Try again."}
        try:
            vision.focus_begin(hwnd)
            if vision.user32.GetForegroundWindow() != hwnd:      # never click or type into something else
                return {"error": "Windows wouldn't bring the game forward, so nothing was sent."}
            if codes:
                caps = vision.user32.GetKeyState(0x14) & 1
                for ch, shift, vk in codes:
                    if vision.user32.GetForegroundWindow() != hwnd or vision.abort_pressed():
                        return {"error": "Typing stopped partway: the game lost focus or Pause was pressed."}
                    if caps and ch.isalpha():
                        shift ^= 1
                    vision.press_keys_focused([(0x4 if shift else 0, vk)], hold=0.03, gap=0.04)
            elif key is not None:
                vision.press_keys_focused([(0, KEYS[key])], hold=0.4 if key in ("W", "A", "S", "D") else 0.06)
            else:
                r = wintypes.RECT()
                vision.user32.GetClientRect(hwnd, ctypes.byref(r))
                if not vision.click_in_focus(hwnd, x * (r.right - 1), y * (r.bottom - 1)):
                    return {"error": "The mouse couldn't be placed there. Is someone using the PC?"}
        finally:
            vision.COORD.release()
        return {}

    def picture(self, pid):
        import cv2
        import vision
        with self.shot_lock:                        # one capture at a time, so games stay smooth
            hwnd = self.find_window(pid)
            if not hwnd:
                raise RuntimeError("No window to show.")
            frame = vision.capture_printwindow(hwnd)
            h, w = frame.shape[:2]
            if w > 560:
                frame = cv2.resize(frame, (560, h * 560 // w), interpolation=cv2.INTER_AREA)
            return cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 60])[1].tobytes()


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *_):
        pass

    def send(self, code, body, kind="application/json", cookie=None):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                            ("X-Frame-Options", "DENY"), ("X-Content-Type-Options", "nosniff")):
            self.send_header(name, value)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def token(self):
        jar = SimpleCookie(self.headers.get("Cookie", ""))
        return jar["mrbx"].value if "mrbx" in jar else ""

    def paired(self):
        return self.server.tab.paired(self.token())

    def admin(self):
        return self.server.tab.is_admin(self.token())

    def do_GET(self):
        if not is_private(self.client_address[0]):
            return self.send(403, {"error": "Private network only."})
        url, tab = urlsplit(self.path), self.server.tab
        try:
            if url.path == "/":
                page = PAGE.replace("__NAV__", ui.NAV).replace("__ACCENT__", ui.ACCENT)
                return self.send(200, page.encode(), "text/html; charset=utf-8")
            if not self.paired():
                return self.send(401, {"error": "Pair this phone first."})
            if url.path == "/state":
                return self.send(200, {**tab.ask(tab.state), "admin": self.admin()})
            if url.path == "/ui":
                if not self.admin():
                    return self.send(403, {"error": "Admins only."})
                title = parse_qs(url.query).get("page", [""])[0]
                return self.send(200, tab.ask(lambda: {"pages": mirror.pages(tab.app), **(
                    mirror.snapshot(tab.app, title) if title in mirror.pages(tab.app) else {})}))
            if url.path == "/shot":
                pid = int(parse_qs(url.query)["pid"][0])
                if pid not in tab.ask(lambda: set(tab.app.usage)):     # only Roblox windows, never anything else
                    return self.send(404, {"error": "That game has closed."})
                return self.send(200, tab.picture(pid), "image/jpeg")
            self.send(404, {"error": "Not found."})
        except Exception as e:
            self.send(503, {"error": str(e) or "The PC is busy."})

    def do_POST(self):
        # the X-MRBX header can't be added by another website without permission, which is never given
        if not is_private(self.client_address[0]) or self.headers.get("X-MRBX") != "1":
            return self.send(403, {"error": "Refused."})
        tab = self.server.tab
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 16000:
                return self.send(400, {"error": "Bad request."})
            body = json.loads(self.rfile.read(size))
            if self.path == "/pair":
                agent = self.headers.get("User-Agent", "")
                name = next((n for n in ("iPhone", "iPad", "Android") if n in agent), "Browser")
                token = tab.ask(lambda: tab.pair(body.get("code", ""), name))
                if not token:
                    time.sleep(1)
                    return self.send(401, {"error": "Wrong or expired code. Make a new one on the PC."})
                return self.send(200, {"key": token}, cookie=keep_cookie(token))
            if self.path == "/login":                   # a paired phone signing itself back in
                jar = SimpleCookie(self.headers.get("Cookie", ""))
                for token in (str(body.get("key", "")), jar["mrbx"].value if "mrbx" in jar else ""):
                    if token and tab.paired(token):
                        return self.send(200, {"key": token}, cookie=keep_cookie(token))
                return self.send(401, {"error": "Pair this phone first."})
            if not self.paired():
                return self.send(401, {"error": "Pair this phone first."})
            gpu = self.path == "/game" and body.get("action") == "gpu"
            if (gpu or self.path in ("/ui", "/invite")) and not self.admin():
                return self.send(403, {"error": "Admins only."})
            if self.path == "/invite":
                code = tab.ask(tab.new_code)
                return self.send(200, {"code": code})
            if self.path == "/set":
                result = tab.ask(lambda: tab.switch(body.get("id"), bool(body.get("on")), body.get("macro")))
                return self.send(409 if result else 200, result)
            if self.path == "/ui":
                if body.get("page") not in tab.ask(lambda: mirror.pages(tab.app)):
                    return self.send(404, {"error": "No such page."})
                out, done = {}, threading.Event()

                def work():
                    out.update(mirror.act(tab.app, body["page"], body.get("id"), body.get("value"),
                                          body.get("yes", 0), body.get("answers", [])))
                    done.set()
                tab.ask(lambda: tab.after(0, work))
                done.wait(2.5)                  # still running means it opened a dialog: the phone shows it next
                return self.send(200, dict(out))
            if self.path == "/touch":
                pid = body.get("pid")
                if pid not in tab.ask(lambda: set(tab.app.usage)):
                    return self.send(404, {"error": "That game has closed."})
                result = tab.touch(pid, body.get("key"), body.get("x"), body.get("y"),
                                   body.get("text"))
                return self.send(409 if result else 200, result)
            if self.path in ("/game", "/launch"):
                if self.path == "/game":
                    work = lambda: tab.manage(body.get("action"), body.get("pid"), body.get("values", []))
                else:
                    work = lambda: tab.launch(body.get("names", []), body.get("place", ""), body.get("link", ""))
                result = tab.ask(work)
                return self.send(409 if "error" in result else 200, result)
            self.send(404, {"error": "Not found."})
        except Exception as e:
            self.send(503, {"error": str(e) or "The PC is busy."})


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<title>MultiRBX</title><style>
:root{--bg:#eef0f4;--card:#fff;--ink:#1b2030;--soft:#646b7d;--line:#d9dde6;color-scheme:light dark}
@media(prefers-color-scheme:dark){:root{--bg:#12151d;--card:#1c2130;--ink:#eceef4;--soft:#9aa2b5;--line:#2d3447}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.4 system-ui,sans-serif}
header{background:__NAV__;color:#fff;padding:calc(14px + env(safe-area-inset-top)) 16px 14px;font-weight:700}
main{max-width:640px;margin:auto;padding:0 12px calc(24px + env(safe-area-inset-bottom))}
h2{font-size:17px;margin:20px 4px 8px}.card{background:var(--card);border:1px solid var(--line);border-radius:10px}
.game{margin-bottom:10px;overflow:hidden}.keys button{flex:1;min-width:56px}.game button.shut{display:block;width:calc(100% - 24px);margin:8px 12px;color:#e5484d}.pad.keys input{flex:1;width:auto;min-width:160px}.game img.live{outline:3px solid __ACCENT__;outline-offset:-3px}
.game img{display:block;width:100%;min-height:90px;background:#000}
.game p{margin:0;padding:8px 12px;display:flex;justify-content:space-between;gap:8px}
.soft{color:var(--soft)}.bad{color:#e5484d;font-weight:700}
.row{display:flex;align-items:center;gap:10px;padding:10px 12px;border-top:1px solid var(--line)}
.row:first-child{border:0}.row span{flex:1}
button,input,select{font:inherit;min-height:44px;border-radius:8px;border:1px solid var(--line);padding:0 12px;
background:var(--card);color:var(--ink);max-width:100%}
button.go{background:__ACCENT__;border-color:__ACCENT__;color:#fff;min-width:80px}button:disabled{opacity:.45}
#pair{padding-top:20px}#pair input{width:100%;font-size:28px;letter-spacing:6px;text-align:center;margin:8px 0}
summary{padding:12px;cursor:pointer;font-weight:700}.pad{display:flex;flex-wrap:wrap;gap:8px;padding:0 12px 12px}
.pad input{width:100%}.pad .two{width:calc(50% - 4px)}.pad label{width:100%;min-height:32px}.pad label input{width:auto;min-height:0;margin-right:8px}
#full{padding:12px;display:flex;flex-direction:column;gap:8px}#full p{margin:0}#full input:not([type=checkbox]),#full select{width:100%}
#full .sel{background:__ACCENT__;color:#fff}#full button{text-align:left}#full pre{margin:0;white-space:pre-wrap;font-size:12px;max-height:200px;overflow:auto}
#msg{position:sticky;top:0;z-index:1;background:#8a2b2e;color:#fff;padding:10px 16px}[hidden]{display:none!important}
</style></head><body><header>MultiRBX</header><div id="msg" role="alert" hidden></div><main>
<section id="pair" hidden><p>On the PC, open Phone remote and press "Pair a phone". Type the code here.</p>
<input id="code" inputmode="numeric" maxlength="6" autocomplete="one-time-code" aria-label="Pairing code">
<button class="go" id="send">Pair</button></section>
<section id="app" hidden><h2>Launch</h2><details class="card"><summary id="lsum">Launch accounts</summary><div class="pad">
<div id="accounts" style="width:100%"></div><input id="place" inputmode="numeric" placeholder="Place ID" aria-label="Place ID">
<input id="link" placeholder="Private server link code (optional)" aria-label="Link code"></div></details>
<h2>Games</h2><div id="games"></div><p class="soft" id="closed"></p>
<h2>Controls</h2><div class="card" id="controls"></div>
<div class="admin" hidden><h2>Invite someone</h2><div class="card pad" style="padding-top:12px"><button id="invite">Make a pair code</button>
<p id="invited" style="margin:0"></p></div></div>
<div class="admin" hidden><h2>GPU limit</h2><div class="card"><div class="row"><span><label><input type="checkbox" id="gpuon"> Limit games that use the GPU</label></span>
<input id="gpumax" inputmode="numeric" aria-label="GPU percent" style="width:72px">%</div></div></div><div class="admin" hidden><h2>All settings</h2><select id="page" style="width:100%" aria-label="Page"><option value="">Choose a page</option></select>
<div class="card" id="full" style="margin-top:8px" hidden></div></div></section></main><script>
const $=s=>document.querySelector(s),games=new Map(),rows=new Map();
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;return e}
async function api(path,body){
const r=await fetch(path,body?{method:'POST',headers:{'X-MRBX':'1'},body:JSON.stringify(body)}:{});
const j=await r.json();if(!r.ok){if(r.status==401)show(false);throw Error(j.error)}return j}
function show(paired){$('#app').hidden=!paired;$('#pair').hidden=paired}
let timer;function say(text){const m=$('#msg');m.textContent=text;m.hidden=false;clearTimeout(timer);
timer=setTimeout(()=>m.hidden=true,6000)}
function act(text,fn,sure){const b=el('button',null,text);let armed;
b.onclick=async()=>{if(sure&&!armed){armed=setTimeout(()=>{armed=0;b.textContent=text},3000);b.textContent='Tap again to '+sure;return}
clearTimeout(armed);armed=0;b.textContent=text;b.disabled=true;
try{const r=await fn();if(r.note)say(r.note)}catch(e){say(e.message)}b.disabled=false;state()};return b}
const game=(action,pid,...values)=>api('/game',{action,pid,values});
function box(hint,value){const i=el('input','two');i.inputMode='numeric';i.placeholder=i.ariaLabel=hint;i.value=value;return i}
const touch=(pid,more)=>api('/touch',{pid,...more});
function controlsFor(pid,img){const p=el('div','pad keys'),tap=el('button',null,'Tap to click: off');
tap.onclick=()=>{const on=img.classList.toggle('live');tap.textContent='Tap to click: '+(on?'on':'off')};p.append(tap);
for(const k of ['W','A','S','D','Space','E','1','2','3','Enter','Esc','Tab','Backspace']){const b=el('button',null,k);
b.onclick=async()=>{b.disabled=true;try{await touch(pid,{key:k})}catch(e){say(e.message)}b.disabled=false};p.append(b)}
const words=el('input'),type=el('button','go','Type');words.placeholder=words.ariaLabel='Words to type';
words.maxLength=100;words.autocapitalize='off';words.autocomplete='off';words.spellcheck=false;words.setAttribute('autocorrect','off');
type.onclick=async()=>{if(!words.value||type.disabled)return;type.disabled=true;
try{await touch(pid,{text:words.value});words.value='';setTimeout(pictures,600)}catch(e){say(e.message)}type.disabled=false};
words.onkeydown=e=>{if(e.key=='Enter')type.click()};p.append(words,type);
let busy;img.onclick=async e=>{if(busy||!img.classList.contains('live'))return;busy=true;
try{await touch(pid,{x:Math.min(1,Math.max(0,e.offsetX/img.clientWidth)),y:Math.min(1,Math.max(0,e.offsetY/img.clientHeight))});
setTimeout(pictures,600)}catch(x){say(x.message)}busy=false};return p}
function manage(pid){const d=el('details'),p=el('div','pad'),w=box('Width',800),h=box('Height',600),
cpu=box('CPU %',25),ram=box('RAM MB',1500),
name=el('input','two'),note=el('input','two');name.placeholder=name.ariaLabel='Name';note.placeholder=note.ariaLabel='Note';
p.append(name,note,act('Save name',()=>game('name',pid,name.value)),act('Save note',()=>game('note',pid,note.value)));
d.ontoggle=()=>{if(d.open){const c=games.get(pid);name.value=c.data.label;note.value=c.data.note}};d.append(el('summary',null,'Manage'),p);
p.append(act('Bring to front',()=>game('front',pid)),
w,h,act('Resize',()=>game('resize',pid,w.value,h.value)),cpu,ram,
act('Apply limits',()=>game('limits',pid,cpu.value,ram.value)),act('Remove limits',()=>game('unlimit',pid)));return d}
const go=act('Launch ticked',()=>api('/launch',{names:[...document.querySelectorAll('#accounts input:checked')].map(i=>i.value),
place:$('#place').value,link:$('#link').value}));go.className='go';$('#link').after(go);
const closeAll=act('Close all games',()=>game('close','all'),'close all');$('#closed').after(closeAll);
let filled,accountsKey,lastError='';
for(const id of ['#gpuon','#gpumax'])$(id).onchange=async()=>{try{await game('gpu',0,$('#gpuon').checked,$('#gpumax').value)}
catch(e){say(e.message)}$('#gpumax').blur();state()};
function draw(s){
for(const a of document.querySelectorAll('.admin'))a.hidden=!s.admin;if(s.admin&&$('#page').length<2)settings();
if(document.activeElement!==$('#gpumax')){$('#gpuon').checked=s.gpu[0];$('#gpumax').value=s.gpu[1]}
if(!filled){$('#place').value=s.place;$('#link').value=s.link;filled=true}
const key=JSON.stringify(s.accounts);if(key!==accountsKey){accountsKey=key;
const ticked=new Set([...document.querySelectorAll('#accounts input:checked')].map(i=>i.value));
$('#accounts').replaceChildren(...s.accounts.map(a=>{const l=el('label'),i=el('input');i.type='checkbox';i.value=a.name;
i.checked=ticked.has(a.name);l.style.display='block';l.append(i,a.name+(a.open?' (open)':''));return l}))}
go.disabled=s.launching;$('#lsum').textContent=s.launching?'Launching...':'Launch accounts';
if(s.error&&s.error!==lastError)say(s.error);lastError=s.error;closeAll.hidden=!s.games.length;
for(const g of s.games){let c=games.get(g.pid);if(!c){const box=el('div','card game'),img=el('img'),p=el('p'),
name=el('b'),link=el('span'),note=el('p','soft','No picture. Is the window minimized?'),stats=el('p','soft');note.hidden=true;
img.onload=()=>{img.busy=false;note.hidden=true};img.onerror=()=>{img.busy=false;note.hidden=false};
p.append(name,link);const shut=act('Close instance',()=>game('close',g.pid),'close');shut.className='shut';
box.append(img,note,p,stats,shut,controlsFor(g.pid,img),manage(g.pid));$('#games').append(box);games.set(g.pid,c={box,img,name,link,stats})}
c.data=g;c.stats.textContent=g.stats+(g.note?'. '+g.note:'');c.name.textContent=c.img.alt=g.name;c.link.textContent=g.link;c.link.className=g.link=='Disconnected'?'bad':'soft'}
for(const[pid,c]of games)if(!s.games.some(g=>g.pid==pid)){c.box.remove();games.delete(pid)}
$('#closed').textContent=s.games.length?'':'No games are open.';
for(const c of s.controls){let r=rows.get(c.id);if(!r){const row=el('div','row'),label=el('span'),b=el('button'),
pick=c.id=='macros'?el('select'):null;label.append(el('div',null,c.title),el('small','soft'));row.append(label);
if(pick)row.append(pick);row.append(b);$('#controls').append(row);rows.set(c.id,r={label,b,pick});
b.onclick=async()=>{b.disabled=true;try{await api('/set',{id:c.id,on:!r.on,macro:pick&&pick.value})}
catch(e){say(e.message)}state()}}
r.on=c.on;r.label.lastChild.textContent=c.on==null?'Off on the PC':c.on?'Running':'Stopped';
r.b.textContent=c.on?'Stop':'Start';r.b.className=c.on?'':'go';r.b.disabled=c.on==null;
if(r.pick){const key=s.macros.join('\\n');if(r.pick.dataset.key!==key){const was=r.pick.value;r.pick.dataset.key=key;
r.pick.replaceChildren(new Option("Each game's own",''),...s.macros.map(n=>new Option(n,n)));
r.pick.value=s.macros.includes(was)?was:''}r.pick.style.maxWidth='45%';r.pick.disabled=c.on!==false}}}
async function state(){try{const s=await api('/state');show(true);draw(s)}
catch(e){if($('#pair').hidden)say(e instanceof TypeError?"Can't reach the PC.":e.message)}}
function pictures(){for(const[pid,c]of games)if(!c.img.busy){c.img.busy=true;c.img.src='/shot?pid='+pid+'&t='+Date.now()}}
$('#send').onclick=async()=>{try{keep((await api('/pair',{code:$('#code').value.trim()})).key);$('#code').value='';await state();pictures()}
catch(e){say(e.message)}};
// the key stays in the address, so a home screen icon made from this page stays paired
function keep(key){history.replaceState(null,'','#'+key);try{localStorage.mrbx=key}catch(e){}}
async function signIn(){let key=location.hash.slice(1);try{key=key||localStorage.mrbx||''}catch(e){}
try{keep((await api('/login',{key})).key)}catch(e){}}
let shown='';
async function press(id,value){let yes=0;const answers=[];try{for(;;){
const r=await api('/ui',{page:$('#page').value,id,value,yes,answers});
if(r.confirm!=null){if(!confirm(r.confirm))break;yes++}else if(r.ask!=null){const a=prompt(r.ask,r.initial);if(a===null)break;answers.push(a)}
else{if(r.note)say(r.note);break}}}catch(e){say(e.message)}document.activeElement.blur();shown='';settings()}
function widget(i){let e;
if(i.t=='text')return el('p','soft',i.text);if(i.t=='log')return el('pre',null,i.text);
if(i.t=='button'){e=el('button',null,i.text);e.onclick=()=>press(i.id)}
else if(i.t=='check'){e=el('label');const c=el('input');c.type='checkbox';c.checked=i.on;c.disabled=i.off;c.onchange=()=>press(i.id);e.append(c,' '+i.text)}
else if(i.t=='list'){e=el('div','pad');e.style.padding=0;for(const r of i.rows){const b=el('button',r.on?'sel':null,r.text);b.style.width='100%';b.onclick=()=>press(i.id,r.id);e.append(b)}}
else{e=el(i.t=='pick'?'select':'input');if(i.t=='pick')e.append(...i.options.map(o=>new Option(o,o)));
if(i.secret)e.type='password';e.value=i.value;e.onchange=()=>press(i.id,e.value)}
e.disabled=i.off;return e}
async function settings(){const pick=$('#page');try{const s=await api('/ui?page='+encodeURIComponent(pick.value));
if(pick.length<2)pick.append(...s.pages.map(p=>new Option(p,p)));
const full=$('#full');full.hidden=!s.items;const now=JSON.stringify(s);
if(!s.items||now===shown||full.contains(document.activeElement)&&/INPUT|SELECT/.test(document.activeElement.tagName)&&document.activeElement.type!='checkbox')return;
shown=now;const head=el('b',null,s.title),close=el('button','go','Close this window');close.onclick=()=>press('close');
full.replaceChildren(head,...(s.dialog?[close]:[]),...s.items.map(widget))}catch(e){}}
$('#invite').onclick=async()=>{try{const r=await api('/invite',{});
$('#invited').textContent='On their phone, open '+location.origin+' and enter '+r.code+'. It works once, for 5 minutes.'}catch(e){say(e.message)}};
$('#page').onchange=()=>{shown='';settings()};
signIn().then(state).then(pictures).then(settings);
setInterval(()=>{if(!document.hidden&&!$('#app').hidden&&$('#page').value)settings()},2500);
setInterval(()=>{if(!document.hidden&&!$('#app').hidden)state()},2000);
setInterval(()=>{if(!document.hidden&&!$('#app').hidden)pictures()},3000);
</script></body></html>"""
