"""
MultiRBX - multi-instance Roblox launcher, per-instance CPU/RAM limiter, and alt account manager.
Windows only.   pip install psutil requests pywebview opencv-python numpy pillow rapidocr-onnxruntime
Keep ui.py, samples.py, vision.py, item_clicker.py, key_clicker.py, event_detector.py and macro_recorder.py in the same folder.
Run this BEFORE opening any Roblox window (the multi-instance lock must be held by this app first).
Keep it running while your Roblox windows are open.
"""
import ctypes
import ctypes.wintypes as wt
import gc
import glob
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

import ui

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
user32.IsZoomed.argtypes = [wt.HWND]
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
SW_RESTORE = 9
SW_SHOWNOACTIVATE = 4
GWL_STYLE, WS_CAPTION = -16, 0x00C00000
SWP_KEEP_PLACE = 0x0002 | 0x0004 | 0x0010   # no move, no z-order change, no focus steal
# Don't send WM_WINDOWPOSCHANGING: that is where a window enforces its own smallest and largest size
SWP_NOSENDCHANGING = 0x0400
WINDOW_SIZES = ["Don't change", "800x600", "1024x768", "1280x720", "1366x768", "1600x900", "1920x1080"]
CUSTOM_SIZE = "Custom"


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


def parse_size(text):
    """'1280x720' -> (1280, 720). None for blank / "Don't change". ValueError for anything else."""
    text = text.strip()
    if not text or text == WINDOW_SIZES[0]:
        return None
    m = re.fullmatch(r"(\d{3,4})\s*[x×*]\s*(\d{3,4})", text, re.IGNORECASE)
    if not m:
        raise ValueError(text)
    return int(m.group(1)), int(m.group(2))


def client_area(hwnd):
    r = wt.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(r))
    return r.right - r.left, r.bottom - r.top


def set_client_size(hwnd, width, height):
    """Resize a window so the game picture inside its borders is width x height."""
    if user32.IsZoomed(hwnd):
        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    outer = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(outer))
    cw, ch = client_area(hwnd)
    border_w, border_h = outer.right - outer.left - cw, outer.bottom - outer.top - ch
    user32.SetWindowPos(hwnd, None, 0, 0, width + border_w, height + border_h,
                        SWP_KEEP_PLACE | SWP_NOSENDCHANGING)


def fit_client_size(hwnd, size):
    """set_client_size, asking once more if it lands a pixel or two off (800x599 for 800x600). -> size it got."""
    set_client_size(hwnd, *size)
    got = client_area(hwnd)
    off = (size[0] - got[0], size[1] - got[1])
    if off != (0, 0) and max(map(abs, off)) <= 3:
        set_client_size(hwnd, size[0] + off[0], size[1] + off[1])
        got = client_area(hwnd)
    return got


def force_resize(pid, size):
    """Resize a running game now, restoring it first if it is minimized or maximized.
    -> None if it took the size, otherwise why not."""
    hwnd = find_window(pid)
    if not hwnd:
        return "its window wasn't found"
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        time.sleep(0.3)
    if user32.GetWindowLongW(hwnd, GWL_STYLE) & WS_CAPTION != WS_CAPTION:
        return "it's fullscreen (press F11 in the game, then try again)"
    got = fit_client_size(hwnd, size)
    return None if got == size else f"it stayed at {got[0]}x{got[1]}"


def resize_when_ready(pid, size, timeout=90, settle=10):
    """Roblox opens its window late and can resize it again while loading, so keep at it until the size has
    held for `settle` seconds. -> the size it ended up with, or None if there was no resizable window."""
    held, last_hwnd, result = 0, None, None
    deadline = time.time() + timeout
    while time.time() < deadline and held < settle:
        hwnd = find_window(pid)
        ready = (hwnd and not user32.IsIconic(hwnd)
                 and user32.GetWindowLongW(hwnd, GWL_STYLE) & WS_CAPTION == WS_CAPTION)   # skips splash/fullscreen
        if ready:
            now = client_area(hwnd)
            if hwnd == last_hwnd and now in (size, result):   # `result`: a size the window still refuses
                held += 1
            else:
                held, last_hwnd, result = 0, hwnd, fit_client_size(hwnd, size)
        else:
            held = 0
        time.sleep(1)
    return result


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


# ---------------------------------------------------------------- GPU usage and limit
# Windows has no "cap this program's GPU" call. Instead we read each game's GPU use (the same counters Task
# Manager uses) and, while it's over the target, lower that game's CPU cap so it draws fewer frames.
GPU_COUNTER = r"\GPU Engine(*)\Utilization Percentage"
GPU_CPU_FLOOR = 3          # never cap a game's CPU below this %, or it may freeze or disconnect
PDH_FMT_DOUBLE, PDH_MORE_DATA = 0x200, 0x800007D2


class PdhValue(ctypes.Structure):
    _fields_ = [("status", wt.DWORD), ("value", ctypes.c_double)]


class PdhItem(ctypes.Structure):
    _fields_ = [("name", wt.LPWSTR), ("data", PdhValue)]


def gpu_by_pid(samples):
    """[(counter instance name, percent)] -> {pid: percent}. Like Task Manager: the busiest engine type."""
    engines = {}
    for name, value in samples:
        m = re.match(r"pid_(\d+)_(luid_.+?)_eng_\d+_engtype_(.*)", name or "")
        if m:
            key = (int(m.group(1)), m.group(2), m.group(3))
            engines[key] = engines.get(key, 0.0) + value
    busiest = {}
    for (pid, _adapter, _kind), value in engines.items():
        busiest[pid] = max(busiest.get(pid, 0.0), min(100.0, value))
    return busiest


def next_gpu_cap(cap, cpu, gpu, target, ceiling):
    """The CPU cap to use next for one game. cap: the current automatic cap (None = not limiting);
    cpu/gpu: what it uses now; ceiling: your own CPU limit, or 100. Returns None when no limit is needed."""
    over, under = gpu > target + 5, gpu < target - 10
    if cap is None:
        if not over or cpu <= 0:
            return None
        cap = cpu * max(0.6, target / gpu)
    elif over:
        cap *= max(0.7, target / gpu)
    elif under:
        cap += max(1, cap * 0.2)
    cap = max(GPU_CPU_FLOOR, int(cap))
    return None if cap >= ceiling else cap


class GpuMeter:
    def __init__(self):
        self.query = self.counter = None
        try:
            pdh = self.pdh = ctypes.WinDLL("pdh")
            pdh.PdhOpenQueryW.argtypes = [wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wt.HANDLE)]
            pdh.PdhAddEnglishCounterW.argtypes = [wt.HANDLE, wt.LPCWSTR, ctypes.c_size_t,
                                                  ctypes.POINTER(wt.HANDLE)]
            pdh.PdhCollectQueryData.argtypes = [wt.HANDLE]
            pdh.PdhGetFormattedCounterArrayW.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.DWORD),
                                                         ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
            for f in (pdh.PdhOpenQueryW, pdh.PdhAddEnglishCounterW, pdh.PdhCollectQueryData,
                      pdh.PdhGetFormattedCounterArrayW):
                f.restype = wt.DWORD
            query, counter = wt.HANDLE(), wt.HANDLE()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)):
                return
            if pdh.PdhAddEnglishCounterW(query, GPU_COUNTER, 0, ctypes.byref(counter)):
                return
            pdh.PdhCollectQueryData(query)         # usage is a rate, so the next read has something to compare
            self.query, self.counter = query, counter
        except (OSError, AttributeError):
            pass

    def read(self):
        """{pid: GPU %} since the last read, or None if this PC can't report it."""
        if not self.query or self.pdh.PdhCollectQueryData(self.query):
            return None
        size, count = wt.DWORD(0), wt.DWORD(0)
        rc = self.pdh.PdhGetFormattedCounterArrayW(self.counter, PDH_FMT_DOUBLE, ctypes.byref(size),
                                                   ctypes.byref(count), None)
        if rc != PDH_MORE_DATA:
            return {}
        buf = ctypes.create_string_buffer(size.value)
        if self.pdh.PdhGetFormattedCounterArrayW(self.counter, PDH_FMT_DOUBLE, ctypes.byref(size),
                                                 ctypes.byref(count), buf):
            return {}
        items = ctypes.cast(buf, ctypes.POINTER(PdhItem))
        return gpu_by_pid((items[i].name, items[i].data.value) for i in range(count.value)
                          if items[i].data.status in (0, 1))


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


