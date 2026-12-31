"""PC check: reads this computer's parts and estimates how many games it can run.

The numbers are rules of thumb, not a benchmark. When games are already running, their real CPU, RAM and GPU
use replaces the guesses.
"""
import ctypes
import ctypes.wintypes as wt
import os
import platform
import shutil
import tkinter as tk
from tkinter import ttk

import psutil

import ui

# (key, label, CPU cores each game costs with it on)
FUNCTIONS = [
    ("disconnect", "Disconnect alerts", 0.02),
    ("events_shot", "Discord alerts (screenshot records)", 0.02),
    ("events_text", "Discord alerts (text records)", 0.10),
    ("events_hover", "Discord alerts hover (brief focus)", 0.01),
    ("clicker", "Auto clicker", 0.02),
    ("keys", "Auto keys", 0.005),
    ("afk", "Anti-AFK", 0.0),
    ("macro", "Macros", 0.0),       # one game at a time: see the headroom below
]
GAME_CORES = 0.35       # one Roblox game at low graphics, 30 FPS
GAME_RAM_GB = 1.2
SYSTEM_RAM_GB = 4.5     # Windows plus this app
HOVER_SECONDS = 1.5
MACRO_RAM_GB = 0.8      # the game having its macro turn has its limits lifted and can grow
IDLE_KICK_S = 20 * 60
HDD_GAMES = 8           # past about this many, a hard drive makes loading and swapping painfully slow
LOW_SPACE_GB = 10
HDD, NVME, SSD = "hard drive (HDD)", "NVMe SSD", "SSD"


# ---------------------------------------------------------------- reading the PC
def _registry_value(key, name):
    import winreg
    try:
        return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def _as_bytes(value):
    if isinstance(value, int):
        return value
    return int.from_bytes(value, "little") if isinstance(value, bytes) else 0


def graphics_card():
    """(name, video memory in GB) of the card with the most memory, or (None, 0)."""
    best = (None, 0.0)
    try:
        import winreg
        root = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        for i in range(16):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{root}\\{i:04d}") as key:
                    name = _registry_value(key, "DriverDesc")
                    size = _registry_value(key, "HardwareInformation.qwMemorySize")
                    if size is None:
                        size = _registry_value(key, "HardwareInformation.MemorySize")
            except OSError:
                continue
            gb = _as_bytes(size) / 1024 ** 3
            if name and (best[0] is None or gb > best[1]):
                best = (name, gb)
    except ImportError:
        pass
    return best


def cpu_name():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            return str(_registry_value(key, "ProcessorNameString")).strip()
    except (ImportError, OSError):
        return platform.processor() or "Unknown processor"


def disk_kind(seek_penalty, bus_type):
    """What Windows says about a drive -> HDD, NVME, SSD or None (it didn't say)."""
    if seek_penalty:
        return HDD
    if bus_type == 17:
        return NVME
    return SSD if seek_penalty is False else None


