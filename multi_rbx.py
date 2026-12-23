"""
MultiRBX - multi-instance Roblox launcher, per-instance CPU/RAM limiter, and alt account manager.
Windows only.   pip install psutil requests pywebview opencv-python numpy pillow rapidocr-onnxruntime
Keep vision.py, item_clicker.py, key_clicker.py and event_detector.py in the same folder (the detector / clicker tabs).
Run this BEFORE opening any Roblox window (the multi-instance lock must be held by this app first).
Keep it running while your Roblox windows are open.
"""
import ctypes
import ctypes.wintypes as wt
import gc
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.parse
from tkinter import messagebox, simpledialog, ttk

import psutil
import requests

# ---------------------------------------------------------------- paths / config
APP_DIR = os.path.join(os.environ.get("APPDATA", "."), "MultiRBX")
os.makedirs(APP_DIR, exist_ok=True)
CFG_PATH = os.path.join(APP_DIR, "config.json")
PROFILES_DIR = os.path.join(APP_DIR, "profiles")   # one saved browser session per account
os.makedirs(PROFILES_DIR, exist_ok=True)
ROBLOX_EXE = "robloxplayerbeta.exe"


def load_cfg():
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"place_id": "", "link_code": "", "launch_delay": 8, "accounts": []}


def save_cfg(cfg):
    with open(CFG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


# ---------------------------------------------------------------- win32 helpers
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)

kernel32.OpenProcess.restype = wt.HANDLE
kernel32.CreateJobObjectW.restype = wt.HANDLE
kernel32.CreateMutexW.restype = wt.HANDLE
kernel32.CreateEventW.restype = wt.HANDLE
kernel32.GetCurrentThreadId.restype = wt.DWORD

user32 = ctypes.WinDLL("user32", use_last_error=True)
WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.IsIconic.argtypes = [wt.HWND]
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.BringWindowToTop.argtypes = [wt.HWND]
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.GetForegroundWindow.restype = wt.HWND
user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
SW_RESTORE = 9


def find_window(pid):
    """Main visible window of a process (None if it has none)."""
    found = []

    @WNDENUMPROC
    def cb(hwnd, _lparam):
        owner = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    user32.EnumWindows(cb, 0)
    titled = [h for h in found if user32.GetWindowTextLengthW(h) > 0]
    return (titled or found or [None])[0]


def bring_to_front(hwnd):
    """Restore the window if it is minimized and switch to it. True if Windows allowed the switch."""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    prev = user32.GetForegroundWindow()
    me = kernel32.GetCurrentThreadId()
    prev_thread = user32.GetWindowThreadProcessId(prev, None) if prev else 0
    if prev_thread:                       # sharing input state with the current foreground window lets us take over
        user32.AttachThreadInput(me, prev_thread, True)
    user32.BringWindowToTop(hwnd)
    ok = user32.SetForegroundWindow(hwnd)
    if prev_thread:
        user32.AttachThreadInput(me, prev_thread, False)
    return bool(ok)

PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED = 0x1000
ERROR_ALREADY_EXISTS = 183


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _to_blob(data: bytes):
    buf = ctypes.create_string_buffer(data, len(data))
    return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _from_blob(blob: DATA_BLOB) -> bytes:
    try:
        return ctypes.string_at(blob.pbData, blob.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob.pbData, ctypes.c_void_p))


def protect(text: str) -> str:
    """Encrypt with Windows DPAPI: only your Windows user account can decrypt it."""
    blob_in, _keep = _to_blob(text.encode())
    blob_out = DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise ctypes.WinError(ctypes.get_last_error())
    return _from_blob(blob_out).hex()


def unprotect(hex_text: str) -> str:
    blob_in, _keep = _to_blob(bytes.fromhex(hex_text))
    blob_out = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise ctypes.WinError(ctypes.get_last_error())
    return _from_blob(blob_out).decode()


