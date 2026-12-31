"""
Vision tools for MultiRBX (Windows):
  * capture a Roblox window's picture even when other windows cover it (it must not be minimized)
  * snapshot tool: drag a box on the picture to save an item, then find + click it
  * OCR: read text in each instance and click on a word/phrase
  * click inside a window three ways: background messages, a brief focus switch, or focus-and-hold
  * background keyboard input (Roblox UI navigation) as a 'ghost click' alternative to mouse messages
  * global hotkeys to switch auto-click and the disconnect watch on/off

Needs:  python -m pip install opencv-python numpy pillow
OCR:    python -m pip install rapidocr-onnxruntime     (or install Tesseract + pip install pytesseract)
"""
import ctypes
import ctypes.wintypes as wt
import gc
import json
import os
import re
import threading
import time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import samples
import ui

try:
    import cv2
    import numpy as np
    from PIL import Image, ImageGrab, ImageTk
    DEPS_OK, DEPS_ERR = True, ""
except ImportError as _e:
    DEPS_OK, DEPS_ERR = False, str(_e)

# ---------------------------------------------------------------- win32 plumbing
user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

user32.GetDC.argtypes, user32.GetDC.restype = [wt.HWND], wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
user32.MapVirtualKeyW.argtypes, user32.MapVirtualKeyW.restype = [wt.UINT, wt.UINT], wt.UINT
user32.IsIconic.argtypes = [wt.HWND]
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
user32.GetForegroundWindow.restype = wt.HWND
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
kernel32.GetCurrentThreadId.restype = wt.DWORD
kernel32.GetCurrentThread.restype = wt.HANDLE
kernel32.SetThreadPriority.argtypes = [wt.HANDLE, ctypes.c_int]
gdi32.CreateCompatibleDC.argtypes, gdi32.CreateCompatibleDC.restype = [wt.HDC], wt.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
gdi32.SelectObject.argtypes, gdi32.SelectObject.restype = [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]

WM_ACTIVATE, WM_SETFOCUS = 0x0006, 0x0007
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
VK_SHIFT, VK_CONTROL = 0x10, 0x11
_EXTENDED_KEYS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}   # need the 'extended' flag
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0200, 0x0201, 0x0202
MK_LBUTTON = 0x0001
SW_RESTORE = 9
WM_HOTKEY, WM_APP, WM_QUIT, MOD_NOREPEAT = 0x0312, 0x8000, 0x0012, 0x4000
MOUSEEVENTF_MOVE, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0001, 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010


class CaptureError(RuntimeError):
    pass


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


def find_hwnd(pid):
    """Main visible top-level window of a process."""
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


def client_size(hwnd):
    r = wt.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(r))
    return r.right, r.bottom


# ---------------------------------------------------------------- capture (BGR numpy frames)
def _check_window(hwnd):
    w, h = client_size(hwnd)
    if user32.IsIconic(hwnd) or w <= 0 or h <= 0:
        raise CaptureError("Window is minimized, and Windows can't draw a minimized game window. "
                           "Restore it - it can sit behind other windows.")
    return w, h


def capture_printwindow(hwnd):
    w, h = _check_window(hwnd)
    hdc = user32.GetDC(hwnd)
    if not hdc:
        raise CaptureError("Couldn't get the window's device context.")
    mem = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    old = gdi32.SelectObject(mem, bmp)
    try:
        user32.PrintWindow(hwnd, mem, 0x1 | 0x2)   # PW_CLIENTONLY | PW_RENDERFULLCONTENT
        bi = BITMAPINFOHEADER()
        bi.biSize, bi.biWidth, bi.biHeight = ctypes.sizeof(bi), w, -h
        bi.biPlanes, bi.biBitCount, bi.biCompression = 1, 32, 0
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bi), 0)
        return np.frombuffer(buf, np.uint8).reshape(h, w, 4)[:, :, :3].copy()
    finally:
        gdi32.SelectObject(mem, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(hwnd, hdc)


def capture_screen(hwnd):
    """Plain screenshot of the window area - the window must be visible and uncovered."""
    w, h = _check_window(hwnd)
    pt = wt.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    img = ImageGrab.grab(bbox=(pt.x, pt.y, pt.x + w, pt.y + h), all_screens=True)
    return np.array(img)[:, :, ::-1].copy()


def capture(hwnd, mode):
    return capture_screen(hwnd) if mode == "screen" else capture_printwindow(hwnd)


def is_blank(frame):
    return int(frame.max()) <= 3


# ---------------------------------------------------------------- clicking (client coordinates)
def click_background(hwnd, x, y):
    """Send mouse messages straight to the window. Doesn't touch your cursor or focus.
    Some games ignore this when they aren't the active window."""
    lp = ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)
    user32.PostMessageW(hwnd, WM_ACTIVATE, 1, 0)
    user32.PostMessageW(hwnd, WM_SETFOCUS, 0, 0)
    user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lp)
    time.sleep(0.03)
    user32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp)
    time.sleep(0.05)
    user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp)


def _post_key(hwnd, vk, down):
    scan = user32.MapVirtualKeyW(vk, 0)
    lp = 1 | (scan << 16) | ((1 << 24) if vk in _EXTENDED_KEYS else 0)
    if not down:
        lp |= (1 << 30) | (1 << 31)
    user32.PostMessageW(hwnd, WM_KEYDOWN if down else WM_KEYUP, vk, lp)


def press_keys_background(hwnd, seq, hold=0.05, gap=0.15):
    """'Ghost' keystrokes: key messages posted straight to the window - no focus change, no cursor.
    seq is [(modifier flags, virtual-key)] from parse_key_sequence. Only Ctrl and Shift are used."""
    user32.PostMessageW(hwnd, WM_ACTIVATE, 1, 0)
    user32.PostMessageW(hwnd, WM_SETFOCUS, 0, 0)
    for mods, vk in seq:
        held = [k for flag, k in ((0x2, VK_CONTROL), (0x4, VK_SHIFT)) if mods & flag]
        for k in held:
            _post_key(hwnd, k, True)
        _post_key(hwnd, vk, True)
        time.sleep(hold)
        _post_key(hwnd, vk, False)
        for k in reversed(held):
            _post_key(hwnd, k, False)
        time.sleep(gap)


def focus_begin(hwnd):
    """Bring the window forward and remember what had focus + where your cursor was."""
    prev_fg = user32.GetForegroundWindow()
    cur = wt.POINT()
    user32.GetCursorPos(ctypes.byref(cur))
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.3)
    me = kernel32.GetCurrentThreadId()
    fg_thread = user32.GetWindowThreadProcessId(prev_fg, None) if prev_fg else 0
    if fg_thread:
        user32.AttachThreadInput(me, fg_thread, True)
    user32.SetForegroundWindow(hwnd)
    if fg_thread:
        user32.AttachThreadInput(me, fg_thread, False)
    time.sleep(0.15)
    return prev_fg, cur


def _cursor_at(sx, sy):
    p = wt.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return abs(p.x - sx) <= 1 and abs(p.y - sy) <= 1


def move_cursor_verified(sx, sy, tries=6):
    """Move the real cursor to (sx, sy) and poll until Windows reports it is really there.
    A tiny real mouse movement is sent first so the game updates its hover/click position."""
    for _ in range(tries):
        user32.SetCursorPos(sx, sy)
        user32.mouse_event(MOUSEEVENTF_MOVE, 1, 0, 0, 0)
        user32.mouse_event(MOUSEEVENTF_MOVE, -1, 0, 0, 0)
        user32.SetCursorPos(sx, sy)
        time.sleep(0.03)
        if _cursor_at(sx, sy):
            return True
        time.sleep(0.05)
    return False


def click_in_focus(hwnd, x, y, right=False, hold=0.05):
    """Click at client coordinates (x, y) of a window that is already in front.
    Returns False (and doesn't click) if the cursor could not be placed on the target."""
    pt = wt.POINT(int(x), int(y))
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    if not move_cursor_verified(pt.x, pt.y):
        return False
    time.sleep(0.05)                       # let the game register the hover
    if not _cursor_at(pt.x, pt.y) and not move_cursor_verified(pt.x, pt.y):
        return False                       # something moved the cursor away (e.g. you) and it won't go back
    down, up = ((MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP) if right else
                (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))
    user32.mouse_event(down, 0, 0, 0, 0)
    time.sleep(hold)
    user32.mouse_event(up, 0, 0, 0, 0)
    return True


def focus_end(state, hwnd):
    prev_fg, cur = state
    time.sleep(0.1)
    user32.SetCursorPos(cur.x, cur.y)
    if prev_fg and prev_fg != hwnd:
        user32.SetForegroundWindow(prev_fg)