def _ask_drive(drive):
    """(has seek penalty or None, bus type or None) for a drive such as 'C:'. Needs no admin rights."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    k32.CreateFileW.restype = wt.HANDLE
    k32.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                    ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wt.HANDLE]
    handle = k32.CreateFileW("\\\\.\\" + drive, 0, 3, None, 3, 0, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        return None, None

    def query(property_id, size):
        ask = (wt.DWORD * 3)(property_id, 0, 0)
        out, got = ctypes.create_string_buffer(size), wt.DWORD()
        ok = k32.DeviceIoControl(handle, 0x002D1400, ask, ctypes.sizeof(ask), out, size, ctypes.byref(got), None)
        return out.raw[:got.value] if ok else b""

    try:
        seek, device = query(7, 16), query(0, 1024)
    finally:
        k32.CloseHandle(handle)
    return (bool(seek[8]) if len(seek) > 8 else None,
            int.from_bytes(device[28:32], "little") if len(device) >= 32 else None)


def disk_info():
    """(kind or None, free GB or None, drive letter) of the drive Roblox is installed on."""
    folder = os.environ.get("LOCALAPPDATA") or "C:\\"
    drive = os.path.splitdrive(folder)[0] or "C:"
    try:
        kind = disk_kind(*_ask_drive(drive))
    except (OSError, AttributeError, TypeError, ValueError):
        kind = None
    try:
        free = shutil.disk_usage(drive + "\\").free / 1024 ** 3
    except OSError:
        free = None
    return kind, free, drive


def read_pc():
    threads = psutil.cpu_count() or 1
    gpu, vram = graphics_card()
    disk, free, drive = disk_info()
    return {"disk": disk, "disk_free": free, "drive": drive,
            "cpu": cpu_name(), "cores": psutil.cpu_count(logical=False) or max(1, threads // 2),
            "threads": threads, "ram": psutil.virtual_memory().total / 1024 ** 3, "gpu": gpu, "vram": vram}


# ---------------------------------------------------------------- the estimate
def measured_use(usage, cores):
    """usage: [(cpu % of the whole PC, RAM MB, GPU % or None)] of running games -> per-game averages, or None."""
    loaded = [u for u in usage if u[1] > 300]        # smaller ones are still starting
    if not loaded:
        return None
    gpu = [u[2] for u in loaded if u[2] is not None]
    return {"games": len(loaded),
            "cores": max(0.05, sum(u[0] for u in loaded) / len(loaded) / 100 * cores),
            "ram": sum(u[1] for u in loaded) / len(loaded) / 1024,
            "gpu": sum(gpu) / len(gpu) if gpu else 0.0}


def estimate(pc, on, fps=30, measured=None):
    """How many games each part allows. -> (total, part that runs out first, {part: games})"""
    extra = sum(cost for key, _label, cost in FUNCTIONS if key in on)
    base = measured["cores"] if measured else GAME_CORES * (0.6 + 0.4 * fps / 30)
    ram_each = measured["ram"] if measured else GAME_RAM_GB
    vram_each = 0.6                                  # at 800x600, low graphics
    integrated = pc["vram"] < 1.5
    if integrated:                                   # built-in graphics borrow normal RAM
        ram_each += 0.4
    fixed = SYSTEM_RAM_GB + (0.5 if on & {"disconnect", "events_text"} else 0)
    spare_cores = 0.0
    if "macro" in on:                                # room for one game running uncapped during its turn
        spare_cores, fixed = base, fixed + MACRO_RAM_GB
    limits = {"CPU": max(0.0, pc["cores"] * 0.8 - spare_cores) / (base + extra),
              "RAM": max(0.0, pc["ram"] - fixed) / ram_each}
    if not integrated:
        limits["Video memory"] = max(0.0, pc["vram"] - 1.5) / vram_each
    if measured and measured["gpu"] > 1:
        limits["Graphics speed"] = 90 / measured["gpu"]
    if pc.get("disk") == HDD:
        limits["Disk (HDD)"] = HDD_GAMES
    limits = {k: int(v) for k, v in limits.items()}
    part = min(limits, key=limits.get)
    return limits[part], part, limits


def recommend(pc, on, target=None, measured=None):
    """Settings for `target` games, or for as many as the estimate allows."""
    at30 = estimate(pc, on, 30, measured)[0]
    fps = 15 if target and target > at30 and "macro" not in on else 30    # low FPS makes replays less accurate
    total, part, limits = estimate(pc, on, fps, measured)
    games = max(1, target or total)
    ram = (pc["ram"] - SYSTEM_RAM_GB - 0.5 - (MACRO_RAM_GB if "macro" in on else 0)) * 1024 / games
    return {"total": total, "part": part, "limits": limits, "games": games, "fits": games <= total,
            "fps": fps, "quality": "1", "window": (800, 600),
            "cpu_cap": max(3, min(100, round(85 / games))),
            "ram_cap": int(min(3000, max(1000, ram)) // 100 * 100),
            "gpu_cap": max(5, min(100, round(90 / games))),
            "delay": 30 if pc.get("disk") == HDD else 8}


def seconds_text(seconds):
    seconds = round(seconds)
    return f"{seconds} seconds" if seconds < 120 else f"{round(seconds / 60)} minutes"


def macro_info(tab):
    """What the Macros page holds, for the report. None when there is no page or nothing recorded."""
    lengths = [m["length"] for m in tab.macros.values()] if tab else []
    if not lengths:
        return None
    st = tab._settings()
    return {"average": sum(lengths) / len(lengths), "longest": max(lengths), "gap": st["gap"],
            "round": st["round"], "finish": not st["interrupt"]}


def macro_lines(n, on, info):
    lines = ["  Macros take turns, one game at a time. Room is set aside for that game to run uncapped, and FPS "
             "stays at 30 so replays stay accurate"]
    if not info:
        return lines + ["  Record a macro, then check again to see how long one round takes"]
    one_round = n * (info["average"] + info["gap"] + 1) + info["round"]
    lines.append(f"  One macro round over {n} games takes about {seconds_text(one_round)} "
                 f"(your macros average {seconds_text(info['average'])})")
    if one_round >= IDLE_KICK_S:
        lines.append("  That is 20 minutes or more, so games can be kicked for idling between turns: use shorter "
                     "macros or fewer games")
    others = on & {"disconnect", "events_hover", "clicker", "keys", "afk"}
    if others and info["finish"]:
        lines.append(f"  Other features can wait up to {seconds_text(info['longest'])} while a macro finishes")
    elif others:
        lines.append("  Other features can pause a macro mid-run, so rounds take longer and replays may drift")
    return lines


def report(pc, on, rec, measured=None, macro=None):
    total = rec["total"]
    lines = [f"About {total} games (likely between {int(total * 0.75)} and {int(total * 1.25)}).",
             f"{rec['part']} runs out first.   "
             + "   ".join(f"{k}: {v}" for k, v in rec["limits"].items()), ""]
    if not rec["fits"]:
        lines += [f"{rec['games']} games is more than this PC is likely to manage.", ""]
    lines += [f"Settings for {rec['games']} games:",
              f"  Window size 800x600, graphics quality 1, FPS limit {rec['fps']}",
              f"  CPU cap {rec['cpu_cap']}% and RAM cap {rec['ram_cap']} MB per game (only if games slow "
              "each other down)",
              f"  Max GPU {rec['gpu_cap']}% per game (only if the graphics card is maxed out)"]
    n = rec["games"]
    lines.append(f"  Wait {rec['delay']} seconds between launches")
    if pc.get("disk") == HDD:
        lines.append("  Installing Roblox on an SSD would remove the disk limit and load games much faster")
    if "disconnect" in on:
        lines.append(f"  Disconnect alerts: check every {30 if n > 15 else 15} seconds")
    if on & {"events_shot", "events_text"}:
        lines.append(f"  Discord alerts: check every {max(5, n // (1 if 'events_text' in on else 2))} seconds, "
                     "with a small detection area")
    if "events_hover" in on:
        lines.append(f"  Hovering takes turns: one round is at least {round(n * HOVER_SECONDS)} seconds, so a "
                     "message shorter than that can be missed")
    if "keys" in on or "clicker" in on:
        lines.append("  Auto keys and the clicker take turns too, so long delays on many games will queue up")
    if "macro" in on:
        lines += macro_lines(n, on, macro)
    lines.append("")
    if pc.get("disk_free") is not None and pc["disk_free"] < LOW_SPACE_GB:
        lines.append(f"Only {pc['disk_free']:.0f} GB is free on drive {pc['drive']}. Windows needs spare space "
                     "when RAM fills up, so free some before running many games.")
    if pc["vram"] < 1.5:
        lines.append("No separate graphics card was found, so treat this estimate as optimistic.")
    lines.append(f"Based on the real use of your {measured['games']} running game(s)." if measured else
                 "Based on typical figures. Run this again with a few games open for a better number.")
    return "\n".join(lines)


# ---------------------------------------------------------------- the page
def build(app, page):
    """Fill the PC check page. Returns the panel (tests use it)."""
    return Panel(app, page)


class Panel:
    def __init__(self, app, page):
        self.app, self.rec, self.pc = app, None, None
        body = ttk.Frame(page)
        body.pack(fill="both", expand=True)
        side, main = ui.page(body)

        box = side.section("What will you use?")
        self.vars = {}
        ticked = {key for key, i in (("disconnect", 0), ("clicker", 1), ("keys", 2), ("events_shot", 3))
                  if i < len(app.features) and app.features[i].var.get()}
        if getattr(app, "macros", None) and app.macros.macros:
            ticked.add("macro")
        for key, label, _cost in FUNCTIONS:
            self.vars[key] = tk.BooleanVar(value=key in ticked)
            side.check(box, label, self.vars[key])
        self.target = tk.StringVar()
        side.entry(box, "Games wanted (optional)", self.target, 5)
        side.button(box, "Check my PC", self.run, accent=True)

        box = ui.card(main, "Your PC")
        self.pc_text = tk.StringVar(value="Press 'Check my PC'.")
        ttk.Label(box, textvariable=self.pc_text, justify="left").pack(anchor="w")
        box = ui.card(main, "Estimate", "A rough guide, not a guarantee.")
        self.result = tk.StringVar()
        ttk.Label(box, textvariable=self.result, justify="left", wraplength=ui.px(app, 560)).pack(anchor="w")
        ui.toolbar(box, ("Use these settings", self.use))
        self.note = tk.StringVar()
        ttk.Label(box, textvariable=self.note, style="Muted.TLabel", justify="left",
                  wraplength=ui.px(app, 560)).pack(anchor="w")

    def run(self):
        try:
            pc = self.pc = read_pc()
        except Exception as e:
            self.pc_text.set(f"Couldn't read this PC: {e}")
            return
        card = f"{pc['gpu']} ({pc['vram']:.0f} GB)" if pc["gpu"] else "not found"
        self.pc_text.set(f"Processor: {pc['cpu']} ({pc['cores']} cores, {pc['threads']} threads)\n"
                         f"RAM: {pc['ram']:.0f} GB\nGraphics: {card}\n"
                         f"Disk ({pc['drive']}): {pc['disk'] or 'type not reported'}"
                         + (f", {pc['disk_free']:.0f} GB free" if pc["disk_free"] is not None else ""))
        text = self.target.get().strip()
        target = int(text) if text.isdigit() and 0 < int(text) <= 500 else None
        on = {key for key, var in self.vars.items() if var.get()}
        # games you've capped would look cheaper than they are, so they aren't measured
        usage = [u for pid, u in self.app.usage.items()
                 if pid not in self.app.limits and pid not in self.app.gpu_caps]
        measured = measured_use(usage, pc["cores"])
        self.rec = recommend(pc, on, target, measured)
        self.result.set(report(pc, on, self.rec, measured, macro_info(getattr(self.app, "macros", None))))
        self.note.set("" if target or not text else "'Games wanted' wasn't a number from 1 to 500, so it was ignored.")

    def use(self):
        """Fill in the launch settings and limit boxes. Running games are not touched."""
        app, rec = self.app, self.rec
        if not rec:
            self.note.set("Press 'Check my PC' first.")
            return
        w, h = rec["window"]
        app.size_choice.set(f"{w}x{h}")
        app.stop_replacing("quality", "fps")       # otherwise a Preferences value would replace these
        app.q_var.set(rec["quality"])
        app.fps_var.set(str(rec["fps"]))
        app.delay_var.set(str(rec["delay"]))
        app.resize_w.set(str(w))
        app.resize_h.set(str(h))
        app.cpu_lim.set(str(rec["cpu_cap"]))
        app.ram_lim.set(str(rec["ram_cap"]))
        app.gpu_max.set(str(rec["gpu_cap"]))
        app._save_inputs()
        self.note.set("Filled in. Launch settings apply to games you launch from now on. CPU, RAM and GPU limits "
                      "stay off until you apply them on Open games. If your window size changed, capture your "
                      "saved pictures again.")