# ---------------------------------------------------------------- multi-instance lock
class SingletonLock:
    """Holds Roblox's single-instance mutex/event so later launches don't see it as taken."""

    def __init__(self):
        self.mutex = kernel32.CreateMutexW(None, True, "ROBLOX_singletonMutex")
        self.mutex_existed = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
        self.event = kernel32.CreateEventW(None, False, False, "ROBLOX_singletonEvent")

    @property
    def ok(self):
        # If the mutex already existed, Roblox (or another tool) created it first.
        return bool(self.mutex) and not self.mutex_existed


# ---------------------------------------------------------------- resource limiter
class CPU_RATE(ctypes.Structure):
    _fields_ = [("ControlFlags", wt.DWORD), ("CpuRate", wt.DWORD)]


JobObjectCpuRateControlInformation = 15
CPU_ENABLE = 0x1
CPU_HARD_CAP = 0x4
WS_MAX_ENABLE, WS_MIN_DISABLE, WS_MAX_DISABLE = 0x4, 0x2, 0x8


class Limiter:
    def __init__(self):
        self.jobs = {}  # pid -> job handle

    def _open(self, pid, access):
        h = kernel32.OpenProcess(access, False, pid)
        if not h:
            raise ctypes.WinError(ctypes.get_last_error())
        return h

    def set_cpu(self, pid, percent):
        """Hard-cap total CPU use of the process to `percent` of the whole CPU (1-100)."""
        percent = max(1, min(100, int(percent)))
        job = self.jobs.get(pid)
        if not job:
            job = kernel32.CreateJobObjectW(None, None)
            h = self._open(pid, PROCESS_SET_QUOTA | PROCESS_TERMINATE)
            try:
                if not kernel32.AssignProcessToJobObject(job, h):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                kernel32.CloseHandle(h)
            self.jobs[pid] = job
        info = CPU_RATE(CPU_ENABLE | CPU_HARD_CAP, percent * 100)  # rate is in 1/100 of a percent
        if not kernel32.SetInformationJobObject(job, JobObjectCpuRateControlInformation,
                                                ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())

    def set_ram(self, pid, mb):
        """Hard-limit the process's working set (physical RAM) to `mb` megabytes."""
        h = self._open(pid, PROCESS_SET_QUOTA | PROCESS_QUERY_LIMITED)
        try:
            ok = kernel32.SetProcessWorkingSetSizeEx(
                h, ctypes.c_size_t(32 * 1024 * 1024), ctypes.c_size_t(int(mb) * 1024 * 1024),
                WS_MAX_ENABLE | WS_MIN_DISABLE)
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel32.CloseHandle(h)

    def clear(self, pid):
        if pid in self.jobs:
            info = CPU_RATE(CPU_ENABLE | CPU_HARD_CAP, 10000)
            kernel32.SetInformationJobObject(self.jobs[pid], JobObjectCpuRateControlInformation,
                                             ctypes.byref(info), ctypes.sizeof(info))
        h = self._open(pid, PROCESS_SET_QUOTA | PROCESS_QUERY_LIMITED)
        try:
            kernel32.SetProcessWorkingSetSizeEx(h, ctypes.c_size_t(-1), ctypes.c_size_t(-1),
                                                WS_MIN_DISABLE | WS_MAX_DISABLE)
        finally:
            kernel32.CloseHandle(h)


# ---------------------------------------------------------------- Roblox launching
UA = {"User-Agent": "Mozilla/5.0"}


def validate_cookie(cookie):
    r = requests.get("https://users.roblox.com/v1/users/authenticated",
                     headers={**UA, "Cookie": f".ROBLOSECURITY={cookie}"}, timeout=15)
    if r.status_code != 200:
        raise RuntimeError("Cookie rejected (expired or invalid).")
    j = r.json()
    return j["name"], j["id"]