def click_foreground(hwnd, x, y):
    """One real click: focus the window, click, then put your cursor and focus back."""
    state = focus_begin(hwnd)
    try:
        return click_in_focus(hwnd, x, y)
    finally:
        focus_end(state, hwnd)


def abort_pressed():
    return bool(user32.GetAsyncKeyState(0x13) & 0x8000)   # Pause/Break


def move_in_focus(hwnd, x, y):
    """Put the real cursor on client position (x, y) of a window that is in front. False if it won't go there."""
    pt = wt.POINT(int(x), int(y))
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return move_cursor_verified(pt.x, pt.y)


def _keybd(vk, up):
    scan = user32.MapVirtualKeyW(vk, 0)
    user32.keybd_event(vk, scan, (0x2 if up else 0) | (0x1 if vk in _EXTENDED_KEYS else 0), 0)


def press_keys_focused(seq, hold=0.06, gap=0.12):
    """Real keystrokes for whichever window has focus (call after focus_begin). seq: [(mods, vk)]."""
    for mods, vk in seq:
        held = [k for flag, k in ((0x2, VK_CONTROL), (0x4, VK_SHIFT)) if mods & flag]
        for k in held:
            _keybd(k, False)
        _keybd(vk, False)
        time.sleep(hold)
        _keybd(vk, True)
        for k in reversed(held):
            _keybd(k, True)
        time.sleep(gap)


class Coordinator:
    """Shared by every feature so they never fight over the mouse and window focus.
    Priority (lower number wins):  1 = disconnect detector,  2 = item clicker,  3 = key clicker.
    * Only one feature at a time may hold the mouse/focus; a higher priority one that is waiting gets it first.
    * A holder that is lower priority than someone waiting should call should_yield() and let go.
    * Instances the disconnect detector has flagged are off limits to the clickers."""

    def __init__(self):
        self._cv = threading.Condition()
        self._holder = None
        self._waiting = []
        self._disconnected = set()
        self._used = {}                # priority -> when it last let go
        self.afk_round = threading.Event()   # set while Anti-AFK is going round the games

    def quiet_for(self, prio):
        """Seconds since anything more important than `prio` used the mouse and focus (0 while one does)."""
        with self._cv:
            if (self._holder is not None and self._holder < prio) or any(w < prio for w in self._waiting):
                return 0.0
            last = max((t for p, t in self._used.items() if p < prio), default=0.0)
            return time.time() - last

    def acquire(self, prio, stop_evt=None):
        with self._cv:
            self._waiting.append(prio)
            try:
                while self._holder is not None or any(w < prio for w in self._waiting):
                    if stop_evt is not None and stop_evt.is_set():
                        return False
                    self._cv.wait(0.1)
                self._holder = prio
                return True
            finally:
                self._waiting.remove(prio)
                self._cv.notify_all()

    def release(self):
        with self._cv:
            if self._holder is not None:
                self._used[self._holder] = time.time()
            self._holder = None
            self._cv.notify_all()

    def should_yield(self, prio):
        with self._cv:
            return any(w < prio for w in self._waiting)

    def set_disconnected(self, pids):
        with self._cv:
            self._disconnected = set(pids)

    def is_disconnected(self, pid):
        with self._cv:
            return pid in self._disconnected


COORD = Coordinator()


def instance_key(pid, label):
    """Setups belong to the account an instance was launched for, so they survive restarts."""
    return label if label and label != "?" else f"pid{pid}"


def merge_order(saved_order, running_keys, profile_keys):
    """Keep the user's hierarchy; new instances/profiles join at the bottom."""
    wanted = set(running_keys) | set(profile_keys)
    order = [k for k in saved_order if k in wanted]
    for k in list(profile_keys) + list(running_keys):
        if k not in order:
            order.append(k)
    return order


def detector_names(assign, key):
    """Snapshots the disconnect check looks for on an instance: those for all instances ('*'), then its own."""
    names = list(assign.get("*", []))
    names += [n for n in assign.get(key, []) if n not in names]
    return names


def priority_order(saved, running):
    """Click priority, top first. Keeps your order, remembers closed accounts, adds new games at the bottom.
    Unnamed games (pid1234) are dropped once closed, since their number never comes back."""
    order = [k for k in saved if k in running or not re.fullmatch(r"pid\d+", k)]
    order += [k for k in running if k not in order]
    return order


def do_click(hwnd, x, y, mode):
    return (click_foreground if mode == "foreground" else click_background)(hwnd, x, y)


# ---------------------------------------------------------------- snapshot matching + OCR
def _edges(img):
    g = cv2.GaussianBlur(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (3, 3), 0)
    return cv2.dilate(cv2.Canny(g, 50, 150), np.ones((3, 3), np.uint8))


def template_scale(frame_w, ref_w):
    """Factor a snapshot is resized by when this window is a different size than where it was taken."""
    if ref_w and ref_w > 0:
        s = frame_w / ref_w
        if abs(s - 1) > 0.02:
            return s
    return 1.0


def find_template(frame, tmpl, ref_w, shape=False):
    """Best match of tmpl in frame. The snapshot is rescaled if this window's size differs from the
    one it was taken in. shape=True compares outlines only, so the colour of whatever sits behind the
    item doesn't matter. Returns (center_x, center_y, score) or None if it can't fit."""
    fh, fw = frame.shape[:2]
    th, tw = tmpl.shape[:2]
    s = template_scale(fw, ref_w)
    if s != 1.0:
        tmpl = cv2.resize(tmpl, (max(1, int(tw * s)), max(1, int(th * s))),
                          interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_LINEAR)
        th, tw = tmpl.shape[:2]
    if th > fh or tw > fw or th < 2 or tw < 2:
        return None
    if shape:
        frame, tmpl = _edges(frame), _edges(tmpl)
        if int(np.count_nonzero(tmpl)) < 20:      # flat snapshot: no outline to compare
            return tw // 2, th // 2, 0.0
    elif float(tmpl.std()) < 2.0:                 # a flat colour can't be told apart anywhere (OpenCV reports 1.0)
        return tw // 2, th // 2, 0.0
    res = cv2.matchTemplate(frame, tmpl, cv2.TM_CCOEFF_NORMED)
    _, mx, _, loc = cv2.minMaxLoc(res)
    if not np.isfinite(mx):
        mx = 0.0
    return loc[0] + tw // 2, loc[1] + th // 2, float(mx)


def find_text(lines, query):
    """lines: [(text, (x, y, w, h), conf)]. Returns (cx, cy) of the best line containing query."""
    q = query.lower().strip()
    if not q:
        return None
    best = None
    for text, (x, y, w, h), _conf in lines:
        t = text.lower()
        i = t.find(q)
        if i >= 0:
            n = max(len(t), 1)
            cand = (len(q) / n, int(x + w * (i + len(q) / 2) / n), int(y + h / 2))
            if best is None or cand[0] > best[0]:
                best = cand
    return None if best is None else (best[1], best[2])


class OcrEngine:
    """Tries RapidOCR (pip only) first, then Tesseract. Loaded on first use."""

    def __init__(self):
        self.kind, self.engine, self.lock = None, None, threading.Lock()

    def _load(self):
        if self.kind:
            return
        try:
            from rapidocr_onnxruntime import RapidOCR
            self.engine, self.kind = RapidOCR(), "rapid"
            return
        except Exception:
            pass
        try:
            import pytesseract
            pytesseract.get_tesseract_version()
            self.kind = "tess"
            return
        except Exception:
            pass
        raise RuntimeError("No OCR engine installed. Run:  python -m pip install rapidocr-onnxruntime\n"
                           "(or install Tesseract and  pip install pytesseract)")

    def read(self, bgr):
        with self.lock:
            self._load()
            if self.kind == "rapid":
                res, _ = self.engine(bgr)
                out = []
                for box, text, score in res or []:
                    xs, ys = [p[0] for p in box], [p[1] for p in box]
                    out.append((text, (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)), float(score)))
                return out
            import pytesseract
            data = pytesseract.image_to_data(Image.fromarray(bgr[:, :, ::-1]),
                                             output_type=pytesseract.Output.DICT)
            grouped = {}
            for i, txt in enumerate(data["text"]):
                if not str(txt).strip():
                    continue
                key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
                x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
                g = grouped.setdefault(key, {"t": [], "x0": x, "y0": y, "x1": x + w, "y1": y + h})
                g["t"].append(str(txt))
                g["x0"], g["y0"] = min(g["x0"], x), min(g["y0"], y)
                g["x1"], g["y1"] = max(g["x1"], x + w), max(g["y1"], y + h)
            return [(" ".join(g["t"]), (g["x0"], g["y0"], g["x1"] - g["x0"], g["y1"] - g["y0"]), 1.0)
                    for g in grouped.values()]