# ---------------------------------------------------------------- Roblox client settings (graphics / volume)
# One file is shared by every Roblox window and is read when a window starts, so it is written just before each launch.
CLIENT_QUALITY_KEYS = ("SavedQualityLevel", "GraphicsQualityLevel")   # whichever of these the file has is updated
CLIENT_VOLUME_KEY = "MasterVolume"
CLIENT_FPS_KEY = "FramerateCap"
CLIENT_TRANSPARENCY_KEY = "PreferredTransparency"     # Roblox's "Background Transparency": 1 = default, 0 = solid
TRANSPARENCY_CHOICES = {"Don't change": None, "Default (see-through)": "1", "Half": "0.5",
                        "Solid (easiest to read)": "0"}
# Launching options that Preferences can also set (the 'Use Preferences' box decides which is used)
PREF_LINKS = {"quality": CLIENT_QUALITY_KEYS, "fps": (CLIENT_FPS_KEY,), "volume": (CLIENT_VOLUME_KEY,),
              "transparency": (CLIENT_TRANSPARENCY_KEY,)}
FPS_CHOICES = ("Don't change", "15", "30", "60", "120", "144", "240")   # Roblox's own menu starts at 60
QUALITY_CHOICES = ("Don't change", "Automatic") + tuple(str(i) for i in range(1, 11))