def get_ticket(cookie, place_id):
    url = "https://auth.roblox.com/v1/authentication-ticket"
    h = {**UA, "Referer": f"https://www.roblox.com/games/{place_id}",
         "Content-Type": "application/json", "Cookie": f".ROBLOSECURITY={cookie}"}
    r = requests.post(url, headers=h, timeout=15)
    if r.status_code == 403 and "x-csrf-token" in r.headers:
        h["X-CSRF-TOKEN"] = r.headers["x-csrf-token"]
        r = requests.post(url, headers=h, timeout=15)
    ticket = r.headers.get("rbx-authentication-ticket")
    if not ticket:
        raise RuntimeError(f"No auth ticket (HTTP {r.status_code}). The saved login probably expired - use \"Login / add account\" again for this account.")
    return ticket


def launch_uri(ticket, place_id, link_code):
    tracker = random.randint(10_000_000_000, 99_999_999_999)
    if link_code:
        req = (f"request=RequestPrivateGame&placeId={place_id}&linkCode={link_code}")
    else:
        req = f"request=RequestGame&placeId={place_id}"
    launcher = ("https://assetgame.roblox.com/game/PlaceLauncher.ashx?"
                f"{req}&browserTrackerId={tracker}&isPlayTogetherGame=false")
    return ("roblox-player:1+launchmode:play"
            f"+gameinfo:{ticket}+launchtime:{int(time.time() * 1000)}"
            f"+placelauncherurl:{urllib.parse.quote(launcher, safe='')}"
            f"+browsertrackerid:{tracker}+robloxLocale:en_us+gameLocale:en_us+channel:+LaunchExp:InApp")


def roblox_pids():
    out = set()
    for p in psutil.process_iter(["pid", "name"]):
        if (p.info["name"] or "").lower() == ROBLOX_EXE:
            out.add(p.info["pid"])
    return out


# ---------------------------------------------------------------- embedded browser (own process)
def _child_cmd(*args):
    base = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(__file__)]
    return base + [str(a) for a in args]


def _open_webview(title, url, storage, watcher=None):
    import webview
    closed = threading.Event()
    win = webview.create_window(title, url, width=520, height=760)
    win.events.closed += closed.set
    if watcher:
        webview.start(watcher, (win, closed), private_mode=False, storage_path=storage)
    else:
        webview.start(private_mode=False, storage_path=storage)


def run_login_window(out_path, profile_dir):
    """Opens the Roblox login page in an embedded browser (WebView2). Once you've logged in, the session
    cookie is encrypted with DPAPI and written to out_path and the window closes. The browser session
    lives in profile_dir so the Settings button can reopen it already logged in."""
    try:
        import webview  # noqa: F401
    except ImportError:
        sys.exit(2)

    def watch(window, closed):
        while not closed.is_set():
            time.sleep(1)
            try:
                jar = window.get_cookies()
            except Exception:
                continue
            for c in jar or []:
                try:
                    m = c.get(".ROBLOSECURITY")
                except Exception:
                    m = None
                if m is not None and m.value:
                    with open(out_path, "w", encoding="ascii") as f:
                        f.write(protect(m.value))
                    time.sleep(2)   # let the browser flush its session to disk
                    window.destroy()
                    return

    try:
        _open_webview("Log in to Roblox - this window closes by itself when you're done",
                      "https://www.roblox.com/login", profile_dir, watch)
    except Exception:
        sys.exit(3)


def run_browse_window(url, profile_dir, title):
    try:
        import webview  # noqa: F401
    except ImportError:
        sys.exit(2)
    try:
        _open_webview(title, url, profile_dir)
    except Exception:
        sys.exit(3)


def browser_login():
    """Parent side: run the login window in its own process. Returns (cookie, temp_profile_dir)."""
    out = os.path.join(tempfile.gettempdir(), f"multirbx_{os.getpid()}_{int(time.time())}.tmp")
    profile_tmp = tempfile.mkdtemp(prefix="multirbx_profile_")
    try:
        proc = subprocess.run(_child_cmd("--login", out, profile_tmp))
        if proc.returncode == 2:
            raise RuntimeError("The 'pywebview' package is missing.\nRun:  python -m pip install pywebview")
        if proc.returncode == 3 or not os.path.exists(out):
            raise RuntimeError("Login window was closed before the login finished "
                               "(or WebView2 isn't installed).")
        with open(out, "r", encoding="ascii") as f:
            cookie = unprotect(f.read().strip())
    except Exception:
        shutil.rmtree(profile_tmp, ignore_errors=True)
        raise
    finally:
        try:
            os.remove(out)
        except OSError:
            pass
    return cookie, profile_tmp