_SHARED_OCR = OcrEngine()
_ocr_users = 0


def ocr_acquire():
    """One OCR model shared by every feature that needs it."""
    global _ocr_users
    _ocr_users += 1
    return _SHARED_OCR


def ocr_release():
    """The model is freed from memory once the last feature using it is switched off."""
    global _ocr_users
    _ocr_users = max(0, _ocr_users - 1)
    if _ocr_users == 0:
        _SHARED_OCR.engine, _SHARED_OCR.kind = None, None
        gc.collect()


# ---------------------------------------------------------------- global hotkeys
_VK = {"PAUSE": 0x13, "INSERT": 0x2D, "DELETE": 0x2E, "HOME": 0x24, "END": 0x23, "PAGEUP": 0x21,
       "PAGEDOWN": 0x22, "SPACE": 0x20, "TAB": 0x09, "ENTER": 0x0D, "UP": 0x26, "DOWN": 0x28,
       "LEFT": 0x25, "RIGHT": 0x27, "SCROLLLOCK": 0x91, "PRINTSCREEN": 0x2C,
       "BACKSLASH": 0xDC, "ESC": 0x1B, "ESCAPE": 0x1B}
_MODS = {"ALT": 0x1, "CTRL": 0x2, "SHIFT": 0x4, "WIN": 0x8}


SEQUENCE = -1                                  # "modifier flags" value that marks a key sequence
SEQ_GAP, SEQ_MAX = 1.5, 6                      # seconds allowed between keys, most keys in one hotkey


def parse_hotkey(text):
    """'Ctrl+Shift+F6' -> (modifier flags, virtual-key code); 'F8 > G > H' -> (SEQUENCE, (those pairs...)).
    None if unsupported."""
    if ">" in text:
        steps = [parse_hotkey(t.strip()) for t in text.split(">")]
        if not 2 <= len(steps) <= SEQ_MAX or any(s is None or s[0] == SEQUENCE for s in steps):
            return None
        return SEQUENCE, tuple(steps)
    parts = [p.strip().upper() for p in text.split("+") if p.strip()]
    if not parts:
        return None
    mods = 0
    for m in parts[:-1]:
        flag = _MODS.get(m)
        if flag is None:
            return None
        mods |= flag
    key = parts[-1]
    vk = _VK.get(key)
    if vk is None:
        if re.fullmatch(r"F([1-9]|1\d|2[0-4])", key):
            vk = 0x70 + int(key[1:]) - 1
        elif re.fullmatch(r"NUM[0-9]", key):
            vk = 0x60 + int(key[3])
        elif re.fullmatch(r"VK:(0X[0-9A-F]+|\d+)", key):      # any raw virtual-key code, e.g. vk:222
            vk = int(key[3:], 0)
            if not 1 <= vk <= 254:
                return None
        elif len(key) == 1 and key.isalnum():
            vk = ord(key)           # letters and digits share their virtual-key codes
        else:
            return None
    return mods, vk


def parse_key_sequence(text):
    """'Backslash, Right, Enter' -> [(mods, vk), ...]. Empty text -> []. None if a key isn't known.
    A lone backslash character also means the Backslash key; vk:222 gives a raw virtual-key code
    (for keyboard layouts where Roblox's toggle sits on a different key)."""
    out = []
    for tok in (t.strip() for t in (text or "").split(",")):
        if not tok:
            continue
        parsed = parse_hotkey(re.sub(r"\\$", "BACKSLASH", tok))
        if parsed is None or parsed[0] & 0x9:      # Alt / Win aren't supported in ghost input
            return None
        out.append(parsed)
    return out


_MODIFIER_KEYSYMS = {"Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R", "Meta_L", "Meta_R",
                     "Super_L", "Super_R", "Caps_Lock", "Num_Lock"}


def hotkey_from_event(event):
    """Tk key event -> ('ignore'|'clear'|'set'|'invalid', 'Ctrl+F6'). Used by the hotkey boxes."""
    ks = event.keysym
    if ks in _MODIFIER_KEYSYMS:
        return "ignore", ""
    if ks in ("Escape", "BackSpace", "Delete"):
        return "clear", ""
    names = {"Prior": "PageUp", "Next": "PageDown", "Return": "Enter", "space": "Space"}
    name = names.get(ks) or ("Num" + ks[3:] if ks.startswith("KP_") and ks[3:].isdigit() else
                             ks.upper() if len(ks) == 1 else ks)
    mods = [m for flag, m in ((0x4, "Ctrl"), (0x20000, "Alt"), (0x1, "Shift")) if event.state & flag]
    spec = "+".join(mods + [name])
    return ("set", spec) if parse_hotkey(spec) else ("invalid", spec)


def collect_hotkey(widget, spec, commit, show):
    """Gather the keys typed into a hotkey box; a short pause ends the sequence."""
    steps = getattr(widget, "_steps", []) + [spec]
    if getattr(widget, "_job", None):
        widget.after_cancel(widget._job)
    widget._steps, widget._job = steps[:SEQ_MAX], None
    if spec == "":                              # cleared
        widget._steps = []
        commit("")
        return
    show(" > ".join(widget._steps) + " ...")

    def done():
        text, widget._steps, widget._job = " > ".join(widget._steps), [], None
        commit(text)
    widget._job = widget.after(1200, done)


class _SequenceWatcher:
    """Fires multi-key hotkeys. Polls the keyboard only while at least one is assigned; keys still reach the game."""

    def __init__(self):
        self.lock, self.thread, self.entries = threading.Lock(), None, {}   # (listener, id) -> [steps, done, time]

    def set(self, listener, sequences):
        with self.lock:
            self.entries = {k: v for k, v in self.entries.items() if k[0] is not listener}
            self.entries.update({(listener, hid): [steps, 0, 0.0] for hid, steps in sequences.items()})
            if self.entries and self.thread is None:
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()

    def _run(self):
        codes = [vk for vk in range(0x08, 0xFF) if vk not in (0x10, 0x11, 0x12, 0x5B, 0x5C) and not 0xA0 <= vk <= 0xA5]
        down = {vk for vk in codes if user32.GetAsyncKeyState(vk) & 0x8000}
        while True:
            time.sleep(0.02)
            now_down = {vk for vk in codes if user32.GetAsyncKeyState(vk) & 0x8000}
            pressed, down = now_down - down, now_down
            if pressed:
                mods = sum(flag for flag, vk in ((0x1, 0x12), (0x2, 0x11), (0x4, 0x10), (0x8, 0x5B))
                           if user32.GetAsyncKeyState(vk) & 0x8000)
                for vk in pressed:
                    self._press((mods, vk))
            with self.lock:
                if not self.entries:
                    self.thread = None
                    return

    def _press(self, key):
        fired = []
        with self.lock:
            now = time.time()
            for (listener, hid), e in self.entries.items():
                steps, done, last = e
                if done and now - last > SEQ_GAP:
                    done = 0
                done = done + 1 if steps[done] == key else (1 if steps[0] == key else 0)
                if done == len(steps):
                    fired.append((listener, hid))
                    done = 0
                e[1], e[2] = done, now
        for listener, hid in fired:
            try:
                listener.on_hotkey(hid)
            except Exception:
                pass


_sequences = _SequenceWatcher()


class HotkeyListener:
    """System-wide hotkeys via RegisterHotKey: no polling, zero CPU while idle."""

    def __init__(self, on_hotkey, on_error):
        self.on_hotkey, self.on_error = on_hotkey, on_error
        self.specs, self.tid, self.thread = {}, 0, None
        self.failed = set()                    # ids Windows refused to register last time
        self.ready = threading.Event()

    def start(self, specs):
        self.specs = specs
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.ready.wait(2)

    def update(self, specs):
        self.specs = specs
        if self.tid:
            user32.PostThreadMessageW(self.tid, WM_APP, 0, 0)

    def stop(self):
        _sequences.set(self, {})
        if self.tid:
            user32.PostThreadMessageW(self.tid, WM_QUIT, 0, 0)

    def _register(self, active):
        for hid in list(active):
            user32.UnregisterHotKey(None, hid)
            active.discard(hid)
        self.failed = set()
        specs = dict(self.specs)
        _sequences.set(self, {hid: vk for hid, (mods, vk, _text) in specs.items() if mods == SEQUENCE})
        for hid, (mods, vk, text) in specs.items():
            if mods == SEQUENCE:
                continue
            if user32.RegisterHotKey(None, hid, mods | MOD_NOREPEAT, vk):
                active.add(hid)
            else:
                self.failed.add(hid)
                self.on_error(f"Couldn't register hotkey {text} - another program already uses it.")

    def _run(self):
        self.tid = kernel32.GetCurrentThreadId()
        msg, active = wt.MSG(), set()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)    # creates this thread's message queue
        self._register(active)
        self.ready.set()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                self.on_hotkey(int(msg.wParam))
            elif msg.message == WM_APP:
                self._register(active)
        for hid in active:
            user32.UnregisterHotKey(None, hid)
        self.tid = 0