def client_settings_path():
    """The newest GlobalBasicSettings_*.xml in %LOCALAPPDATA%\\Roblox, or None (Roblox hasn't run on this PC yet)."""
    files = glob.glob(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Roblox", "GlobalBasicSettings_*.xml"))
    return max(files, key=os.path.getmtime) if files else None


def _prop_re(name):
    return re.compile(r'(<(\w+) name="' + re.escape(name) + r'">)([^<]*)(</\2>)')


def get_client_values(text, names):
    return {n: m.group(3) for n in names for m in [_prop_re(n).search(text)] if m}


def set_client_values(text, changes):
    """Change the value of properties that already exist in the file (nothing else is touched).
    -> (new text, names changed, names not found)."""
    changed, missing = [], []
    for name, value in changes.items():
        rx = _prop_re(name)
        m = rx.search(text)
        if not m:
            missing.append(name)
        elif m.group(3) != value:
            text = text[:m.start(3)] + value + text[m.end(3):]
            changed.append(name)
    return text, changed, missing


def parse_fps(text):
    """'30' -> 30. None for blank / "Don't change". ValueError outside 5-240 (240 is Roblox's ceiling)."""
    text = (text or "").strip()
    if not text or text == FPS_CHOICES[0]:
        return None
    fps = int(text)
    if not 5 <= fps <= 240:
        raise ValueError(text)
    return fps


def apply_client_settings(quality, volume_text, fps_text="", transparency=""):
    """quality: one of QUALITY_CHOICES; volume_text: '' (leave alone) or 0-100; fps_text: see parse_fps. Returns a short summary of what was
    set ('' when nothing was asked for). Raises RuntimeError when it can't be applied."""
    changes, parts = {}, []
    if quality == "Automatic":
        changes["SavedQualityLevel"] = "0"
        parts.append("graphics automatic")
    elif quality.isdigit():
        changes.update({k: quality for k in CLIENT_QUALITY_KEYS})
        parts.append(f"graphics {quality}")
    vol = (volume_text or "").strip()
    if vol:
        pct = min(100.0, max(0.0, float(vol)))
        changes[CLIENT_VOLUME_KEY] = f"{pct / 100:g}"
        parts.append(f"volume {pct:g}%")
    fps = parse_fps(fps_text)
    if fps:
        changes[CLIENT_FPS_KEY] = str(fps)
        parts.append(f"FPS limit {fps}")
    value = TRANSPARENCY_CHOICES.get(transparency)
    if value is not None:
        changes[CLIENT_TRANSPARENCY_KEY] = value
        parts.append(f"background {transparency.split(' (')[0].lower()}")
    if not changes:
        return ""
    path = client_settings_path()
    if not path:
        raise RuntimeError("no Roblox settings file yet - start Roblox once so it creates one")
    with open(path, "r", encoding="utf-8", newline="") as f:      # newline="" keeps the file's own line endings
        text = f.read()
    new, changed, missing = set_client_values(text, changes)
    if len(missing) == len(changes):
        raise RuntimeError("the settings file has none of " + ", ".join(missing))
    if changed:
        if not os.path.exists(path + ".multirbx.bak"):             # keep the user's own settings, once
            shutil.copyfile(path, path + ".multirbx.bak")
        tmp = path + ".multirbx.tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        os.replace(tmp, path)
    if CLIENT_FPS_KEY in missing:
        parts.append("FPS NOT set: pick a Maximum Frame Rate once in Roblox's own settings, then try again")
    return ", ".join(parts)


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


PAGE_HELP = {
    "Action detector": "Play recorded movements when a saved picture shows up in a game.",
    "Accounts": "Add your accounts, then launch them into a game.",
    "PC check": "Find out roughly how many games this computer can run, and with which settings.",
    "Preferences": "Change any Roblox client setting before launch, and open each account's settings.",
    "Open games": "See the Roblox windows that are running and limit how much of your PC they use.",
    "Disconnect alerts": "Get told when one of your games disconnects.",
    "Macros": "Record your moves once, then replay them on your games.",
    "Auto clicker": "Clicks a picture whenever it shows up in your games.",
    "Auto keys": "Presses keys in your games, on a timer or when something appears.",
    "Discord alerts": "Sends a Discord message when something happens in a game.",
    "Hotkeys": "Keys that work even while you're in a game.",
    "Outputs": "Every message from every feature, in one place.",
    "Backup": "Export your settings and templates, or import them.",
    "Phone remote": "See your games and start or stop features from your phone.",
}

# every hotkey: (id, feature page, what it does, default, feature's saved settings, listener id, tab variable)
HOTKEYS = [
    ("auto", "Disconnect alerts", "Start / stop auto-click (Picture tools)", "F6", None, 1, "hk_auto"),
    ("watch", "Disconnect alerts", "Start / stop watching for disconnects", "F7", None, 2, "hk_watch"),
    ("record", "Macros", "Start / stop recording a macro", "F10", None, 1, "hk_var"),
    ("assigned", "Macros", "Start / stop playing each game's own macro", "", None, 2, "hk_all"),
    ("item", "Auto clicker", "Start / stop the auto clicker", "F8", "item_clicker", 1, "hk_var"),
    ("key", "Auto keys", "Start / stop auto keys", "F4", "key_clicker", 1, "hk_var"),
    ("afk", "Anti-AFK", "Start / stop (on the Disconnect alerts page)", "F2", None, 1, "hk_var"),
    ("event", "Discord alerts", "Start / stop Discord alert watching", "F3", "event_detector", 1, "hk_var"),
]

# actions the app window itself listens for (no tab variable); none has a key until you give it one
APP_HOTKEYS = [
    ("actions", "Action detector", "Start / stop watching"),
    ("scan", "Discord alerts", "Scan once (no pings)"),
    ("launch", "Accounts", "Launch selected accounts"),
    ("front", "Open games", "Bring selected game to front"),
    ("resize", "Open games", "Resize selected games"),
    ("limits", "Open games", "Apply CPU / RAM limits"),
    ("close", "Open games", "Close selected games (doesn't ask first)"),
    ("prefs", "Preferences", "Write settings now"),
    ("pc", "PC check", "Run the check"),
]
HOTKEYS += [(key, page, what, "", None, 100 + n, None) for n, (key, page, what) in enumerate(APP_HOTKEYS)]


class AppHotkeys:
    """Looks like a feature tab to the Hotkeys page: has .hk and ._hotkey_specs()."""

    def __init__(self, app, parse_hotkey, listener):
        self.app, self.parse = app, parse_hotkey
        self.hk = listener(lambda hid: app.after(0, lambda: app.run_hotkey(hid)), lambda _text: None)
        self.hk.start({})                      # a key that can't be registered shows up on the Hotkeys page

    def _hotkey_specs(self):
        specs = {}
        for key, *_mid, hid, name in HOTKEYS:
            text = self.app.hk_vars[key].get().strip() if name is None else ""
            parsed = self.parse(text) if text else None
            if parsed:
                specs[hid] = (parsed[0], parsed[1], text)
        return specs


class LazyFeature:
    """A page behind an on/off switch. While it is off, its code and libraries aren't even loaded."""

    def __init__(self, app, title, check_text, loader, cfg_key, missing_msg, off_text):
        self.app, self.loader, self.cfg_key, self.title = app, loader, cfg_key, title
        self.missing_msg, self.off_text, self.tab = missing_msg, off_text, None
        self.var = tk.BooleanVar(value=False)
        self.host = app.add_page(title, PAGE_HELP[title])
        ttk.Checkbutton(self.host, text=check_text, variable=self.var, command=self.toggle).pack(anchor="w", padx=10)
        self.body = ttk.Frame(self.host)
        self.body.pack(fill="both", expand=True, pady=(6, 0))
        self._off_label()
        if app.cfg.get(cfg_key):
            self.var.set(True)
            self.toggle(save=False)

    def _off_label(self):
        ttk.Label(self.body, padding=12, style="Muted.TLabel", justify="left", text=self.off_text).pack(anchor="w")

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
        self.app.mark_page(self.title, self.var.get())
        if save:
            self.app.cfg[self.cfg_key] = self.var.get()
            save_cfg(self.app.cfg)


LIMIT_PRESETS = {"Light (CPU 40%, RAM 2000 MB)": ("40", "2000"), "Medium (CPU 25%, RAM 1500 MB)": ("25", "1500"),
                 "Heavy (CPU 12%, RAM 1100 MB)": ("12", "1100")}
LAUNCH_PRESETS = {"Keep my own settings": ("Don't change", "", "8"), "Low-end PC (quality 1, muted)": ("1", "0", "15"),
                  "Balanced (quality 5, volume 50%)": ("5", "50", "8")}


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("MultiRBX")
        ui.apply_theme(self)
        room_w, room_h = self.winfo_screenwidth() - 40, self.winfo_screenheight() - 90   # fit scaled displays
        self.geometry(f"{min(ui.px(self, 1180), room_w)}x{min(ui.px(self, 760), room_h)}")
        self.minsize(min(ui.px(self, 940), room_w), min(ui.px(self, 600), room_h))
        try:
            import backup
            backup.apply_pending(APP_DIR)
        except ImportError:
            pass
        self.cfg = load_cfg()
        for stale in [k for k in self.cfg.get("descriptions", {}) if re.fullmatch(r"pid\d+", k)]:
            self.cfg["descriptions"].pop(stale)
        self.lock = SingletonLock()
        self.limiter = Limiter()
        self.labels = {}      # pid -> account name, or a name you gave it
        self._restore_labels()
        self.limits = {}      # pid -> (cpu, ram) text
        self.procs = {}       # pid -> psutil.Process (cached for cpu_percent)
        self.gpu_meter = GpuMeter()
        self.manual_cpu = {}  # pid -> CPU cap you applied by hand
        self.manual_ram = {}  # pid -> RAM cap (MB) you applied by hand
        self.launching, self.launch_error = False, ""
        self.lifted = set()   # pids whose limits are off while a macro has its turn
        self.limit_lock = threading.RLock()
        self.gpu_caps = {}    # pid -> CPU cap the GPU limit is holding it to
        self.gpu_failed = set()
        self.usage = {}       # pid -> (cpu %, RAM MB, GPU %) from the last refresh, for PC check

        self.status = tk.StringVar()
        ttk.Label(self, textvariable=self.status, padding=6).pack(side="bottom", fill="x")
        self._update_status()

        self.nav = tk.Frame(self, bg=ui.NAV, width=ui.px(self, 180))
        self.nav.pack(side="left", fill="y")
        self.nav.pack_propagate(False)
        tk.Label(self.nav, text="MultiRBX", bg=ui.NAV, fg="white", font=("TkDefaultFont", 14, "bold"),
                 anchor="w", padx=14, pady=14).pack(fill="x")
        self.stack = ttk.Frame(self)
        self.stack.pack(side="left", fill="both", expand=True)
        self.stack.rowconfigure(0, weight=1)
        self.stack.columnconfigure(0, weight=1)
        self.pages = {}       # title -> (frame, nav button)

        self.acc_tab = self.add_page("Accounts", PAGE_HELP["Accounts"])
        self.inst_tab = self.add_page("Open games", PAGE_HELP["Open games"])
        self._build_accounts()
        self._build_instances()
        off = "This is off, so it uses no CPU or RAM.\nTick the box above to turn it on."
        switch = "Turn this on"
        self.features = [
            LazyFeature(self, "Disconnect alerts", switch, _load_vision, "detector_on",
                        "vision.py must be in the same folder as this program.", off),
            LazyFeature(self, "Auto clicker", switch, _load_items, "item_clicker_on",
                        "item_clicker.py and vision.py must be in the same folder as this program.", off),
            LazyFeature(self, "Auto keys", switch, _load_keys, "key_clicker_on",
                        "key_clicker.py and vision.py must be in the same folder as this program.", off),
            LazyFeature(self, "Discord alerts", switch, _load_events, "event_detector_on",
                        "event_detector.py and vision.py must be in the same folder as this program.", off),
        ]
        self._build_anti_afk()
        self._build_macros()
        self._build_hotkeys()
        self._build_disconnect_webhook()
        self._build_outputs()
        self._build_pc_check()
        self._build_preferences()
        self._build_backup()
        self._build_remote()
        self.show_page("Accounts")
        self.after(1500, self._tick)

    # ---- navigation
    def add_page(self, title, help_text):
        host = ttk.Frame(self.stack)
        host.grid(row=0, column=0, sticky="nsew")
        ttk.Label(host, text=title, style="Title.TLabel", padding=(12, 10, 12, 0)).pack(anchor="w")
        ttk.Label(host, text=help_text, style="Muted.TLabel", padding=(12, 0, 12, 8)).pack(anchor="w")
        btn = tk.Button(self.nav, text=title, anchor="w", bd=0, relief="flat", padx=14, pady=8, cursor="hand2",
                        bg=ui.NAV, fg=ui.NAV_TEXT, activebackground=ui.ACCENT_DARK, activeforeground="white",
                        command=lambda: self.show_page(title))
        btn.pack(fill="x")
        self.pages[title] = (host, btn)
        return host

    def show_page(self, title):
        self.focus_set()      # leaves any hotkey box, which switches the hotkeys back on
        self.pages[title][0].tkraise()
        if title == "Hotkeys" and hasattr(self, "hk_status"):
            self._hotkey_status()
        for name, (_host, btn) in self.pages.items():
            btn.config(bg=ui.ACCENT if name == title else ui.NAV, fg="white" if name == title else ui.NAV_TEXT)

    def mark_page(self, title, on):
        self.pages[title][1].config(text=title + ("   \u25cf" if on else ""))

    # ---- disconnect webhook (under the disconnect watcher)
    def _build_disconnect_webhook(self):
        data = self.cfg.get("disconnect_webhook", {})
        try:
            url = unprotect(data["url"]) if data.get("url") else ""
        except (OSError, ValueError):
            url = ""                                    # saved on another Windows account
        self.dc_url, self.dc_role = tk.StringVar(value=url), tk.StringVar(value=data.get("role", ""))
        feature = self.features[0]
        box = ui.card(self.pages[feature.title][0], "Disconnect webhook",
                      "Sends a Discord message when the watcher sees a game disconnect. Leave the link empty for none.")
        box.master.pack_forget()
        box.master.pack(side="bottom", fill="x", padx=12, pady=(0, 10), before=feature.body)
        for text, var, show in (("Webhook link", self.dc_url, "*"), ("Role ID to ping (optional)", self.dc_role, "")):
            row = ttk.Frame(box, style="Card.TFrame")
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=text, style="Side.TLabel", width=26).pack(side="left")
            ttk.Entry(row, textvariable=var, show=show).pack(side="left", fill="x", expand=True)
            var.trace_add("write", self._save_disconnect_webhook)
        ui.toolbar(box, ("Send test", lambda: self._send_disconnect("test message", test=True)))

    def _save_disconnect_webhook(self, *_):
        url = self.dc_url.get().strip()
        self.cfg["disconnect_webhook"] = {"url": protect(url) if url else "", "role": self.dc_role.get().strip()}
        save_cfg(self.cfg)

    def _send_disconnect(self, label, test=False):
        url, role = self.dc_url.get().strip(), self.dc_role.get().strip()
        if not url:
            if test:
                self.output("Disconnect webhook", "Enter a webhook link first.")
            return
        try:
            from event_detector import send_webhook, valid_webhook
        except ImportError as e:
            self.output("Disconnect webhook", f"Couldn't load the sender: {e}")
            return
        if not valid_webhook(url):
            self.output("Disconnect webhook", "That doesn't look like a Discord webhook link.")
            return
        roles = [role] if role.isdigit() else []
        text = "".join(f"<@&{r}> " for r in roles) + (
            "MultiRBX test message" if test else f"**Disconnected:** `{label}`")
        say = lambda msg: self.after(0, lambda: self.output("Disconnect webhook", msg))
        detected = time.time()

        def send():
            try:
                send_webhook(url, text, roles, [], detected, say)
                say(f"Sent: {label}")
            except Exception as e:
                say(f"Failed: {e}")
        threading.Thread(target=send, daemon=True).start()

    # ---- outputs page
    def _build_outputs(self):
        page = self.add_page("Outputs", PAGE_HELP["Outputs"])
        bar = ttk.Frame(page)
        bar.pack(fill="x", padx=12, pady=(0, 6))
        ttk.Button(bar, text="Clear", command=lambda: self._edit_outputs("delete", "1.0", "end")).pack(side="left")
        ttk.Button(bar, text="Copy all", command=lambda: (
            self.clipboard_clear(), self.clipboard_append(self.out_box.get("1.0", "end-1c")))).pack(side="left", padx=6)
        self._build_output_webhook(page)
        self.out_box = tk.Text(page, state="disabled", wrap="word", relief="flat")
        self.out_box.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self._out_traced, self._out_last = set(), {}
        for kind in ("showinfo", "showwarning", "showerror"):      # pop-ups are output messages too
            def popup(title=None, message=None, *args, _show=getattr(messagebox, kind), **kw):
                self.output(title or "Message", str(message))
                return _show(title, message, *args, **kw)
            setattr(messagebox, kind, popup)
        self._collect_outputs()

    # ---- sending the outputs to Discord (view only)
    IMPORTANT_WORDS = ("error", "fail", "couldn't", "can't", "disconnect", "warning", "not working")

    def _build_output_webhook(self, page):
        data = self.cfg.get("outputs_webhook", {})
        try:
            url = unprotect(data["url"]) if data.get("url") else ""
        except (OSError, ValueError):
            url = ""                                    # saved on another Windows account
        self.ow_url = tk.StringVar(value=url)
        self.ow_on = tk.BooleanVar(value=data.get("on", False))
        self.ow_important = tk.BooleanVar(value=data.get("important", True))
        self._ow_queue, self._ow_busy = [], False
        row = ttk.Frame(page)
        row.pack(fill="x", padx=12, pady=(0, 6))
        ttk.Checkbutton(row, text="Send to Discord", variable=self.ow_on).pack(side="left")
        ttk.Checkbutton(row, text="Important lines only", variable=self.ow_important).pack(side="left", padx=10)
        ttk.Label(row, text="Webhook link").pack(side="left", padx=(0, 4))
        ttk.Entry(row, textvariable=self.ow_url, show="*").pack(side="left", fill="x", expand=True)
        for var in (self.ow_url, self.ow_on, self.ow_important):
            var.trace_add("write", self._save_output_webhook)
        self.after(15000, self._flush_outputs)

    def _save_output_webhook(self, *_):
        url = self.ow_url.get().strip()
        self.cfg["outputs_webhook"] = {"url": protect(url) if url else "", "on": bool(self.ow_on.get()),
                                       "important": bool(self.ow_important.get())}
        save_cfg(self.cfg)
        if not self.ow_on.get():
            self._ow_queue.clear()

    def _queue_output(self, source, line):
        if source == "Outputs webhook" or not getattr(self, "ow_on", None) or not self.ow_on.get():
            return                                      # its own messages stay local, or it would never stop
        if self.ow_important.get() and not any(w in line.lower() for w in self.IMPORTANT_WORDS):
            return
        line = re.sub(r"https://\S*/api/webhooks/\S+", "[webhook link]", line).replace("`", "'")
        self._ow_queue.append(line[:1800])
        del self._ow_queue[:-500]                       # keep the newest if it can't keep up

    def _flush_outputs(self):
        """One message every 15 seconds at most, to stay inside Discord's limits."""
        self.after(15000, self._flush_outputs)
        url = self.ow_url.get().strip()
        if self._ow_busy or not self._ow_queue or not self.ow_on.get() or not url:
            return
        try:
            from event_detector import send_webhook, valid_webhook
        except ImportError as e:
            self.output("Outputs webhook", f"Couldn't load the sender: {e}")
            return
        if not valid_webhook(url):
            self.output("Outputs webhook", "That doesn't look like a Discord webhook link.")
            self._ow_queue.clear()
            return
        lines, size = [], 0
        while self._ow_queue and size + len(self._ow_queue[0]) + 1 <= 1850:
            size += len(self._ow_queue[0]) + 1
            lines.append(self._ow_queue.pop(0))
        text = "```\n" + "\n".join(lines) + "\n```"
        self._ow_busy = True

        def done(error):
            self._ow_busy = False
            if error:
                self.output("Outputs webhook", f"Couldn't send {len(lines)} line(s): {error}")

        def send():
            error = ""
            try:
                send_webhook(url, text, [], [])
            except Exception as e:
                error = str(e)
            self.after(0, lambda: done(error))
        threading.Thread(target=send, daemon=True).start()

    def _edit_outputs(self, method, *args):
        self.out_box.configure(state="normal")
        getattr(self.out_box, method)(*args)
        self.out_box.configure(state="disabled")

    def output(self, source, text):
        """Add a line to the Outputs page (main thread only)."""
        if not getattr(self, "out_box", None) or not str(text).strip():
            return
        follow = self.out_box.yview()[1] >= 0.99
        line = f"{time.strftime('%H:%M:%S')}  [{source}] {text}"
        self._edit_outputs("insert", "end", line + "\n")
        self._queue_output(source, line)
        lines = int(self.out_box.index("end-1c").split(".")[0])
        if lines > 2000:
            self._edit_outputs("delete", "1.0", f"{lines - 2000}.0")
        if follow:
            self.out_box.see("end")

    def _status_changed(self, source, var):
        text = var.get()
        if self._out_last.get(str(var)) != text:                   # some statuses are re-set every second
            self._out_last[str(var)] = text
            self.output(source, text)

    def _collect_outputs(self):
        """Watch each feature's status line and activity box. Features switched on later are picked up too."""
        sources = [("App", self), ("Anti-AFK", getattr(self, "afk", None)), ("Macros", getattr(self, "macros", None)),
                   ("Action detector", getattr(self, "actions", None)), ("PC check", getattr(self, "pc_panel", None)),
                   ("Preferences", getattr(self, "pref_panel", None))]
        sources += [(f.title, f.tab) for f in self.features]
        for name, obj in sources:
            if obj is None:
                continue
            for attr in ("status", "result", "note"):
                var = getattr(obj, attr, None)
                if isinstance(var, tk.StringVar) and str(var) not in self._out_traced:
                    self._out_traced.add(str(var))
                    var.trace_add("write", lambda *_, n=name, v=var: self._status_changed(n, v))
                    self._status_changed(name, var)
            box = getattr(obj, "log_box", None)
            if isinstance(box, tk.Text):
                if "sent" not in box.mark_names():
                    box.mark_set("sent", "1.0")
                    box.mark_gravity("sent", "left")
                for line in box.get("sent", "end-1c").splitlines():
                    self.output(name, line)
                box.mark_set("sent", "end-1c")
        self.after(400, self._collect_outputs)

    def notify_disconnect(self, pid, label):
        self.bell()
        self._send_disconnect(label)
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

    def set_label(self, pid, name):
        """Name a running game, and remember it for as long as that process lives."""
        if name:
            self.labels[pid] = name
        else:
            self.labels.pop(pid, None)
        store = {}
        for p, label in list(self.labels.items()):
            try:
                store[str(p)] = {"name": label, "born": psutil.Process(p).create_time()}
            except psutil.Error:
                pass                                         # closed: forget it
        self.cfg["instance_names"] = store
        save_cfg(self.cfg)

    def _restore_labels(self):
        """Names of games that were already open. The start time guards against a reused process ID."""
        running = roblox_pids()
        for p, entry in self.cfg.get("instance_names", {}).items():
            try:
                pid = int(p)
                if pid in running and abs(psutil.Process(pid).create_time() - entry["born"]) < 1:
                    self.labels[pid] = entry["name"]
            except (psutil.Error, ValueError, KeyError, TypeError):
                pass

    def name_instance(self):
        pids = self._selected_pids()
        if len(pids) != 1:
            messagebox.showinfo("Instances", "Select exactly one instance in the list first.")
            return
        pid = pids[0]
        name = simpledialog.askstring("Name game", "Name for this game (blank removes it):",
                                      initialvalue=self.labels.get(pid, ""), parent=self)
        if name is None:
            return
        name = name.strip()[:40]
        if name and (name == "?" or any(name.lower() == label.lower() for p, label in self.labels.items()
                                        if p != pid and p in roblox_pids())):
            messagebox.showinfo("Instances", "Another open game already uses that name.")
            return
        self.set_label(pid, name)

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

    # ---- accounts page
    def _build_accounts(self):
        body = ttk.Frame(self.acc_tab)
        body.pack(fill="both", expand=True)
        side, main = ui.page(body)

        box = ui.card(main, "1. Which game?", "The Place ID is the number in the game's web address.")
        self.place_var = tk.StringVar(value=self.cfg.get("place_id", ""))
        self.code_var = tk.StringVar(value=self.cfg.get("link_code", ""))
        side.wide_entry(box, "Place ID", self.place_var)
        side.wide_entry(box, "Private server link code (optional)", self.code_var)

        box = ui.card(main, "2. Pick accounts and launch", "Select one or more, then press Launch.")
        self.acc_tree = ttk.Treeview(box, columns=("name", "id", "desc"), show="headings", selectmode="extended",
                                     height=7)
        for c, t, w in [("name", "Account", 150), ("id", "User ID", 100), ("desc", "Note", 220)]:
            self.acc_tree.heading(c, text=t)
            self.acc_tree.column(c, width=ui.px(self, w))
        self.acc_tree.pack(fill="x")
        self.acc_tree.bind("<Double-1>", lambda e: self.launch_selected())
        ui.toolbar(box, ("Launch selected", self.launch_selected, True), ("Add account", self.login_add_account))
        ui.toolbar(box, ("Set note...", self.edit_account_description), ("Roblox settings", self.open_settings),
                   ("Add with cookie", self.add_account), ("Remove", self.remove_account))

        box = side.section("Launching")
        self.delay_var = tk.StringVar(value=str(self.cfg.get("launch_delay", 8)))
        self.q_var = tk.StringVar(value=self.cfg.get("client_quality", QUALITY_CHOICES[0]))
        if self.q_var.get() not in QUALITY_CHOICES:
            self.q_var.set(QUALITY_CHOICES[0])
        self.vol_var = tk.StringVar(value=str(self.cfg.get("client_volume", "")))
        self.size_var = tk.StringVar(value=self.cfg.get("window_size", WINDOW_SIZES[0]))
        self.launch_setups = ui.quick_setup(
            side, box, self, "launch", LAUNCH_PRESETS, self._launch_preset,
            lambda: (self.q_var.get(), self.vol_var.get(), self.delay_var.get(), self.size_var.get(),
                     self.fps_var.get()))
        self._build_size_picker(side, box)
        self.pref_fields = {}
        self.pref_fields["quality"] = side.combo(box, "Graphics quality", self.q_var, QUALITY_CHOICES)
        self.fps_var = tk.StringVar(value=self.cfg.get("client_fps", FPS_CHOICES[0]))
        self.pref_fields["fps"] = side.combo(box, "FPS limit (pick or type)", self.fps_var, FPS_CHOICES,
                                             state="normal")
        self.pref_fields["volume"] = side.entry(box, "Volume % (blank = unchanged)", self.vol_var, 5)
        self.trans_var = tk.StringVar(value=self.cfg.get("client_transparency", "Don't change"))
        if self.trans_var.get() not in TRANSPARENCY_CHOICES:
            self.trans_var.set("Don't change")
        self.pref_fields["transparency"] = side.combo(box, "Background transparency", self.trans_var,
                                                      tuple(TRANSPARENCY_CHOICES))
        self.pref_fields["transparency"].bind(
            "<<ComboboxSelected>>", lambda _e: (self.stop_replacing("transparency"), self._save_inputs()), add="+")
        side.entry(box, "Seconds between launches", self.delay_var, 5)
        self.use_prefs_var = tk.BooleanVar(value=self.use_prefs())
        side.check(box, "Use Preferences values", self.use_prefs_var,
                   command=lambda: self.set_use_prefs(self.use_prefs_var.get()))
        self.pref_note = side.label(box, "", muted=True)
        self._sync_use_prefs()

        box = side.section("Roblox settings file", opened=False)
        side.button(box, "Check file", self.check_client_settings)
        side.button(box, "Restore original", self.restore_client_settings)
        side.label(box, "One settings file is shared by all games.", muted=True)
        self._fill_accounts()

    # ---- the "Use Preferences values" tick box
    def use_prefs(self):
        """True: the Preferences values are written at launch. False: only what's set under Launching."""
        saved = self.cfg.get("use_prefs")
        return bool(self.cfg.get("client_overrides")) if saved is None else bool(saved)

    def set_use_prefs(self, on):
        self.cfg["use_prefs"] = bool(on)
        self.save()
        self._sync_use_prefs()

    def from_pref(self, kind):
        """True when this Launching option is being replaced by a Preferences value."""
        return self.use_prefs() and any(k in self.cfg.get("client_overrides", {}) for k in PREF_LINKS[kind])

    def _sync_use_prefs(self):
        if not hasattr(self, "use_prefs_var"):
            return
        self.use_prefs_var.set(self.use_prefs())
        replaced = []
        for kind, label in (("quality", "graphics"), ("fps", "FPS limit"), ("volume", "volume"),
                            ("transparency", "background transparency")):
            on = self.from_pref(kind)
            if on:
                replaced.append(label)       # greyed out while Preferences is in charge of it
            normal = "readonly" if kind in ("quality", "transparency") else "normal"
            self.pref_fields[kind].config(state="disabled" if on else normal)
        count = len(self.cfg.get("client_overrides", {}))
        if not count:
            text = "Nothing is saved in Preferences yet."
        elif not self.use_prefs():
            text = f"Off: your {count} saved value(s) aren't used."
        else:
            text = f"{count} saved value(s) used" + (f", replacing {', '.join(replaced)}." if replaced else ".")
        self.pref_note.config(text=text)

    def preference_changed(self, name, added):
        """Called by the Preferences page: saving a value ticks the box, forgetting the last one unticks it."""
        if added:
            self.set_use_prefs(True)
        elif not self.cfg.get("client_overrides"):
            self.set_use_prefs(False)
        else:
            self._sync_use_prefs()

    def stop_replacing(self, *kinds):
        """You picked values under Launching: untick the box if Preferences would override any of them."""
        if any(self.from_pref(k) for k in kinds):
            self.set_use_prefs(False)

    def active_overrides(self):
        """The Preferences values to write (none while the box is unticked)."""
        return dict(self.cfg.get("client_overrides", {})) if self.use_prefs() else {}

    def _build_size_picker(self, side, box):
        """A list of common sizes plus "Custom", with width and height boxes. size_var holds the result."""
        saved = self.size_var.get()
        custom = saved not in WINDOW_SIZES
        width, _, height = saved.partition("x") if custom else ("", "", "")
        self.size_choice = tk.StringVar(value=CUSTOM_SIZE if custom else saved)
        self.size_w = tk.StringVar(value=width.strip())
        self.size_h = tk.StringVar(value=height.strip())
        side.combo(box, "Window size", self.size_choice, WINDOW_SIZES + [CUSTOM_SIZE])
        side.entry(box, "Custom width", self.size_w, 6)
        side.entry(box, "Custom height", self.size_h, 6)
        self.size_choice.trace_add("write", self._size_picked)
        for var in (self.size_w, self.size_h):
            var.trace_add("write", self._size_typed)

    def _size_picked(self, *_):
        choice = self.size_choice.get()
        self.size_var.set(f"{self.size_w.get().strip()}x{self.size_h.get().strip()}" if choice == CUSTOM_SIZE else choice)

    def _size_typed(self, *_):
        if self.size_choice.get() != CUSTOM_SIZE:
            self.size_choice.set(CUSTOM_SIZE)      # typing a number means you want your own size
        self._size_picked()

    def _launch_preset(self, values):
        quality, volume, delay, *more = values     # your own setups also hold window size and FPS limit
        self.stop_replacing("quality", "volume", *(["fps"] if more else []))   # you want these values
        if more:
            size, fps = more
            if size in WINDOW_SIZES:
                self.size_choice.set(size)
            else:
                width, _, height = size.partition("x")
                self.size_w.set(width.strip())
                self.size_h.set(height.strip())
                self.size_choice.set(CUSTOM_SIZE)
                self.size_var.set(size)
            self.fps_var.set(fps)
        self.q_var.set(quality)
        self.vol_var.set(volume)
        self.delay_var.set(delay)
        self._save_inputs()

    def _fill_accounts(self):
        self.acc_tree.delete(*self.acc_tree.get_children())
        for i, a in enumerate(self.cfg["accounts"]):
            self.acc_tree.insert("", "end", iid=str(i), values=(a["name"], a["user_id"], self.describe(a["name"])))

    def _save_inputs(self):
        self.cfg["place_id"] = self.place_var.get().strip()
        self.cfg["link_code"] = self.code_var.get().strip()
        self.cfg["client_quality"] = self.q_var.get() if self.q_var.get() in QUALITY_CHOICES else QUALITY_CHOICES[0]
        self.cfg["client_volume"] = self.vol_var.get().strip()
        self.cfg["client_fps"] = self.fps_var.get().strip() or FPS_CHOICES[0]
        self.cfg["client_transparency"] = self.trans_var.get()
        self.cfg["window_size"] = self.size_var.get().strip() or WINDOW_SIZES[0]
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
        self.open_account_page(self.cfg["accounts"][int(sel[0])]["name"], "https://www.roblox.com/my/account")

    def open_account_page(self, name, url):
        acc = next((a for a in self.cfg["accounts"] if a["name"] == name), None)
        if not acc:
            messagebox.showinfo("Settings", "Choose an account first.")
            return
        prof = os.path.join(PROFILES_DIR, str(acc["user_id"]))
        if not os.path.isdir(prof):
            messagebox.showinfo("Settings",
                                "This account has no saved browser session (it was added by cookie).\n"
                                "Use 'Login / add account' once for it and this button will work.")
            return
        subprocess.Popen(_child_cmd("--browse", url, prof, f"Roblox settings - {acc['name']}"))

    def check_client_settings(self):
        path = client_settings_path()
        if not path:
            messagebox.showinfo("Client settings", "No Roblox settings file was found in %LOCALAPPDATA%\\Roblox.\n"
                                "Start Roblox once so it creates one, then try again.")
            return
        try:
            with open(path, "r", encoding="utf-8", newline="") as f:
                keys = CLIENT_QUALITY_KEYS + (CLIENT_VOLUME_KEY, CLIENT_FPS_KEY)
                vals = get_client_values(f.read(), keys)
        except OSError as e:
            messagebox.showerror("Client settings", str(e))
            return
        lines = [path, ""] + [f"{k} = {vals.get(k, '(not in this file)')}" for k in keys]
        lines += ["", "Your original settings are saved." if os.path.exists(path + ".multirbx.bak")
                  else "Your original settings will be saved the first time they are changed."]
        messagebox.showinfo("Client settings", "\n".join(lines))

    def restore_client_settings(self):
        path = client_settings_path()
        if not path or not os.path.exists(path + ".multirbx.bak"):
            messagebox.showinfo("Client settings", "There is no saved original to restore yet.")
            return
        if not messagebox.askyesno("Client settings", "Put your original Roblox settings back?\n"
                                   "Running Roblox windows may write their own settings again when they close."):
            return
        try:
            shutil.copyfile(path + ".multirbx.bak", path)
        except OSError as e:
            messagebox.showerror("Client settings", str(e))
            return
        self._update_status("Original Roblox client settings restored")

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
        vol = self.cfg.get("client_volume", "")
        if vol:
            try:
                if not 0 <= float(vol) <= 100:
                    raise ValueError
            except ValueError:
                messagebox.showwarning("Launch", "Volume must be a number from 0 to 100 (or leave it blank).")
                return
        try:
            parse_size(self.cfg["window_size"])
        except ValueError:
            messagebox.showwarning("Launch", "For a custom window size, enter a width and a height from 100 to 9999 "
                                             "(or pick \"Don't change\").")
            return
        try:
            parse_fps(self.cfg["client_fps"])
        except ValueError:
            messagebox.showwarning("Launch", "FPS limit must be a whole number from 5 to 240 (or \"Don't change\").")
            return
        if not self.lock.ok:
            messagebox.showwarning("Launch", "Multi-instance lock isn't held. Close Roblox and restart this app.")
            return
        accounts = [self.cfg["accounts"][int(i)] for i in self.acc_tree.selection()]
        if not accounts:
            return
        self.launching = True
        threading.Thread(target=self._launch_worker, args=(accounts, place), daemon=True).start()

    def _launch_worker(self, accounts, place):
        quality, volume = self.cfg.get("client_quality", QUALITY_CHOICES[0]), self.cfg.get("client_volume", "")
        size = parse_size(self.cfg.get("window_size", ""))
        for n, acc in enumerate(accounts):
            try:                                   # the client reads its settings file as it starts, so set it first
                note = apply_client_settings("" if self.from_pref("quality") else quality,
                                             "" if self.from_pref("volume") else volume,
                                             "" if self.from_pref("fps") else self.cfg.get("client_fps", ""),
                                             "" if self.from_pref("transparency") else
                                             self.cfg.get("client_transparency", ""))
            except Exception as e:
                note = f"client settings NOT applied: {e}"
            mine = self.active_overrides()
            if mine:                               # written after the Launching options, so these win
                try:
                    import preferences
                    skipped = preferences.write_settings(client_settings_path(), mine)
                    note = ", ".join(filter(None, [note, f"{len(mine) - len(skipped)} preference(s)"]))
                except Exception as e:
                    note = ", ".join(filter(None, [note, f"preferences NOT applied: {e}"]))
            self.after(0, lambda a=acc, t=note: self._update_status(f"Launching {a['name']}..." + (f" ({t})" if t else "")))
            try:
                before = roblox_pids()
                ticket = get_ticket(unprotect(acc["cookie"]), place)
                os.startfile(launch_uri(ticket, place, self.cfg["link_code"]))
                deadline = time.time() + 90
                while time.time() < deadline:   # tag the new window with this account's name
                    new = roblox_pids() - before
                    if new:
                        for pid in new:
                            self.labels[pid] = acc["name"]           # at once, for the resize thread
                            self.after(0, self.set_label, pid, acc["name"])   # saved on the UI thread
                            if size:               # on its own thread so the next launch isn't held up
                                threading.Thread(target=self._resize_worker, args=(pid, acc["name"], size),
                                                 daemon=True).start()
                        break
                    time.sleep(1)
            except Exception as e:
                self.launch_error = f"{acc['name']}: {e}"
                self.after(0, lambda a=acc, e=e: messagebox.showerror("Launch", f"{a['name']}: {e}"))
            if n < len(accounts) - 1:
                time.sleep(self.cfg.get("launch_delay", 8))
        self.launching = False
        self.after(0, lambda: self._update_status())

    def _resize_worker(self, pid, name, size):
        got = resize_when_ready(pid, size)
        if got != size:
            why = f"Roblox kept it at {got[0]}x{got[1]}" if got else "no resizable window (is it fullscreen?)"
            self.after(0, lambda: self._update_status(f"{name}: window size not applied, {why}"))

    def _build_anti_afk(self):
        """Sits under the disconnect alerts, outside their on/off switch, so it works either way."""
        self.afk = None
        try:
            from anti_afk import AntiAfk
        except ImportError:
            return                       # anti_afk.py or vision.py is missing: the rest of the app still works
        feature = self.features[0]
        self.afk = AntiAfk(self.pages[feature.title][0], self, save_cfg)
        self.afk.pack(side="bottom", fill="x", before=feature.body)

    def _build_macros(self):
        """Its page sits right under Disconnect alerts in the sidebar."""
        self.macros = None
        try:
            import macro_recorder
        except ImportError:
            return                      # macro_recorder.py or vision.py is missing: just leave the page out
        page = self.add_page("Macros", PAGE_HELP["Macros"])
        self.pages["Macros"][1].pack_configure(after=self.pages["Disconnect alerts"][1])
        self.macros = macro_recorder.MacroTab(page, self, APP_DIR, save_cfg)
        self.macros.pack(fill="both", expand=True)
        self._build_actions()

    def _build_actions(self):
        """Action detector page, right under Macros."""
        try:
            import action_detector
        except ImportError:
            return
        page = self.add_page("Action detector", PAGE_HELP["Action detector"])
        self.pages["Action detector"][1].pack_configure(after=self.pages["Macros"][1])
        self.actions = action_detector.ActionTab(page, self, APP_DIR)
        self.actions.pack(fill="both", expand=True)

    def _build_backup(self):
        try:
            import backup
        except ImportError:
            return                      # backup.py is missing: just leave the page out
        backup.build(self, self.add_page("Backup", PAGE_HELP["Backup"]), APP_DIR, save_cfg)

    def _build_remote(self):
        self.remote = None
        try:
            import remote
        except ImportError:
            return                      # remote.py is missing: just leave the page out
        self.remote = remote.RemoteTab(self.add_page("Phone remote", PAGE_HELP["Phone remote"]), self, save_cfg,
                                       find_window)
        self.remote.pack(fill="both", expand=True)

    # ---- hotkeys page
    def _build_pc_check(self):
        try:
            import pc_check
        except ImportError:
            return                      # pc_check.py is missing: just leave the page out
        self.pc_panel = pc_check.build(self, self.add_page("PC check", PAGE_HELP["PC check"]))

    def _build_preferences(self):
        try:
            import preferences
        except ImportError:
            return                      # preferences.py is missing: just leave the page out
        self.pref_panel = preferences.build(self, self.add_page("Preferences", PAGE_HELP["Preferences"]),
                                            client_settings_path)

    def _build_hotkeys(self):
        page = self.add_page("Hotkeys", PAGE_HELP["Hotkeys"])
        box = ui.card(page, "Your hotkeys", "Click a box, then press the new key (Ctrl, Alt and Shift work too). "
                                            "Clear removes it.")
        grid = ttk.Frame(box, style="Card.TFrame")
        grid.pack(fill="x")
        self.hk_vars, self.hk_status, self._hk_job = {}, {}, None
        self.app_keys = None
        for r, (key, feature, what, *_rest) in enumerate(HOTKEYS):
            ttk.Label(grid, text=f"{feature}\n{what}", style="SideMuted.TLabel", justify="left").grid(
                row=r, column=0, sticky="w", padx=(0, 12), pady=4)
            var = self.hk_vars[key] = tk.StringVar(value=self._hotkey_value(key))
            entry = ttk.Entry(grid, textvariable=var, width=22, state="readonly")
            entry.grid(row=r, column=1, padx=4)
            entry.bind("<FocusIn>", lambda e: self.suspend_hotkeys())
            entry.bind("<FocusOut>", lambda e: self.apply_hotkeys())
            entry.bind("<KeyPress>", lambda e, k=key: self._capture_hotkey(k, e))
            ttk.Button(grid, text="Clear", command=lambda k=key: self.set_hotkey(k, "")).grid(row=r, column=2, padx=4)
            self.hk_status[key] = tk.StringVar()
            ttk.Label(grid, textvariable=self.hk_status[key], style="SideMuted.TLabel").grid(
                row=r, column=3, sticky="w", padx=8)
        ui.toolbar(box, ("Apply all hotkeys", self.apply_hotkeys, True))
        if any(self.hk_vars[key].get() for key, *_rest in APP_HOTKEYS):
            self.after(1000, self.apply_hotkeys)     # saved app keys: register once every page is built
        ttk.Label(box, text="Pause/Break is the emergency stop and can't be changed.",
                  style="SideMuted.TLabel").pack(anchor="w", pady=(6, 0))

    def _ensure_app_hotkeys(self):
        """Start the app's own listener once one of its actions has a key."""
        if self.app_keys or not any(self.hk_vars[key].get() for key, *_rest in APP_HOTKEYS):
            return
        try:
            from vision import HotkeyListener, parse_hotkey
        except ImportError:
            return
        self.app_keys = AppHotkeys(self, parse_hotkey, HotkeyListener)

    def _app_action(self, key):
        """What an app hotkey runs, or None while that feature isn't available."""
        def feature(method):
            return next((getattr(f.tab, method) for f in self.features if f.tab is not None and hasattr(f.tab, method)), None)
        actions = getattr(self, "actions", None)
        if key == "actions":
            return (lambda: actions.stop() if actions.watching() else actions.start()) if actions else None
        if key == "scan":
            return feature("scan_once")
        if key == "prefs":
            return getattr(getattr(self, "pref_panel", None), "apply_now", None)
        if key == "pc":
            return getattr(getattr(self, "pc_panel", None), "run", None)
        return {"launch": self.launch_selected, "front": self.bring_instance_to_front, "resize": self.resize_selected,
                "limits": self.apply_limits, "close": self.kill_selected}.get(key)

    def run_hotkey(self, hid):
        key = next((h[0] for h in HOTKEYS if h[5] == hid and h[6] is None), None)
        action = self._app_action(key) if key else None
        if action:
            action()
        else:
            self.bell()

    def _hotkey_value(self, key):
        _key, _feature, _what, default, settings, *_rest = next(h for h in HOTKEYS if h[0] == key)
        old = self.cfg.get(settings, {}).get("hotkey", default) if settings else default   # from before this page
        return self.cfg.get("hotkeys", {}).get(key, old)

    def _hotkey_tabs(self):
        """(feature page, its tab) for every feature that is switched on and has a hotkey listener."""
        tabs = [(f.title, f.tab) for f in self.features if f.tab is not None and getattr(f.tab, "hk", None)]
        tabs += [("Anti-AFK", self.afk)] if self.afk else []
        tabs += [("@app", self.app_keys)] if getattr(self, "app_keys", None) else []
        return tabs + ([("Macros", self.macros)] if getattr(self, "macros", None) else [])

    def _capture_hotkey(self, key, event):
        from vision import hotkey_from_event    # imported here so switched-off features cost nothing
        action, spec = hotkey_from_event(event)
        if action == "ignore":
            return "break"
        if action == "invalid" or spec.split("+")[-1].upper() == "PAUSE":
            self.hk_status[key].set(f"{spec or 'Pause'} can't be used")
            return "break"
        from vision import collect_hotkey
        collect_hotkey(event.widget, spec if action == "set" else "",
                       lambda text: self.set_hotkey(key, text) and self.focus_set(), self.hk_status[key].set)
        return "break"

    def set_hotkey(self, key, spec):
        for other, feature, what, *_rest in HOTKEYS:
            if spec and other != key and self._hotkeys_clash(spec, self.hk_vars[other].get()):
                self.hk_status[key].set(f"{spec} is already used by {feature}")
                return False
        macro = self.macros.hotkey_user(spec) if getattr(self, "macros", None) else None
        if macro:
            self.hk_status[key].set(f"{spec} is already used by the macro '{macro}'")
            return False
        self.hk_vars[key].set(spec)
        self.cfg["hotkeys"] = {k: v.get() for k, v in self.hk_vars.items()}
        save_cfg(self.cfg)
        self.apply_hotkeys()
        return True

    @staticmethod
    def _hotkeys_clash(a, b):
        """Two hotkeys that would fire each other: the same, one starting the other, or a single key inside a sequence."""
        x, y = ([t.strip().lower() for t in s.split(">") if t.strip()] for s in (a, b))
        if not x or not y:
            return False
        short, long = sorted((x, y), key=len)
        return long[:len(short)] == short or (len(short) == 1 and short[0] in long)

    def suspend_hotkeys(self):
        """While a box is waiting for a key, Windows mustn't swallow it as a hotkey."""
        if self._hk_job:
            self.after_cancel(self._hk_job)
            self._hk_job = None
        for _feature, tab in self._hotkey_tabs():
            tab.hk.update({})

    def apply_hotkeys(self):
        """Release every hotkey first and only then register them again, so two features can swap keys."""
        self.suspend_hotkeys()
        for var in self.hk_status.values():
            var.set("Applying...")
        self._hk_job = self.after(250, self._register_hotkeys)

    def _register_hotkeys(self):
        self._ensure_app_hotkeys()
        for feature, tab in self._hotkey_tabs():
            for key, page, _what, _default, _settings, _hid, name in HOTKEYS:
                if name and page == feature:
                    getattr(tab, name).set(self.hk_vars[key].get())
            tab.hk.update(tab._hotkey_specs())
        self._hk_job = self.after(400, self._hotkey_status)

    def _hotkey_status(self):
        self._hk_job = None
        tabs = dict(self._hotkey_tabs())
        for key, feature, _what, _default, _settings, hid, name in HOTKEYS:
            if name is None and self._app_action(key):
                feature = "@app"
            if not self.hk_vars[key].get():
                text = "Not set"
            elif feature not in tabs:
                text = f"Works once '{feature}' is turned on"
            elif hid in tabs[feature].hk.failed:
                text = "Not working: another program is using it"
            else:
                text = "Active"
            self.hk_status[key].set(text)

    # ---- open games page
    def _build_instances(self):
        body = ttk.Frame(self.inst_tab)
        body.pack(fill="both", expand=True)
        side, main = ui.page(body)

        box = ui.card(main, "Running games", "Select a game to act on it.")
        cols = ("pid", "account", "desc", "cpu", "gpu", "ram", "limits")
        self.inst_tree = ttk.Treeview(box, columns=cols, show="headings", selectmode="extended", height=10)
        for c, t, w in [("pid", "PID", 55), ("account", "Account", 100), ("desc", "Note", 100),
                        ("cpu", "CPU %", 50), ("gpu", "GPU %", 50), ("ram", "RAM (MB)", 70), ("limits", "Limit", 150)]:
            self.inst_tree.heading(c, text=t)
            self.inst_tree.column(c, width=ui.px(self, w))
        self.inst_tree.pack(fill="x")
        self.inst_tree.bind("<Double-1>", self.edit_instance_description)
        ui.toolbar(box, ("Bring to front", self.bring_instance_to_front),
                   ("Set note...", self.edit_instance_description), ("Name game...", self.name_instance),
                   ("Close game", self.kill_selected))

        box = side.section("Window size")
        try:
            start = parse_size(self.cfg.get("window_size", "")) or (1280, 720)
        except ValueError:
            start = (1280, 720)
        self.resize_w = tk.StringVar(value=str(start[0]))
        self.resize_h = tk.StringVar(value=str(start[1]))
        side.presets(box, "Common sizes", {n: n.split("x") for n in WINDOW_SIZES[1:]},
                     lambda v: (self.resize_w.set(v[0]), self.resize_h.set(v[1])))
        side.entry(box, "Width", self.resize_w, 7)
        side.entry(box, "Height", self.resize_h, 7)
        side.button(box, "Resize selected", self.resize_selected, accent=True)
        side.label(box, "Hold Ctrl to select more than one game.", muted=True)

        box = side.section("Limit CPU and RAM")
        self.cpu_lim = tk.StringVar(value="25")
        self.ram_lim = tk.StringVar(value="1500")
        self.limit_setups = ui.quick_setup(
            side, box, self, "limits", LIMIT_PRESETS, lambda v: (self.cpu_lim.set(v[0]), self.ram_lim.set(v[1])),
            lambda: (self.cpu_lim.get(), self.ram_lim.get()))
        side.entry(box, "CPU cap %", self.cpu_lim, 7)
        side.entry(box, "RAM cap MB", self.ram_lim, 7)
        side.button(box, "Apply to selected", self.apply_limits, accent=True)
        side.button(box, "Clear limits", self.clear_limits)
        side.label(box, "Under 1000 MB of RAM makes Roblox stutter.", muted=True)

        box = side.section("Limit GPU use")
        self.gpu_on = tk.BooleanVar(value=self.cfg.get("gpu_limit_on", False))
        self.gpu_max = tk.StringVar(value=str(self.cfg.get("gpu_limit", "40")))
        self.gpu_note = tk.StringVar()
        side.check(box, "Limit games that use the GPU", self.gpu_on)
        side.entry(box, "Max GPU % per game", self.gpu_max, 7)
        ttk.Label(box, textvariable=self.gpu_note, style="Muted.TLabel", wraplength=ui.px(self, 230),
                  justify="left").pack(anchor="w")
        side.label(box, "Works by lowering a game's CPU cap, so it may stutter. It's approximate.", muted=True)

    def _gpu_limit(self, pid, cpu, gpu):
        """One step of the GPU limit for one game. gpu is None when it can't be read."""
        with self.limit_lock:
            if pid not in self.lifted:
                self._gpu_step(pid, cpu, gpu)

    def _gpu_step(self, pid, cpu, gpu):
        cap = self.gpu_caps.get(pid)
        ceiling = self.manual_cpu.get(pid, 100)
        try:
            target = float(self.gpu_max.get())
        except ValueError:
            target = 0
        if not self.gpu_on.get() or not 5 <= target <= 100:
            new = None
        elif gpu is None:
            new = cap
        else:
            new = next_gpu_cap(cap, cpu, gpu, target, ceiling)
        if new == cap or pid in self.gpu_failed:
            return
        try:
            self.limiter.set_cpu(pid, ceiling if new is None else new)
        except Exception as e:
            self.gpu_failed.add(pid)
            self._update_status(f"GPU limit: couldn't limit PID {pid}: {e}")
            return
        if new is None:
            self.gpu_caps.pop(pid, None)
        else:
            self.gpu_caps[pid] = new

    def _gpu_status(self, usage):
        settings = (bool(self.gpu_on.get()), self.gpu_max.get().strip())
        if settings != (self.cfg.get("gpu_limit_on", False), str(self.cfg.get("gpu_limit", "40"))):
            self.cfg["gpu_limit_on"], self.cfg["gpu_limit"] = settings
            self.save()
        try:
            valid = 5 <= float(settings[1]) <= 100
        except ValueError:
            valid = False
        if usage is None:
            note = "This PC doesn't report GPU use per game, so the limit can't work here."
        elif not settings[0]:
            note = "Off."
        elif not valid:
            note = "Enter a number from 5 to 100."
        else:
            note = f"On. Limiting {len(self.gpu_caps)} game(s) right now."
        self.gpu_note.set(note)

    # ---- lifting limits for a macro's turn (called from the macro's thread: no Tk in here)
    def lift_limits(self, pid):
        """Take the CPU and RAM caps off one game. -> True when it had any."""
        with self.limit_lock:
            if pid not in self.manual_cpu and pid not in self.gpu_caps:
                return False
            self.lifted.add(pid)
            try:
                self.limiter.clear(pid)
            except Exception:
                return False                                # restore_limits still puts them back
            return True

    def restore_limits(self, pid):
        with self.limit_lock:
            if pid not in self.lifted:
                return
            self.lifted.discard(pid)
            try:
                cpu = self.gpu_caps.get(pid, self.manual_cpu.get(pid))
                if cpu is not None:
                    self.limiter.set_cpu(pid, cpu)
                if pid in self.manual_ram:
                    self.limiter.set_ram(pid, self.manual_ram[pid])
            except Exception:
                pass                                        # the game has most likely closed

    def destroy(self):
        if getattr(self, "remote", None):
            self.remote.shutdown()
        if getattr(self, "actions", None):
            self.actions.shutdown()
        if getattr(self, "macros", None):
            self.macros.shutdown()                         # lets go of any key a macro is holding
        for pid in list(getattr(self, "gpu_caps", {})):    # don't leave games throttled after closing
            try:
                self.limiter.set_cpu(pid, self.manual_cpu.get(pid, 100))
            except Exception:
                pass
        self.gpu_caps = {}
        super().destroy()

    def _selected_pids(self):
        return [int(self.inst_tree.item(i)["values"][0]) for i in self.inst_tree.selection()]

    def resize_selected(self):
        try:
            size = parse_size(f"{self.resize_w.get().strip()}x{self.resize_h.get().strip()}")
        except ValueError:
            messagebox.showwarning("Window size", "Enter a width and a height from 100 to 9999.")
            return
        pids = self._selected_pids()
        if not pids:
            messagebox.showinfo("Window size", "Select a game in the list first.")
            return
        failed = []
        for pid in pids:
            why = force_resize(pid, size)
            if why:
                failed.append(f"{self.labels.get(pid, '?')} (PID {pid}): {why}")
        self._update_status(f"Resized {len(pids) - len(failed)} of {len(pids)} game(s) to {size[0]}x{size[1]}.")
        if failed:
            messagebox.showwarning("Window size", "\n".join(failed))

    def apply_limits(self):
        try:
            cpu, ram = int(self.cpu_lim.get()), int(self.ram_lim.get())
        except ValueError:
            messagebox.showwarning("Limits", "CPU and RAM must be whole numbers.")
            return
        errors = []
        for pid in self._selected_pids():
            try:
                with self.limit_lock:
                    if pid not in self.lifted:              # mid-turn: applied when the macro's turn ends
                        self.limiter.set_cpu(pid, cpu)
                        self.limiter.set_ram(pid, ram)
                    self.manual_cpu[pid] = max(1, min(100, cpu))
                    self.manual_ram[pid] = ram
                    self.gpu_caps.pop(pid, None)
                self.limits[pid] = f"CPU {cpu}% / RAM {ram} MB"
                self.gpu_failed.discard(pid)
            except Exception as e:
                errors.append(f"PID {pid}: {e}")
        if errors:
            messagebox.showerror("Limits", "\n".join(errors))

    def clear_limits(self):
        for pid in self._selected_pids():
            try:
                with self.limit_lock:
                    self.limiter.clear(pid)
                    self.manual_cpu.pop(pid, None)
                    self.manual_ram.pop(pid, None)
                    self.gpu_caps.pop(pid, None)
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
        usage = self.gpu_meter.read()
        self.usage = {}
        for pid in sorted(pids):
            try:
                p = self.procs.setdefault(pid, psutil.Process(pid))
                cpu = p.cpu_percent(None) / (psutil.cpu_count() or 1)
                ram = p.memory_info().rss / 1024 / 1024
            except psutil.Error:
                continue
            gpu = None if usage is None else usage.get(pid, 0.0)
            self.usage[pid] = (cpu, ram, gpu)
            self._gpu_limit(pid, cpu, gpu)
            limit = self.limits.get(pid, "")
            if pid in self.gpu_caps:
                limit = f"{limit}{', ' if limit else ''}GPU: CPU {self.gpu_caps[pid]}%"
            iid = self.inst_tree.insert("", "end", iid=str(pid), values=(
                pid, self.labels.get(pid, "?"), self.describe(_inst_key(pid, self.labels.get(pid, "?"))),
                f"{cpu:.0f}", "?" if gpu is None else f"{gpu:.0f}", f"{ram:.0f}", limit))
            if pid in selected:
                self.inst_tree.selection_add(iid)
        for pid in list(self.procs):
            if pid not in pids:
                self.procs.pop(pid, None)
                self.limits.pop(pid, None)
                self.limiter.jobs.pop(pid, None)
                self.manual_cpu.pop(pid, None)
                self.manual_ram.pop(pid, None)
                self.lifted.discard(pid)
                self.gpu_caps.pop(pid, None)
                self.gpu_failed.discard(pid)
        self._gpu_status(usage)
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