def install_profile(uid, src):
    """Move a finished login's browser session to profiles/<user id>."""
    dst = os.path.join(PROFILES_DIR, str(uid))
    for _ in range(10):
        if os.path.exists(dst):
            shutil.rmtree(dst, ignore_errors=True)
        if os.path.exists(dst):
            time.sleep(1)
            continue
        try:
            shutil.move(src, dst)
            return
        except OSError:
            time.sleep(1)   # browser helper processes may still be releasing files
    shutil.rmtree(src, ignore_errors=True)


# ---------------------------------------------------------------- GUI
def _inst_key(pid, label):
    """Descriptions and clicker setups belong to the account an instance was launched for."""
    return label if label and label != "?" else f"pid{pid}"


def _load_vision():
    import vision
    return vision.VisionTab


def _load_items():
    import item_clicker
    return item_clicker.ItemTab


def _load_keys():
    import key_clicker
    return key_clicker.KeyTab


def _load_events():
    import event_detector
    return event_detector.EventTab


class LazyFeature:
    """A tab behind an on/off checkbox. While it is off, its code and libraries aren't even loaded."""

    def __init__(self, app, nb, title, check_text, loader, cfg_key, missing_msg, off_text):
        self.app, self.loader, self.cfg_key = app, loader, cfg_key
        self.missing_msg, self.off_text, self.tab = missing_msg, off_text, None
        self.var = tk.BooleanVar(value=False)
        host = ttk.Frame(nb)
        nb.add(host, text=title)
        ttk.Checkbutton(host, text=check_text, variable=self.var, command=self.toggle).pack(anchor="w", padx=8, pady=8)
        self.body = ttk.Frame(host)
        self.body.pack(fill="both", expand=True)
        self._off_label()
        if app.cfg.get(cfg_key):
            self.var.set(True)
            self.toggle(save=False)

    def _off_label(self):
        ttk.Label(self.body, padding=12, foreground="gray", justify="left", text=self.off_text).pack(anchor="w")

    def toggle(self, save=True):
        if self.tab is not None:
            self.tab.shutdown()
            self.tab = None
        for w in self.body.winfo_children():
            w.destroy()
        if self.var.get():
            try:
                cls = self.loader()
            except ImportError:
                messagebox.showerror("MultiRBX", self.missing_msg)
                self.var.set(False)
            else:
                self.tab = cls(self.body, self.app, APP_DIR)
                self.tab.pack(fill="both", expand=True)
        if not self.var.get():
            self._off_label()
            gc.collect()
        if save:
            self.app.cfg[self.cfg_key] = self.var.get()
            save_cfg(self.app.cfg)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("MultiRBX")
        self.geometry("760x520")
        self.cfg = load_cfg()
        for stale in [k for k in self.cfg.get("descriptions", {}) if re.fullmatch(r"pid\d+", k)]:
            self.cfg["descriptions"].pop(stale)
        self.lock = SingletonLock()
        self.limiter = Limiter()
        self.labels = {}      # pid -> account name
        self.limits = {}      # pid -> (cpu, ram) text
        self.procs = {}       # pid -> psutil.Process (cached for cpu_percent)

        self.status = tk.StringVar()
        ttk.Label(self, textvariable=self.status, padding=6).pack(fill="x")
        self._update_status()

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=8, pady=8)
        self.acc_tab, self.inst_tab = ttk.Frame(nb), ttk.Frame(nb)
        nb.add(self.acc_tab, text="Accounts")
        nb.add(self.inst_tab, text="Instances / Limits")
        self._build_accounts()
        self._build_instances()
        off = "OFF - nothing is loaded and no CPU or RAM is used by this feature.\nTick the box above to turn it on."
        self.features = [
            LazyFeature(self, nb, "Disconnect detector",
                        "Disconnect detector  (enables screen reading: snapshots, OCR, auto-click)",
                        _load_vision, "detector_on", "vision.py must be in the same folder as this program.", off),
            LazyFeature(self, nb, "Item clicker",
                        "Item clicker  (finds a saved picture in each instance and clicks it, in a priority order)",
                        _load_items, "item_clicker_on",
                        "item_clicker.py and vision.py must be in the same folder as this program.", off),
            LazyFeature(self, nb, "Key clicker",
                        "Key clicker  (moves the cursor to a spot, presses a key, optional left click after a delay)",
                        _load_keys, "key_clicker_on",
                        "key_clicker.py and vision.py must be in the same folder as this program.", off),
            LazyFeature(self, nb, "Event detector",
                        "Event detector  (reads text in an area of each instance and pings Discord roles through a webhook)",
                        _load_events, "event_detector_on",
                        "event_detector.py and vision.py must be in the same folder as this program.", off),
        ]
        self.after(1500, self._tick)

    def notify_disconnect(self, pid, label):
        self.bell()
        self._update_status(f"DISCONNECTED: {label} (PID {pid})")

    def protect_text(self, text):
        return protect(text)

    def unprotect_text(self, hex_text):
        return unprotect(hex_text)

    def set_event_area(self, rel, key):
        """The event detector's read area (set from the disconnect detector's capture or its own picker)."""
        self.cfg["event_area"] = {"region": list(rel) if rel else None, "key": key}
        save_cfg(self.cfg)
        for f in self.features:
            if f.cfg_key == "event_detector_on" and f.tab is not None:
                f.tab.apply_area(rel, key)

    def notify_event(self, name, label):
        self.bell()
        self._update_status(f"EVENT: {name} on {label}")

    def describe(self, key):
        return self.cfg.get("descriptions", {}).get(key, "")

    def ask_description(self, keys, title):
        """Ask for one description and give it to every key in `keys` (empty text clears it)."""
        if not keys:
            messagebox.showinfo("Description", "Select an entry in the list first.")
            return
        names = keys[0] if len(keys) == 1 else f"{len(keys)} entries"
        text = simpledialog.askstring(title, f"Description for {names}:", initialvalue=self.describe(keys[0]),
                                      parent=self)
        if text is None:
            return
        store = self.cfg.setdefault("descriptions", {})
        for k in keys:
            if text.strip():
                store[k] = text.strip()
            else:
                store.pop(k, None)
        save_cfg(self.cfg)

    def edit_account_description(self):
        keys = [self.cfg["accounts"][int(i)]["name"] for i in self.acc_tree.selection()]
        self.ask_description(keys, "Account description")
        self._fill_accounts()

    def bring_instance_to_front(self):
        pids = self._selected_pids()
        if len(pids) != 1:
            messagebox.showinfo("Instances", "Select exactly one instance in the list first.")
            return
        pid = pids[0]
        label = self.labels.get(pid, "?")
        hwnd = find_window(pid)
        if not hwnd:
            messagebox.showinfo("Instances", "Couldn't find that instance's window - it may still be starting.")
        elif bring_to_front(hwnd):
            self._update_status(f"Brought {label} (PID {pid}) to the front")
        else:
            self._update_status(f"Windows wouldn't switch to {label} (PID {pid}) - click its taskbar button")

    def edit_instance_description(self, _event=None):
        keys = [_inst_key(pid, self.labels.get(pid, "?")) for pid in self._selected_pids()]
        self.ask_description(keys, "Instance description")

    def list_instances(self):
        """[(pid, account label)] for every running Roblox window (used by the Vision tab)."""
        return [(pid, self.labels.get(pid, "?")) for pid in sorted(roblox_pids())]

    def save(self):
        save_cfg(self.cfg)

    def _update_status(self, extra=""):
        if self.lock.ok:
            msg = "Multi-instance lock: ACTIVE"
        else:
            msg = ("Multi-instance lock: NOT held - Roblox was already running. "
                   "Close all Roblox windows, restart this app, then launch.")
        self.status.set(msg + (f"   |   {extra}" if extra else ""))

    # ---- accounts tab
    def _build_accounts(self):
        f = self.acc_tab
        top = ttk.Frame(f)
        top.pack(fill="x", pady=6)
        self.place_var = tk.StringVar(value=self.cfg.get("place_id", ""))
        self.code_var = tk.StringVar(value=self.cfg.get("link_code", ""))
        self.delay_var = tk.StringVar(value=str(self.cfg.get("launch_delay", 8)))
        for i, (label, var, w) in enumerate([("Place ID", self.place_var, 16),
                                              ("Private server link code (optional)", self.code_var, 30),
                                              ("Delay between launches (s)", self.delay_var, 4)]):
            ttk.Label(top, text=label).grid(row=0, column=i, sticky="w", padx=4)
            ttk.Entry(top, textvariable=var, width=w).grid(row=1, column=i, sticky="w", padx=4)

        self.acc_tree = ttk.Treeview(f, columns=("name", "id", "desc"), show="headings", selectmode="extended")
        for c, t, w in [("name", "Account", 160), ("id", "User ID", 110), ("desc", "Description", 300)]:
            self.acc_tree.heading(c, text=t)
            self.acc_tree.column(c, width=w)
        self.acc_tree.pack(fill="both", expand=True, pady=6)
        self.acc_tree.bind("<Double-1>", lambda e: self.launch_selected())

        btns = ttk.Frame(f)
        btns.pack(fill="x")
        ttk.Button(btns, text="Login / add account", command=self.login_add_account).pack(side="left", padx=4)
        ttk.Button(btns, text="Add via cookie", command=self.add_account).pack(side="left", padx=4)
        ttk.Button(btns, text="Open settings", command=self.open_settings).pack(side="left", padx=4)
        ttk.Button(btns, text="Set description...", command=self.edit_account_description).pack(side="left", padx=4)
        ttk.Button(btns, text="Remove", command=self.remove_account).pack(side="left", padx=4)
        ttk.Button(btns, text="Launch selected", command=self.launch_selected).pack(side="right", padx=4)
        self._fill_accounts()

    def _fill_accounts(self):
        self.acc_tree.delete(*self.acc_tree.get_children())
        for i, a in enumerate(self.cfg["accounts"]):
            self.acc_tree.insert("", "end", iid=str(i), values=(a["name"], a["user_id"], self.describe(a["name"])))

    def _save_inputs(self):
        self.cfg["place_id"] = self.place_var.get().strip()
        self.cfg["link_code"] = self.code_var.get().strip()
        try:
            self.cfg["launch_delay"] = max(0, int(self.delay_var.get()))
        except ValueError:
            self.cfg["launch_delay"] = 8
        save_cfg(self.cfg)

    def _store_account(self, cookie, profile_src=None):
        try:
            name, uid = validate_cookie(cookie)
        except Exception:
            if profile_src:
                shutil.rmtree(profile_src, ignore_errors=True)
            raise
        if profile_src:
            install_profile(uid, profile_src)
        self.cfg["accounts"] = [a for a in self.cfg["accounts"] if a["user_id"] != uid]
        self.cfg["accounts"].append({"name": name, "user_id": uid, "cookie": protect(cookie)})
        save_cfg(self.cfg)
        self.after(0, self._fill_accounts)

    def login_add_account(self):
        """Log in normally in a browser window; the session is saved automatically.
        Logging in again to an existing account refreshes its saved login."""
        self._update_status("Waiting for you to log in...")

        def work():
            try:
                cookie, profile_tmp = browser_login()
                self._store_account(cookie, profile_tmp)
            except Exception as e:
                self.after(0, lambda: messagebox.showerror("Login", str(e)))
            finally:
                self.after(0, lambda: self._update_status())

        threading.Thread(target=work, daemon=True).start()

    def add_account(self):
        cookie = simpledialog.askstring(
            "Add account",
            "Paste the .ROBLOSECURITY cookie of an account YOU own.\n"
            "It is stored encrypted for your Windows user only.\nNever share it with anyone.",
            show="*", parent=self)
        if not cookie:
            return
        cookie = cookie.strip().strip('"')

        def work():
            try:
                self._store_account(cookie)
            except Exception as e:
                self.after(0, lambda: messagebox.showerror("Add account", str(e)))

        threading.Thread(target=work, daemon=True).start()

    def open_settings(self):
        """Open Roblox's own settings page in a browser window already logged into this account."""
        sel = self.acc_tree.selection()
        if len(sel) != 1:
            messagebox.showinfo("Settings", "Select exactly one account first.")
            return
        acc = self.cfg["accounts"][int(sel[0])]
        prof = os.path.join(PROFILES_DIR, str(acc["user_id"]))
        if not os.path.isdir(prof):
            messagebox.showinfo("Settings",
                                "This account has no saved browser session (it was added by cookie).\n"
                                "Use 'Login / add account' once for it and this button will work.")
            return
        subprocess.Popen(_child_cmd("--browse", "https://www.roblox.com/my/account", prof,
                                    f"Roblox settings - {acc['name']}"))

    def remove_account(self):
        idx = sorted((int(i) for i in self.acc_tree.selection()), reverse=True)
        for i in idx:
            shutil.rmtree(os.path.join(PROFILES_DIR, str(self.cfg["accounts"][i]["user_id"])),
                          ignore_errors=True)
            self.cfg.get("descriptions", {}).pop(self.cfg["accounts"][i]["name"], None)
            del self.cfg["accounts"][i]
        save_cfg(self.cfg)
        self._fill_accounts()

    def launch_selected(self):
        self._save_inputs()
        place = self.cfg["place_id"]
        if not place.isdigit():
            messagebox.showwarning("Launch", "Enter a numeric Place ID first.")
            return
        if not self.lock.ok:
            messagebox.showwarning("Launch", "Multi-instance lock isn't held. Close Roblox and restart this app.")
            return
        accounts = [self.cfg["accounts"][int(i)] for i in self.acc_tree.selection()]
        if not accounts:
            return
        threading.Thread(target=self._launch_worker, args=(accounts, place), daemon=True).start()

    def _launch_worker(self, accounts, place):
        for n, acc in enumerate(accounts):
            self.after(0, lambda a=acc: self._update_status(f"Launching {a['name']}..."))
            try:
                before = roblox_pids()
                ticket = get_ticket(unprotect(acc["cookie"]), place)
                os.startfile(launch_uri(ticket, place, self.cfg["link_code"]))
                deadline = time.time() + 90
                while time.time() < deadline:   # tag the new window with this account's name
                    new = roblox_pids() - before
                    if new:
                        for pid in new:
                            self.labels[pid] = acc["name"]
                        break
                    time.sleep(1)
            except Exception as e:
                self.after(0, lambda a=acc, e=e: messagebox.showerror("Launch", f"{a['name']}: {e}"))
            if n < len(accounts) - 1:
                time.sleep(self.cfg.get("launch_delay", 8))
        self.after(0, lambda: self._update_status())

    # ---- instances tab
    def _build_instances(self):
        f = self.inst_tab
        cols = ("pid", "account", "desc", "cpu", "ram", "limits")
        self.inst_tree = ttk.Treeview(f, columns=cols, show="headings", selectmode="extended")
        for c, t, w in [("pid", "PID", 60), ("account", "Account", 130), ("desc", "Description", 220),
                        ("cpu", "CPU %", 60), ("ram", "RAM (MB)", 80), ("limits", "Active limits", 170)]:
            self.inst_tree.heading(c, text=t)
            self.inst_tree.column(c, width=w)
        self.inst_tree.pack(fill="both", expand=True, pady=6)
        self.inst_tree.bind("<Double-1>", self.edit_instance_description)

        row = ttk.Frame(f)
        row.pack(fill="x", pady=4)
        self.cpu_lim = tk.StringVar(value="25")
        self.ram_lim = tk.StringVar(value="1500")
        ttk.Label(row, text="CPU cap %").pack(side="left", padx=4)
        ttk.Entry(row, textvariable=self.cpu_lim, width=6).pack(side="left")
        ttk.Label(row, text="RAM cap MB").pack(side="left", padx=4)
        ttk.Entry(row, textvariable=self.ram_lim, width=7).pack(side="left")
        ttk.Button(row, text="Apply to selected", command=self.apply_limits).pack(side="left", padx=8)
        ttk.Button(row, text="Clear limits", command=self.clear_limits).pack(side="left")
        ttk.Button(row, text="Set description...", command=self.edit_instance_description).pack(side="left", padx=8)
        ttk.Button(row, text="Close selected", command=self.kill_selected).pack(side="right", padx=4)
        row2 = ttk.Frame(f)
        row2.pack(fill="x", pady=(0, 4))
        ttk.Button(row2, text="Bring selected to front", command=self.bring_instance_to_front).pack(side="left", padx=4)
        ttk.Label(row2, text="(select one instance)", foreground="gray").pack(side="left")
        ttk.Label(f, text="RAM cap is a hard working-set limit: very low values (<1000 MB) make Roblox "
                          "page heavily and stutter.", foreground="gray").pack(anchor="w", padx=4)

    def _selected_pids(self):
        return [int(self.inst_tree.item(i)["values"][0]) for i in self.inst_tree.selection()]

    def apply_limits(self):
        try:
            cpu, ram = int(self.cpu_lim.get()), int(self.ram_lim.get())
        except ValueError:
            messagebox.showwarning("Limits", "CPU and RAM must be whole numbers.")
            return
        errors = []
        for pid in self._selected_pids():
            try:
                self.limiter.set_cpu(pid, cpu)
                self.limiter.set_ram(pid, ram)
                self.limits[pid] = f"CPU {cpu}% / RAM {ram} MB"
            except Exception as e:
                errors.append(f"PID {pid}: {e}")
        if errors:
            messagebox.showerror("Limits", "\n".join(errors))

    def clear_limits(self):
        for pid in self._selected_pids():
            try:
                self.limiter.clear(pid)
                self.limits.pop(pid, None)
            except Exception as e:
                messagebox.showerror("Limits", f"PID {pid}: {e}")

    def kill_selected(self):
        for pid in self._selected_pids():
            try:
                psutil.Process(pid).terminate()
            except Exception:
                pass

    def _tick(self):
        pids = roblox_pids()
        selected = set(self._selected_pids())
        self.inst_tree.delete(*self.inst_tree.get_children())
        for pid in sorted(pids):
            try:
                p = self.procs.setdefault(pid, psutil.Process(pid))
                cpu = p.cpu_percent(None) / (psutil.cpu_count() or 1)
                ram = p.memory_info().rss / 1024 / 1024
            except psutil.Error:
                continue
            iid = self.inst_tree.insert("", "end", iid=str(pid), values=(
                pid, self.labels.get(pid, "?"), self.describe(_inst_key(pid, self.labels.get(pid, "?"))),
                f"{cpu:.0f}", f"{ram:.0f}", self.limits.get(pid, "")))
            if pid in selected:
                self.inst_tree.selection_add(iid)
        for pid in list(self.procs):
            if pid not in pids:
                self.procs.pop(pid, None)
                self.limits.pop(pid, None)
                self.limiter.jobs.pop(pid, None)
        self.after(2000, self._tick)


if __name__ == "__main__":
    if os.name != "nt":
        raise SystemExit("MultiRBX only runs on Windows.")
    try:   # real pixel coordinates for screenshots/clicks on scaled displays
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    if "--login" in sys.argv:
        i = sys.argv.index("--login")
        run_login_window(sys.argv[i + 1], sys.argv[i + 2])
        raise SystemExit(0)
    if "--browse" in sys.argv:
        i = sys.argv.index("--browse")
        run_browse_window(sys.argv[i + 1], sys.argv[i + 2], sys.argv[i + 3])
        raise SystemExit(0)
    App().mainloop()