# ---------------------------------------------------------------- GUI tab
CAP_MODES = {"Background (works when covered)": "bg", "Screen (window must be visible)": "screen"}
CLICK_MODES = {
    "1. Background (no cursor/focus)": "background",
    "2. Brief focus per click (more reliable)": "foreground",
    "3. Focus & hold until gone (most reliable)": "hold",
}
BG_INPUTS = {"Mouse messages": "mouse", "Keyboard keys (UI navigation)": "keys", "Keys, then mouse": "both"}
HOLD_LIMIT = 20.0      # seconds a hold may last before it gives up
HOLD_CLICK_EVERY = 0.3
CLAIM_SETTLE = 1.0     # after a click, look again this much later before letting other features back in
MODES = {"Image snapshot": "image", "Text (OCR)": "text"}
SCOPES = {"Selected instance": "one", "All instances": "all"}
VIEW_W, VIEW_H = 560, 330
KEYWORD_PRESETS = {
    "Any disconnect (default)": "disconnected, error code, lost connection, reconnect",
    "Kicked only": "you were kicked, error code: 267",
    "Connection lost only": "lost connection, error code: 277, error code: 279",
}
FIND_PRESETS = {   # match, check every, cooldown
    "Balanced (default)": ("0.85", "1.0", "3"), "Strict (fewer false clicks)": ("0.92", "1.0", "3"),
    "Loose (hard to match)": ("0.75", "1.0", "3"), "Light on CPU": ("0.85", "3", "8"),
}


class DetectorAssigner(tk.Toplevel):
    """Which saved snapshots each instance's disconnect check looks for. '(all instances)' applies to every one."""

    def __init__(self, parent, app):
        super().__init__(parent)
        self.title("Disconnect detector - assign snapshots")
        self.transient(parent.winfo_toplevel())
        self.app = app
        self.rows, self.lib_rows = [], []
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=6, pady=6)
        left = ttk.LabelFrame(body, text="Instance (select one)")
        left.pack(side="left", fill="both", expand=True, padx=(0, 6))
        self.inst = tk.Listbox(left, height=10, width=48, exportselection=False)
        self.inst.pack(fill="both", expand=True, padx=4, pady=4)
        right = ttk.LabelFrame(body, text="Saved snapshots (highlight one or more)")
        right.pack(side="left", fill="both", expand=True)
        self.lib = tk.Listbox(right, height=10, width=26, selectmode="extended", exportselection=False)
        self.lib.pack(fill="both", expand=True, padx=4, pady=4)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Button(bar, text="Assign highlighted to selected instance", command=self.assign).pack(side="left")
        ttk.Button(bar, text="Remove highlighted from it", command=self.unassign).pack(side="left", padx=6)
        ttk.Button(bar, text="Close", command=self.destroy).pack(side="right")
        ttk.Label(self, foreground="gray", justify="left", text=(
            "Make a snapshot of the disconnect screen first: capture an instance that shows it, drag a box over the "
            "message, press 'Save selection as snapshot'.\nA snapshot assigned to '(all instances)' is checked on "
            "every instance. Changes apply the next time you press Start watching.")).pack(anchor="w", padx=6, pady=(0, 6))
        self._refresh(select="*")

    def _assign(self):
        return self.app.cfg.setdefault("detector_assign", {})

    def _selected(self):
        sel = self.inst.curselection()
        return self.rows[sel[0]] if sel and sel[0] < len(self.rows) else None

    def _refresh(self, select=None):
        select = select or self._selected()
        assign = self._assign()
        keys = ["*"]
        for k in [instance_key(pid, label) for pid, label in self.app.list_instances()] + list(assign):
            if k not in keys:
                keys.append(k)
        self.rows = keys
        self.inst.delete(0, "end")
        for k in keys:
            names = assign.get(k, [])
            self.inst.insert("end", f"{'(all instances)' if k == '*' else k}   ->   {', '.join(names) or 'none'}")
        if select in keys:
            self.inst.selection_set(keys.index(select))
        self.lib_rows = list(self.app.cfg.get("templates", {}))
        self.lib.delete(0, "end")
        for n in self.lib_rows:
            self.lib.insert("end", n)

    def _highlighted(self):
        return [self.lib_rows[i] for i in self.lib.curselection() if i < len(self.lib_rows)]

    def assign(self):
        key, names = self._selected(), self._highlighted()
        if key is None or not names:
            messagebox.showinfo("Detector", "Select an instance on the left and highlight snapshots on the right.", parent=self)
            return
        current = self._assign().setdefault(key, [])
        current.extend(n for n in names if n not in current)
        self.app.save()
        self._refresh(select=key)

    def unassign(self):
        key, names = self._selected(), self._highlighted()
        if key is None or not names:
            return
        left = [n for n in self._assign().get(key, []) if n not in names]
        if left:
            self._assign()[key] = left
        else:
            self._assign().pop(key, None)
        self.app.save()
        self._refresh(select=key)


class VisionTab(ttk.Frame):
    def __init__(self, parent, app, data_dir):
        super().__init__(parent)
        self.app = app
        self.tdir = os.path.join(data_dir, "templates")
        os.makedirs(self.tdir, exist_ok=True)
        self.frame = None
        self.scale = 1.0
        self.sel = None
        self.rel_region = None
        self.photo = None
        self._prio_job = None
        self._ocr_released = False
        self.ocr = ocr_acquire()
        self.stop_evt = threading.Event()
        self.worker = None
        self.det_stop = threading.Event()
        self.det_thread = None
        self.dead = False

        if not DEPS_OK:
            ttk.Label(self, padding=16, justify="left", text=(
                "Missing packages: " + DEPS_ERR + "\n\nInstall them, then restart:\n"
                "    python -m pip install opencv-python numpy pillow rapidocr-onnxruntime")).pack(anchor="w")
            return
        self._build()
        self._refresh_instances()
        self._refresh_templates()
        self._sync_mode()
        self._prio_tick()
        self.hk = HotkeyListener(lambda hid: self.after(0, lambda: self._hotkey_action(hid)), self.log)
        self.hk.start(self._hotkey_specs())

    # ---- layout
    def _build(self):
        saved = self.app.cfg.get("vision_settings", {})

        def var(key, default, choices=None, kind=tk.StringVar):
            value = saved.get(key, default)
            if choices is not None and value not in choices:
                value = default
            v = kind(value=value)
            self._kept[key] = v
            return v

        self._kept, self._save_job = {}, None
        self.cap_var = var("cap", next(iter(CAP_MODES)), CAP_MODES)
        self.mode_var = var("mode", "Image snapshot", MODES)
        self.tmpl_var, self.text_var = var("template", ""), var("text", "")
        self.shape_var = var("shape", False, kind=tk.BooleanVar)
        self.thr_var, self.int_var, self.cd_var = var("thr", "0.85"), var("interval", "1.0"), var("cooldown", "3")
        self.click_var = var("click", next(iter(CLICK_MODES)), CLICK_MODES)
        self.scope_var = var("scope", "Selected instance", SCOPES)
        self.bg_var = var("bg_input", next(iter(BG_INPUTS)), BG_INPUTS)
        self.setup_var, self.act_var = var("setup_keys", "Backslash"), var("act_keys", "Enter")
        self.det_by = var("det_by", "text", ("text", "image"))
        self.kw_var = var("keywords", KEYWORD_PRESETS["Any disconnect (default)"])
        self.det_int_var = var("det_every", "15")
        if saved.get("region"):
            self.rel_region = tuple(saved["region"])

        side, main = ui.page(self)

        box = ui.card(main, "Watch for disconnects", "Press Start and leave it running. It checks every open game.")
        ui.toolbar(box, ("Start watching", self.start_watch, True), ("Stop", self.stop_watch),
                   ("Test now", self.test_detector))

        act = ui.card(main, "Activity")
        self.log_box = tk.Text(act, height=7, state="disabled", wrap="word", relief="flat", bg=ui.BG)
        self.log_box.pack(fill="x", pady=(6, 0))

        self._build_priority(main)

        work = ui.collapsible(main, "Picture tools: capture a game, save pictures, find and click")
        top = ttk.Frame(work)
        top.pack(fill="x", pady=2)
        self.inst_var = tk.StringVar()
        self.inst_box = ttk.Combobox(top, textvariable=self.inst_var, width=28, state="readonly",
                                     postcommand=self._refresh_instances)
        self.inst_box.pack(side="left")
        ttk.Button(top, text="Capture now", style="Accent.TButton", command=self.capture_now).pack(side="left", padx=4)
        ttk.Button(top, text="Use a sample picture...", command=self.choose_sample).pack(side="left")
        ttk.Label(work, style="Muted.TLabel", text="Capture, drag a box on the picture, then choose what to do with it."
                  ).pack(anchor="w")
        self.size_text = tk.StringVar()
        ttk.Label(work, textvariable=self.size_text).pack(anchor="w")
        self.canvas = tk.Canvas(work, width=VIEW_W, height=VIEW_H, bg="#202020", highlightthickness=0)
        self.canvas.pack(pady=4)
        self.canvas.bind("<ButtonPress-1>", self._sel_start)
        self.canvas.bind("<B1-Motion>", self._sel_drag)
        self.canvas.bind("<ButtonRelease-1>", self._sel_end)
        for specs in ([("Save box as picture", self.save_snapshot), ("Read words in box only", self.set_region),
                       ("Box = Discord alert area", self.set_event_area)],
                      [("Read text", self.read_text), ("Test find", self.test_find), ("Click once", self.click_once)],
                      [("Start auto-click", self.start_auto), ("Stop auto-click", self.stop_auto)]):
            row = ttk.Frame(work)
            row.pack(fill="x", pady=2)
            for i, (text, cmd) in enumerate(specs):
                row.columnconfigure(i, weight=1, uniform="a")
                ttk.Button(row, text=text, command=cmd).grid(row=0, column=i, sticky="ew", padx=1)

        box = side.section("How to spot a disconnect")
        side.radio(box, "Read the words on screen", self.det_by, "text")
        side.radio(box, "Match a saved picture", self.det_by, "image")
        ui.quick_setup(side, box, self.app, "disconnect_words", KEYWORD_PRESETS, self.kw_var.set,
                       self.kw_var.get)
        side.wide_entry(box, "Words to look for", self.kw_var)
        side.button(box, "Assign...", self.assign_detector_snapshots)
        side.entry(box, "Check every (seconds)", self.det_int_var, 6)

        box = side.section("Find and click tool", opened=False)
        side.radio(box, "Find a picture", self.mode_var, "Image snapshot", command=self._sync_mode)
        self.tmpl_box = side.combo(box, "", self.tmpl_var, [])
        self.del_btn = side.button(box, "Delete picture", self.delete_snapshot)
        self.shape_chk = side.check(box, "Shape only (ignore background)", self.shape_var)
        side.radio(box, "Find text", self.mode_var, "Text (OCR)", command=self._sync_mode)
        self.text_entry = ttk.Entry(box, textvariable=self.text_var)
        self.text_entry.pack(fill="x", pady=2)
        ui.quick_setup(side, box, self.app, "find", FIND_PRESETS,
                       lambda v: [x.set(y) for x, y in zip((self.thr_var, self.int_var, self.cd_var), v)],
                       lambda: (self.thr_var.get(), self.int_var.get(), self.cd_var.get()))
        side.entry(box, "Match at least", self.thr_var, 6)
        side.entry(box, "Check every (s)", self.int_var, 6)
        side.entry(box, "Cooldown (s)", self.cd_var, 6)
        side.combo(box, "Click method", self.click_var, CLICK_MODES)
        side.label(box, "If one method does nothing, try the next. Pause/Break aborts method 3.", muted=True)
        side.combo(box, "Run on", self.scope_var, SCOPES)
        side.combo(box, "Method 1 sends", self.bg_var, BG_INPUTS)
        side.wide_entry(box, "Setup keys (once per match)", self.setup_var)
        side.wide_entry(box, "Keys (every click)", self.act_var)
        side.button(box, "Test keys on instance", self.test_keys)

        box = side.section("More", opened=False)
        side.combo(box, "Capture mode", self.cap_var, CAP_MODES)
        self.region_lbl = side.label(box, "OCR: region set (applies to every instance)" if self.rel_region
                                     else "OCR: whole window", muted=True)
        side.button(box, "Clear OCR region", self.clear_region)
        keys = self.app.cfg.get("hotkeys", {})                # changed on the Hotkeys page
        self.hk_auto = tk.StringVar(value=keys.get("auto", "F6"))
        self.hk_watch = tk.StringVar(value=keys.get("watch", "F7"))

        for v in self._kept.values():
            v.trace_add("write", self._keep_later)

    # ---- click priority (which game goes first, and how each one is clicked)
    DEFAULT_METHOD = "Same as sidebar"

    def _build_priority(self, main):
        data = self.app.cfg.get("click_priority", {})
        # plain data, replaced (never edited in place) so the click thread can read it safely
        self.prio = {"order": list(data.get("order", [])),
                     "method": {k: v for k, v in data.get("method", {}).items() if v in CLICK_MODES.values()}}
        box = ui.collapsible(main, "Click priority: which game goes first")
        ttk.Label(box, style="Muted.TLabel", wraplength=ui.px(self, 520), justify="left", text=(
            "Used by auto-click when 'Run on' is All instances: games are handled from the top down. "
            "Each game can also have its own click method.")).pack(anchor="w")
        cols = [("prio", "Order", 50), ("inst", "Game", 140), ("run", "Running", 70), ("how", "Click method", 260)]
        self.prio_tree = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings", height=5,
                                      selectmode="browse")
        for cid, text, w in cols:
            self.prio_tree.heading(cid, text=text)
            self.prio_tree.column(cid, width=ui.px(self, w), anchor="w")
        self.prio_tree.pack(fill="x", pady=4)
        self.prio_tree.bind("<<TreeviewSelect>>", self._prio_selected)
        ui.toolbar(box, ("Move up", lambda: self._prio_move(-1)), ("Move down", lambda: self._prio_move(1)))
        row = ttk.Frame(box)
        row.pack(fill="x", pady=2)
        ttk.Label(row, text="Method for the selected game:").pack(side="left")
        self.prio_method_var = tk.StringVar(value=self.DEFAULT_METHOD)
        combo = ttk.Combobox(row, textvariable=self.prio_method_var, state="readonly", width=42,
                             values=[self.DEFAULT_METHOD] + list(CLICK_MODES))
        combo.pack(side="left", padx=6)
        combo.bind("<<ComboboxSelected>>", self._prio_set_method)

    def _running_keys(self):
        return [instance_key(pid, label) for pid, label in self.app.list_instances()]

    def _prio_refresh(self):
        running = self._running_keys()
        order = priority_order(self.prio["order"], running)
        if order != self.prio["order"]:
            self.prio = dict(self.prio, order=order)
            self._prio_save()
        keep = self._prio_key()
        self._prio_rows = order
        self.prio_tree.delete(*self.prio_tree.get_children())
        names = {v: k for k, v in CLICK_MODES.items()}
        for i, key in enumerate(order):
            self.prio_tree.insert("", "end", iid=str(i), values=(
                i + 1, key, "yes" if key in running else "no",
                names.get(self.prio["method"].get(key), self.DEFAULT_METHOD)))
        if keep in order:
            self.prio_tree.selection_set(str(order.index(keep)))

    def _prio_tick(self):
        if self.dead:
            return
        try:
            self._prio_refresh()
            self._prio_job = self.after(5000, self._prio_tick)
        except tk.TclError:
            pass

    def _prio_key(self):
        sel = self.prio_tree.selection()
        rows = getattr(self, "_prio_rows", [])
        return rows[int(sel[0])] if sel and int(sel[0]) < len(rows) else None

    def _prio_selected(self, _event=None):
        key = self._prio_key()
        if key is not None:
            names = {v: k for k, v in CLICK_MODES.items()}
            self.prio_method_var.set(names.get(self.prio["method"].get(key), self.DEFAULT_METHOD))

    def _prio_save(self):
        self.app.cfg["click_priority"] = {"order": list(self.prio["order"]), "method": dict(self.prio["method"])}
        self.app.save()

    def _prio_move(self, delta):
        key = self._prio_key()
        if key is None:
            messagebox.showinfo("Click priority", "Select a game in the priority list first.")
            return
        order = list(self.prio["order"])
        i, j = order.index(key), order.index(key) + delta
        if 0 <= j < len(order):
            order[i], order[j] = order[j], order[i]
            self.prio = dict(self.prio, order=order)
            self._prio_save()
            self._prio_refresh()
            self.prio_tree.selection_set(str(j))

    def _prio_set_method(self, _event=None):
        key = self._prio_key()
        if key is None:
            messagebox.showinfo("Click priority", "Select a game in the priority list first.")
            return
        method = dict(self.prio["method"])
        mode = CLICK_MODES.get(self.prio_method_var.get())
        if mode:
            method[key] = mode
        else:
            method.pop(key, None)
        self.prio = dict(self.prio, method=method)
        self._prio_save()
        self._prio_refresh()

    def _click_targets(self, st):
        """[(pid, click method)] for one pass of auto-click, highest priority first."""
        prio = self.prio
        games = [(pid, instance_key(pid, label)) for pid, label in self.app.list_instances()]
        if st["scope"] == "all":
            order = priority_order(prio["order"], [k for _, k in games])
            games.sort(key=lambda g: order.index(g[1]))
        else:
            games = [(st["pid"], dict(games).get(st["pid"]))]
        return [(pid, prio["method"].get(key, st["click"])) for pid, key in games]

    def choose_sample(self):
        ui.gallery_popup(self, "Sample pictures", samples.gallery_items("disconnect", "item"), "Add this picture",
                         self.use_sample, "These are drawings, not screenshots of your game. If one doesn't match, "
                                          "capture your own.")

    def _keep_later(self, *_):
        if self.dead:
            return
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(800, self._keep)

    def _keep(self):
        """Remember the sidebar settings for next time."""
        data = {k: v.get() for k, v in self._kept.items()}
        data["region"] = list(self.rel_region) if self.rel_region else None
        self.app.cfg["vision_settings"] = data
        self.app.save()

    def use_sample(self, sample_id):
        name = "sample_" + sample_id
        templates = self.app.cfg.setdefault("templates", {})
        if name not in templates:
            samples.save(sample_id, os.path.join(self.tdir, name + ".png"))
            templates[name] = {"file": name + ".png", "ref_w": samples.NOMINAL_W, "ref_h": samples.NOMINAL_H}
            self.app.save()
        self._refresh_templates()
        self._pick_snapshot(name)
        self.log(f"Added '{name}'. Use 'Test find' on it, or 'Assign...' to use it for the disconnect watch.")

    def _pick_snapshot(self, name):
        self.tmpl_var.set(name)
        self.mode_var.set("Image snapshot")
        self._sync_mode()

    # ---- helpers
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

    def _sync_mode(self):
        img = self.mode_var.get() == "Image snapshot"
        self.tmpl_box.config(state="readonly" if img else "disabled")
        self.del_btn.config(state="normal" if img else "disabled")
        self.shape_chk.config(state="normal" if img else "disabled")
        self.text_entry.config(state="disabled" if img else "normal")

    def _refresh_instances(self):
        items = []
        for pid, label in self.app.list_instances():
            desc = self.app.describe(instance_key(pid, label))
            items.append(f"{pid} - {label}" + (f" ({desc})" if desc else ""))
        self.inst_box["values"] = items
        if self.inst_var.get() not in items:
            self.inst_var.set(items[0] if items else "")

    def _refresh_templates(self):
        names = sorted(self.app.cfg.get("templates", {}))
        self.tmpl_box["values"] = names
        if self.tmpl_var.get() not in names:
            self.tmpl_var.set(names[0] if names else "")

    def _num(self, var, default):
        try:
            return float(var.get())
        except ValueError:
            return default

    def _settings(self):
        sel = self.inst_var.get()
        return {
            "pid": int(sel.split(" ")[0]) if sel[:1].isdigit() else None,
            "cap": CAP_MODES[self.cap_var.get()], "click": CLICK_MODES[self.click_var.get()],
            "mode": MODES[self.mode_var.get()], "scope": SCOPES[self.scope_var.get()],
            "template": self.tmpl_var.get(), "text": self.text_var.get().strip(),
            "bg_input": BG_INPUTS[self.bg_var.get()], "setup_keys": self._keys(self.setup_var),
            "act_keys": self._keys(self.act_var), "shape": self.shape_var.get(), "thr": self._num(self.thr_var, 0.85), "interval": max(0.2, self._num(self.int_var, 1.0)),
            "cooldown": max(0.0, self._num(self.cd_var, 3.0)), "region": self.rel_region,
        }

    def _keys(self, var):
        seq = parse_key_sequence(var.get())
        if seq is None:
            self.log(f"Unknown key in '{var.get()}' - use names like Backslash, Enter, Right, W, or vk:222.")
            return []
        return seq

    def _load_template(self, name):
        meta = self.app.cfg.get("templates", {}).get(name)
        if not meta:
            raise RuntimeError("Pick or create a snapshot first.")
        path = os.path.join(self.tdir, meta["file"])
        img = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise RuntimeError(f"Couldn't read snapshot file {meta['file']}.")
        return img, meta.get("ref_w", 0)

    def _crop_region(self, frame, region):
        if not region:
            return frame, 0, 0
        fh, fw = frame.shape[:2]
        x0, y0, x1, y1 = int(region[0] * fw), int(region[1] * fh), int(region[2] * fw), int(region[3] * fh)
        crop = frame[y0:y1, x0:x1]
        return (crop, x0, y0) if crop.size else (frame, 0, 0)

    def _scan(self, hwnd, st):
        """-> (frame, (x, y) or None, note)"""
        frame = capture(hwnd, st["cap"])
        if is_blank(frame):
            raise CaptureError("Captured picture is black. Try the 'Screen' capture mode, "
                               "and make sure the window isn't minimized.")
        if st["mode"] == "image":
            tmpl, ref_w = self._load_template(st["template"])
            r = find_template(frame, tmpl, ref_w, st["shape"])
            if r is None:
                return frame, None, "snapshot doesn't fit in this window"
            x, y, score = r
            return frame, ((x, y) if score >= st["thr"] else None), f"match {score:.2f}"
        if not st["text"]:
            raise RuntimeError("Type the text to look for.")
        crop, ox, oy = self._crop_region(frame, st["region"])
        hit = find_text(self.ocr.read(crop), st["text"])
        return frame, ((hit[0] + ox, hit[1] + oy) if hit else None), f"text '{st['text']}'"

    # ---- preview + selection
    def _show_frame(self, frame, hit=None):
        self.frame = frame
        fh, fw = frame.shape[:2]
        self.size_text.set(f"Picture size: {fw}x{fh}")
        self.scale = min(VIEW_W / fw, VIEW_H / fh)
        dw, dh = max(1, int(fw * self.scale)), max(1, int(fh * self.scale))
        self.photo = ImageTk.PhotoImage(Image.fromarray(frame[:, :, ::-1]).resize((dw, dh)))
        self.canvas.config(width=dw, height=dh)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        self.sel = None
        ev_area = (self.app.cfg.get("event_area") or {}).get("region")
        if ev_area:                                          # where the event detector reads, for reference
            self.canvas.create_rectangle(ev_area[0] * dw, ev_area[1] * dh, ev_area[2] * dw, ev_area[3] * dh,
                                         outline="#00e5ff", width=2, dash=(5, 3))
            self.canvas.create_text(ev_area[0] * dw + 4, ev_area[1] * dh + 2, anchor="nw", text="event area",
                                    fill="#00e5ff")
        if hit:
            cx, cy = hit[0] * self.scale, hit[1] * self.scale
            self.canvas.create_oval(cx - 12, cy - 12, cx + 12, cy + 12, outline="red", width=3)

    def _sel_start(self, e):
        if self.frame is not None:
            self._p0 = (e.x, e.y)
            self.canvas.delete("sel")

    def _sel_drag(self, e):
        if self.frame is not None:
            self.canvas.delete("sel")
            self.canvas.create_rectangle(*self._p0, e.x, e.y, outline="#00ff66", width=2, tags="sel")

    def _sel_end(self, e):
        if self.frame is None:
            return
        fh, fw = self.frame.shape[:2]
        x0, x1 = sorted((self._p0[0], e.x))
        y0, y1 = sorted((self._p0[1], e.y))
        box = [int(x0 / self.scale), int(y0 / self.scale), int(x1 / self.scale), int(y1 / self.scale)]
        box = [max(0, box[0]), max(0, box[1]), min(fw, box[2]), min(fh, box[3])]
        self.sel = tuple(box) if box[2] - box[0] >= 4 and box[3] - box[1] >= 4 else None

    # ---- buttons
    def capture_now(self):
        st = self._settings()
        if st["pid"] is None:
            messagebox.showinfo("Capture", "Open a Roblox instance first, then pick it in the list.")
            return
        try:
            hwnd = find_hwnd(st["pid"])
            if not hwnd:
                raise CaptureError("Couldn't find that instance's window.")
            frame = capture(hwnd, st["cap"])
            self._show_frame(frame)
            self.log(f"Snapped at {frame.shape[1]}x{frame.shape[0]}.")
            if is_blank(frame):
                self.log("Picture is black - try the 'Screen' capture mode.")
        except Exception as e:
            messagebox.showerror("Capture", str(e))

    def save_snapshot(self):
        if self.frame is None or not self.sel:
            messagebox.showinfo("Snapshot", "Capture the window, then drag a box around the item.")
            return
        name = simpledialog.askstring("Snapshot name", "Name for this snapshot:", parent=self)
        name = re.sub(r"[^A-Za-z0-9_-]", "_", name or "").strip("_")[:40]
        if not name:
            return
        x0, y0, x1, y1 = self.sel
        ok, buf = cv2.imencode(".png", self.frame[y0:y1, x0:x1])
        fname = f"{name}.png"
        buf.tofile(os.path.join(self.tdir, fname))
        self.app.cfg.setdefault("templates", {})[name] = {"file": fname, "ref_w": self.frame.shape[1],
                                                          "ref_h": self.frame.shape[0]}
        self.app.save()
        self._refresh_templates()
        self.tmpl_var.set(name)
        self.log(f"Saved snapshot '{name}' (snapped at {self.frame.shape[1]}x{self.frame.shape[0]}).")

    def delete_snapshot(self):
        name = self.tmpl_var.get()
        meta = self.app.cfg.get("templates", {}).pop(name, None)
        if meta:
            try:
                os.remove(os.path.join(self.tdir, meta["file"]))
            except OSError:
                pass
            assign = self.app.cfg.get("detector_assign", {})
            for k in list(assign):
                assign[k] = [n for n in assign[k] if n != name]
                if not assign[k]:
                    del assign[k]
            self.app.save()
            self._refresh_templates()

    def set_region(self):
        if self.frame is None or not self.sel:
            messagebox.showinfo("OCR region", "Capture the window, then drag a box over the area to read.")
            return
        fh, fw = self.frame.shape[:2]
        x0, y0, x1, y1 = self.sel
        self.rel_region = (x0 / fw, y0 / fh, x1 / fw, y1 / fh)   # stored relative, so it fits every instance
        self.region_lbl.config(text="OCR: region set (applies to every instance)")
        self._keep()

    def set_event_area(self):
        """The event detector reads the box dragged on this capture (saved as proportions of the window)."""
        if self.frame is None or not self.sel:
            messagebox.showinfo("Event detector area", "Capture the window, then drag a box over the area the "
                                "event detector should read.")
            return
        fh, fw = self.frame.shape[:2]
        x0, y0, x1, y1 = self.sel
        pid = self._settings()["pid"]
        key = instance_key(pid, dict(self.app.list_instances()).get(pid)) if pid is not None else None
        self.app.set_event_area((x0 / fw, y0 / fh, x1 / fw, y1 / fh), key)
        self.log("Event detector area set from this capture.")
        if self.frame is not None:
            self._show_frame(self.frame)

    def clear_region(self):
        self.rel_region = None
        self.region_lbl.config(text="OCR: whole window")
        self._keep()

    def _in_thread(self, fn):
        threading.Thread(target=fn, daemon=True).start()

    def read_text(self):
        st = self._settings()
        if st["pid"] is None:
            return

        def work():
            try:
                hwnd = find_hwnd(st["pid"])
                frame = capture(hwnd, st["cap"])
                crop, _, _ = self._crop_region(frame, st["region"])
                lines = self.ocr.read(crop)
                self.log("OCR read: " + (" | ".join(t for t, _, _ in lines[:25]) or "(nothing found)"))
            except Exception as e:
                self.log(f"OCR error: {e}")
        self._in_thread(work)

    def test_find(self):
        st = self._settings()
        if st["pid"] is None:
            return

        def work():
            try:
                hwnd = find_hwnd(st["pid"])
                frame, hit, note = self._scan(hwnd, st)
                self.after(0, lambda: self._show_frame(frame, hit))
                self.log(f"Test: {'FOUND at ' + str(hit) if hit else 'not found'} ({note})")
            except Exception as e:
                self.log(f"Test failed: {e}")
        self._in_thread(work)

    def click_once(self):
        self._start(self._settings(), once=True)

    def start_auto(self):
        self._start(self._settings(), once=False)

    def stop_auto(self):
        self.stop_evt.set()

    def _start(self, st, once):
        if st["scope"] == "one" and st["pid"] is None:
            messagebox.showinfo("Auto-click", "Pick an instance first.")
            return
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Auto-click", "Already running - press Stop first.")
            return
        self.stop_evt.clear()
        self.worker = threading.Thread(target=self._loop, args=(st, once), daemon=True)
        self.worker.start()
        if not once:
            self.log("Auto-click started.")

    def _background_action(self, hwnd, hit, st, pid, armed):
        """Method 1: nothing is focused and your cursor never moves."""
        sent = []
        if st["bg_input"] in ("keys", "both"):
            if st["setup_keys"] and not armed.get(pid):
                press_keys_background(hwnd, st["setup_keys"])
                armed[pid] = True
                sent.append("setup keys")
            press_keys_background(hwnd, st["act_keys"])
            sent.append("keys")
        if st["bg_input"] in ("mouse", "both"):
            click_background(hwnd, hit[0], hit[1])
            sent.append(f"mouse at {hit[0]},{hit[1]}")
        return "sent " + " + ".join(sent)

    def test_keys(self):
        """Send the setup + click keys to the selected instance right now, to see if Roblox accepts them."""
        st = self._settings()
        if st["pid"] is None:
            messagebox.showinfo("Test keys", "Pick an instance first.")
            return

        def work():
            try:
                hwnd = find_hwnd(st["pid"])
                if not hwnd:
                    raise CaptureError("Couldn't find that instance's window.")
                if st["setup_keys"]:
                    press_keys_background(hwnd, st["setup_keys"])
                press_keys_background(hwnd, st["act_keys"])
                self.log("Test keys sent - look at that instance to see if the selection box appeared / the button fired.")
            except Exception as e:
                self.log(f"Test keys failed: {e}")
        self._in_thread(work)

    def _focus_click_fresh(self, hwnd, st):
        """Mode 2: focus, look again (the item may have moved), click where it is now, restore."""
        state = focus_begin(hwnd)
        try:
            _frame, fresh, _note = self._scan(hwnd, st)
            if not fresh:
                return "match gone before the click"
            if click_in_focus(hwnd, fresh[0], fresh[1]):
                return f"clicked at {fresh[0]},{fresh[1]}"
            return "cursor wouldn't move to the target - no click sent"
        finally:
            focus_end(state, hwnd)

    def _hold_until_gone(self, hwnd, hit, st):
        """Focus the instance once, click the match every 0.3 s until it disappears, then restore
        your window and cursor. Gives up after HOLD_LIMIT seconds; Pause/Break aborts at once."""
        state = focus_begin(hwnd)
        clicks, fails, started = 0, 0, time.time()
        try:
            _frame, hit, _note = self._scan(hwnd, st)     # position may have moved while focusing
            if not hit:
                return clicks, "match gone before the first click"
            while hit:
                if abort_pressed():
                    self.stop_evt.set()
                    return clicks, "aborted with Pause/Break (auto-click stopped)"
                if self.stop_evt.is_set():
                    return clicks, "stopped"
                if time.time() - started > HOLD_LIMIT:
                    return clicks, f"match still there after {HOLD_LIMIT:.0f}s - gave up"
                if click_in_focus(hwnd, hit[0], hit[1]):
                    clicks += 1
                    fails = 0
                else:
                    fails += 1
                    if fails >= 3:
                        return clicks, "cursor wouldn't move to the target - gave up"
                time.sleep(HOLD_CLICK_EVERY)
                _frame, hit, _note = self._scan(hwnd, st)
            return clicks, "match gone"
        finally:
            focus_end(state, hwnd)

    def _engage(self, pid, hwnd, hit, note, st, click, armed, once):
        """Deal with one game's match while owning the mouse and focus (priority 1), so no other feature can
        jump to a different game before the match is gone. Lets go after HOLD_LIMIT so nothing is stuck forever."""
        if not COORD.acquire(1, self.stop_evt):
            return
        try:
            started = time.time()
            while True:
                if click == "hold":
                    clicks, status = self._hold_until_gone(hwnd, hit, st)
                    self.log(f"[{pid}] hold: {clicks} clicks, {status}")
                elif click == "foreground":
                    self.log(f"[{pid}] {self._focus_click_fresh(hwnd, st)} ({note})")
                else:
                    self.log(f"[{pid}] {self._background_action(hwnd, hit, st, pid, armed)} ({note})")
                if once or self.stop_evt.wait(CLAIM_SETTLE):
                    return
                _frame, hit, note = self._scan(hwnd, st)
                if hit:                                  # still there: sit out the cooldown without letting go
                    rest = max(0.0, st["cooldown"] - CLAIM_SETTLE)
                    if time.time() - started + rest >= HOLD_LIMIT:
                        self.log(f"[{pid}] match still there - letting the other features run for now")
                        return
                    if self.stop_evt.wait(rest):
                        return
                    _frame, hit, note = self._scan(hwnd, st)
                if not hit:
                    armed.pop(pid, None)
                    return
                if abort_pressed():
                    self.stop_evt.set()
                    return
        finally:
            COORD.release()

    def _loop(self, st, once):
        last_click, last_err, armed = {}, {}, {}
        while not self.stop_evt.is_set():
            for pid, click in self._click_targets(st):
                if self.stop_evt.is_set():
                    break
                try:
                    hwnd = find_hwnd(pid)
                    if not hwnd:
                        raise CaptureError("window not found")
                    _frame, hit, note = self._scan(hwnd, st)
                    last_err.pop(pid, None)
                    if not hit:
                        armed.pop(pid, None)     # match gone: setup keys run again next time
                    ready = once or time.time() - last_click.get(pid, 0) >= st["cooldown"]
                    if hit and ready:
                        self._engage(pid, hwnd, hit, note, st, click, armed, once)
                        last_click[pid] = time.time()
                    elif once:
                        self.log(f"[{pid}] not found ({note})")
                except Exception as e:
                    if last_err.get(pid) != str(e):
                        last_err[pid] = str(e)
                        self.log(f"[{pid}] {e}")
            if once:
                return
            self.stop_evt.wait(st["interval"])
        self.log("Auto-click stopped.")

    # ---- disconnect detector
    def _hotkey_specs(self):
        specs = {}
        for hid, var in ((1, self.hk_auto), (2, self.hk_watch)):
            text = var.get().strip()
            if not text:
                continue
            parsed = parse_hotkey(text)
            if parsed is None:
                self.log(f"Hotkey '{text}' isn't supported.")
                continue
            specs[hid] = (parsed[0], parsed[1], text)
        return specs

    def _hotkey_action(self, hid):
        self.bell()
        if hid == 1:
            if self.worker and self.worker.is_alive():
                self.stop_evt.set()
                self.log("Auto-click OFF (hotkey)")
            else:
                self.log("Auto-click ON (hotkey)")
                self.start_auto()
        elif hid == 2:
            if self.det_thread and self.det_thread.is_alive():
                self.stop_watch()
            else:
                self.start_watch()

    def assign_detector_snapshots(self):
        if not self.app.cfg.get("templates"):
            messagebox.showinfo("Detector", "Save a snapshot of the disconnect screen first: capture an instance that "
                                "shows it, drag a box over the message and press 'Save selection as snapshot'.")
            return
        DetectorAssigner(self, self.app)

    def _detector_snapshots(self):
        """Assignments + the pictures they need, or None (after telling the user) if image mode can't run."""
        assign = {k: list(v) for k, v in self.app.cfg.get("detector_assign", {}).items() if v}
        names = sorted({n for v in assign.values() for n in v})
        if not names:
            messagebox.showinfo("Detector", "Assign at least one snapshot first - press 'Assign...' next to "
                                "'Image snapshots'.")
            return None
        tmpls = {}
        for n in names:
            try:
                tmpls[n] = self._load_template(n)
            except Exception as e:
                self.log(f"snapshot '{n}': {e}")
        return {"assign": assign, "tmpls": tmpls} if tmpls else None

    def test_detector(self):
        """Score every assigned snapshot on every running instance - shows right away whether image detection works."""
        snaps = self._detector_snapshots()
        if snaps is None:
            return
        thr, shape, cap = self._num(self.thr_var, 0.85), self.shape_var.get(), CAP_MODES[self.cap_var.get()]

        def work():
            labels = dict(self.app.list_instances())
            if not labels:
                self.log("No Roblox instances are running.")
            for pid, label in labels.items():
                try:
                    names = [n for n in detector_names(snaps["assign"], instance_key(pid, label)) if n in snaps["tmpls"]]
                    if not names:
                        self.log(f"[{pid}] {label}: no snapshot assigned")
                        continue
                    frame = capture(find_hwnd(pid), cap)
                    if is_blank(frame):
                        raise CaptureError("picture is black - try the 'Screen' capture mode")
                    for n in names:
                        r = find_template(frame, snaps["tmpls"][n][0], snaps["tmpls"][n][1], shape)
                        score = r[2] if r else 0.0
                        self.log(f"[{pid}] {label}: '{n}' score {score:.2f} (needs {thr:.2f}) - "
                                 + ("DISCONNECT SCREEN SEEN" if score >= thr else "not seen"))
                except Exception as e:
                    self.log(f"[{pid}] {label}: {e}")
        self._in_thread(work)

    def start_watch(self):
        if self.det_thread and self.det_thread.is_alive():
            self.log("Detector is already watching.")
            return
        keywords = [k.strip().lower() for k in self.kw_var.get().split(",") if k.strip()]
        tmpl = None
        if self.det_by.get() == "image":
            tmpl = self._detector_snapshots()
            if tmpl is None:
                return
        elif not keywords:
            messagebox.showinfo("Detector", "Enter at least one keyword.")
            return
        interval = max(5.0, self._num(self.det_int_var, 15.0))
        cap = CAP_MODES[self.cap_var.get()]
        thr, shape = self._num(self.thr_var, 0.85), self.shape_var.get()
        self.det_stop.clear()
        self.det_thread = threading.Thread(target=self._detect_loop,
                                           args=(interval, keywords, cap, tmpl, thr, shape), daemon=True)
        self.det_thread.start()
        what = f"{len(tmpl['tmpls'])} snapshot(s)" if tmpl else "text: " + ", ".join(keywords)
        self.log(f"Detector watching every {interval:.0f}s for {what}")

    def stop_watch(self):
        self.det_stop.set()

    def _detect_loop(self, interval, keywords, cap, snaps, thr, shape):
        try:   # run below normal priority so the games always win
            kernel32.SetThreadPriority(kernel32.GetCurrentThread(), -1)
        except Exception:
            pass
        cache, flagged, last_err = {}, set(), {}
        while not self.det_stop.is_set():
            labels = dict(self.app.list_instances())
            flagged &= set(labels)
            for pid in list(cache):
                if pid not in labels:
                    cache.pop(pid)
            for pid, label in labels.items():
                if self.det_stop.is_set():
                    break
                try:
                    frame = capture(find_hwnd(pid), cap)
                    if is_blank(frame):
                        raise CaptureError("picture is black - try the 'Screen' capture mode and keep the window open")
                    if snaps is not None:                     # image snapshot mode (cheap, no OCR)
                        names = [n for n in detector_names(snaps["assign"], instance_key(pid, label))
                                 if n in snaps["tmpls"]]
                        if not names:
                            raise RuntimeError("no snapshot is assigned to this instance (press 'Assign...')")
                        gone = False
                        for n in names:
                            r = find_template(frame, snaps["tmpls"][n][0], snaps["tmpls"][n][1], shape)
                            if r and r[2] >= thr:
                                gone = True
                                break
                    else:
                        small = cv2.resize(frame, (64, 36), interpolation=cv2.INTER_AREA).astype(np.int16)
                        prev = cache.get(pid)
                        if prev is not None and float(np.abs(small - prev[0]).mean()) < 1.0:
                            gone = prev[1]       # picture unchanged since the last read - skip the OCR
                        else:
                            crop, _, _ = self._crop_region(frame, (0.15, 0.15, 0.85, 0.85))
                            if crop.shape[1] > 960:
                                f = 960 / crop.shape[1]
                                crop = cv2.resize(crop, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
                            text = " ".join(t for t, _, _ in self.ocr.read(crop)).lower()
                            gone = any(k in text for k in keywords)
                            cache[pid] = (small, gone)
                    last_err.pop(pid, None)
                    if gone and pid not in flagged:
                        flagged.add(pid)
                        self.log(f"DISCONNECTED: [{pid}] {label}")
                        self.after(0, lambda p=pid, l=label: self.app.notify_disconnect(p, l))
                    elif not gone:
                        flagged.discard(pid)
                except Exception as e:
                    if last_err.get(pid) != str(e):
                        last_err[pid] = str(e)
                        self.log(f"[{pid}] detector: {e}")
            COORD.set_disconnected(flagged)          # priority 1: the clickers skip these instances
            self.det_stop.wait(interval)
        COORD.set_disconnected(set())
        self.log("Detector stopped.")

    def shutdown(self):
        """Called when the toggle is switched off: stop all work and release pictures + the OCR model."""
        if DEPS_OK and not self.dead:
            self._keep()
        self.dead = True
        if self._prio_job:
            try:
                self.after_cancel(self._prio_job)
            except tk.TclError:
                pass
        if getattr(self, "hk", None):
            self.hk.stop()
        self.stop_evt.set()
        self.det_stop.set()
        COORD.set_disconnected(set())
        if not self._ocr_released:
            self._ocr_released = True
            ocr_release()
        self.frame = None
        self.photo = None
        gc.collect()
