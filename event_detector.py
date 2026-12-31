"""
Event detector for MultiRBX.

Reads text in a set area of your Roblox instances with OCR (same capture + OCR engine as the disconnect
detector; the area can be set on the disconnect detector's capture too). When the keywords of a record show up
it posts to a Discord webhook and pings the role(s) from that record. Optional BRIEF FOCUS: every N seconds the
chosen instances are focused for a moment and the cursor hovers over the read area, so it keeps loading in.
A record can match by KEYWORDS (OCR) or by a SCREENSHOT of the event: screenshots are compared in grayscale on a
shrunk copy with a match value you set, which is far lighter on the CPU than reading text.
Records look like:

    Event Name | custom column 1 | custom column 2 | ... | Role ID | Keyword

Role IDs can be typed in the record or named in role_id.txt (edited inside the app).
Needs the same packages as vision.py (opencv-python numpy pillow + an OCR engine) and requests.
"""
import json
import os
import difflib
import re
import threading
import time
import tkinter as tk
import uuid
import zipfile
from tkinter import filedialog, messagebox, simpledialog, ttk

import requests

import samples
import ui
import vision
from vision import (CAP_MODES, COORD, DEPS_ERR, DEPS_OK, HotkeyListener, abort_pressed, capture, click_in_focus,
                    client_size,
                    find_hwnd, focus_begin, focus_end, instance_key, is_blank, kernel32,
                    move_in_focus, ocr_acquire, ocr_release, parse_hotkey, template_scale)

if DEPS_OK:
    cv2, np = vision.cv2, vision.np

DEFAULT_SENDER = "MultiRBX Event Detector"
WEBHOOK_RE = re.compile(r"^https://(ptb\.|canary\.)?(discord|discordapp)\.com/api/(v\d+/)?webhooks/\d+/[A-Za-z0-9_\-]+/?(\?.*)?$")
ROLE_TEMPLATE = (
    "# role_id.txt - one role per line:   Name = role ID\n"
    "# Then type the Name (or the ID itself) in the Role ID column of a record.\n"
    "# In the Role ID column, u:123456789012345678 pings a user instead of a role.\n"
    "# Example:\n"
    "# Boss = 123456789012345678\n")


# ready-made records: id -> (event name, description, keywords, sample picture or None)
RECORDS = {
    "boss": ("Boss spawned", "Keywords: boss & spawned", "boss & spawned", None),
    "rare": ("Rare drop", "Keywords: legendary | mythic", "legendary | mythic", None),
    "restart": ("Server restart", "Keywords: restart | shutting down", "restart | shutting down", None),
    "boss_shot": ("Boss banner (picture)", "Matches a sample screenshot.", "", "boss"),
    "rare_shot": ("Rare drop line (picture)", "Matches a sample screenshot.", "", "rare"),
}
TIMING_PRESETS = {   # check every, counts again after
    "Normal (default)": ("10", "120"), "Rare events": ("10", "600"), "Frequent events": ("5", "60"),
    "Light on CPU": ("30", "300"),
}


# ---------------------------------------------------------------- pure helpers (unit-testable)
def norm(text):
    return re.sub(r"\s+", " ", text.lower()).strip()


def same_words(want, got):
    """Does the OCR of a matched spot say what the screenshot says? Letters and digits only, small slips allowed."""
    want, got = (re.sub(r"[\W_]+", "", str(x).lower()) for x in (want, got))
    if len(want) < 3 or not got:
        return False
    return want in got or difflib.SequenceMatcher(None, want, got, autojunk=False).ratio() >= 0.85


def keyword_groups(expr):
    """'boss & spawned | dragon' -> [['boss', 'spawned'], ['dragon']]
    | (or a comma) separates alternatives, & means all of these words must appear together."""
    groups = []
    for alt in re.split(r"[|,]", norm(expr or "")):
        terms = [t.strip() for t in alt.split("&") if t.strip()]
        if terms:
            groups.append(terms)
    return groups


def near_in(term, text):
    """Is term in text, allowing for OCR typos? Terms under 5 characters or holding digits must be exact
    (wave 10 is not wave 20); 5 to 11 characters may have one wrong, missing or extra character, longer two."""
    if term in text:
        return True
    allowed_typos = 0 if len(term) < 5 or any(c.isdigit() for c in term) else 1 if len(term) < 12 else 2
    if not allowed_typos:
        return False
    row = list(range(len(term) + 1))         # edit distance against the closest stretch of the text
    for ch in text:
        diag, row[0] = row[0], 0             # a match may start anywhere
        for i, want in enumerate(term, 1):
            diag, row[i] = row[i], min(row[i] + 1, row[i - 1] + 1, diag + (want != ch))
        if row[-1] <= allowed_typos:
            return True
    return False


def event_matches(text, kw, typos=False):
    """text: normalised OCR text; kw: the keyword expression of the record."""
    found = near_in if typos else (lambda t, whole: t in whole)
    return any(all(found(t, text) for t in g) for g in keyword_groups(kw))


def parse_ids(text):
    return list(dict.fromkeys(re.findall(r"\d{15,21}", text or "")))


def parse_role_file(text):
    """role_id.txt -> {name (lower case): [ids]}. Lines look like  Boss = 123456789012345678  (# starts a comment)."""
    aliases = {}
    for line in (text or "").splitlines():
        name, eq, rest = line.split("#", 1)[0].partition("=")
        ids = parse_ids(rest)
        if eq and name.strip() and ids:
            aliases[name.strip().lower()] = ids
    return aliases


def resolve_targets(cell, aliases):
    """Role ID cell -> (role ids, user ids, unknown names). Entries are separated by commas or semicolons:
    a number, <@&number>, a Name from role_id.txt, or u:number for a user."""
    roles, users, unknown = [], [], []
    for tok in re.split(r"[,;\n]+", cell or ""):
        tok = tok.strip()
        if not tok:
            continue
        if tok.lower().startswith("u:"):
            users += parse_ids(tok)
        elif re.fullmatch(r"[\d\s<@&>]+", tok):
            roles += parse_ids(tok)
        elif tok.lower() in aliases:
            roles += aliases[tok.lower()]
        else:
            unknown.append(tok)
    return list(dict.fromkeys(roles)), list(dict.fromkeys(users)), unknown


def valid_webhook(url):
    return bool(WEBHOOK_RE.match(url or ""))


def build_message(ev, label):
    pings = [f"<@&{r}>" for r in ev["roles"]] + [f"<@{u}>" for u in ev["users"]]
    msg = (" ".join(pings) + " " if pings else "") + f"**{ev['name']}** detected on `{label}`"
    extra = [f"{h}: {v}" for h, v in ev.get("custom", []) if v]
    return msg + ("\n" + " | ".join(extra) if extra else "")


SEND_RETRIES = 6                       # attempts per message
RETRY_DELAYS = (1, 2, 4, 8, 15)        # seconds to wait after attempt 1, 2, 3 ... (the last value repeats)
SEND_GIVE_UP = 120.0                   # stop retrying this long after detection (a very late ping is stale)
SHOW_DELAY_AFTER = 5.0                 # add the "sent Ns after detection" line when slower than this (0 = always)


NOTE_MODES = ("Delay only", "Reason and delay")


def with_delay_note(content, elapsed, attempt, reasons=None):
    """Footer under the ping. reasons=None: just the delay. Otherwise also the attempt number and why the earlier
    attempts failed, e.g. '(attempt 3: timed out x2, HTTP 502)'. Reasons are fixed phrases - never the URL."""
    note = f"\n-# \u23f1 sent {elapsed:.1f}s after detection"
    if reasons:
        counts = {}
        for r in reasons:
            counts[r] = counts.get(r, 0) + 1
        why = ", ".join(r + (f" x{n}" if n > 1 else "") for r, n in counts.items())
        note += f" (attempt {attempt}: {why})"
    return content[:1900 - len(note)] + note


def clean_sender(name):
    """A webhook sender name Discord will accept; the default if nothing usable is left."""
    name = str(name or "")
    for bad in ("discord", "clyde", "```", "@", "#", ":"):
        while bad in name.lower():
            i = name.lower().index(bad)
            name = name[:i] + name[i + len(bad):]
    name = name.strip()[:80].strip()
    return DEFAULT_SENDER if not name or name.lower() in ("everyone", "here") else name


def instance_snap(snap, key):
    """The snapshot as one instance sees it: its own read area and the sets it watches (None = all)."""
    rule = snap["assign"].get(key) or {}
    area = rule.get("area")
    sets = rule.get("sets")
    return dict(snap, area=snap["areas"][area] if area in snap["areas"] else snap["area"],
                sets=None if sets is None else frozenset(sets))


def allowed(ev, snap):
    return snap.get("sets") is None or ev["set"] in snap["sets"]


def send_webhook(url, content, roles, users, detected_at=None, log=None, sleep=time.sleep, note_mode="delay",
                 sender=None):
    """Post to Discord and retry on timeouts, connection errors, HTTP 429 and 5xx. Other 4xx answers (a wrong or
    deleted webhook) are not retried. When detected_at is given, a message that was retried or slow carries the
    time it took (note_mode 'reason' adds why the earlier attempts failed). -> (attempts used, seconds since detected_at (or since the call started))."""
    start = detected_at if detected_at is not None else time.time()
    last, reasons = "unknown error", []
    for attempt in range(1, SEND_RETRIES + 1):
        elapsed = time.time() - start
        body = content[:1900]
        if detected_at is not None and (attempt > 1 or elapsed >= SHOW_DELAY_AFTER):
            body = with_delay_note(content, elapsed, attempt, reasons if note_mode == "reason" else None)
        # allowed_mentions lists exactly who may be pinged, so nothing else in the text can ping anyone
        payload = {"content": body, "username": clean_sender(sender),
                   "allowed_mentions": {"parse": [], "roles": roles, "users": users}}
        wait = RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)]
        try:
            r = requests.post(url, json=payload, timeout=(5, 10))      # (connect, read): fail fast, then retry
        except requests.exceptions.Timeout:
            last = "timed out"
        except requests.exceptions.RequestException as e:
            last = f"connection error ({type(e).__name__})"
        else:
            if r.status_code < 400:
                return attempt, time.time() - start
            if r.status_code == 429:
                last = "rate limited"
                try:
                    wait = min(float(r.json().get("retry_after", 1)), 10)
                except Exception:
                    wait = 1.0
            elif r.status_code >= 500:
                last = f"HTTP {r.status_code}"
            else:
                raise RuntimeError(f"Discord answered HTTP {r.status_code}")       # not worth retrying
        reasons.append(last)
        if attempt == SEND_RETRIES or time.time() - start + wait > SEND_GIVE_UP:
            break
        if log:
            log(f"Webhook attempt {attempt} failed ({last}) - retrying in {wait:g}s")
        sleep(wait)
    raise RuntimeError(f"gave up after {attempt} attempt(s), {time.time() - start:.0f}s ({last})")


def crop_rel(frame, region):
    if not region:
        return frame
    fh, fw = frame.shape[:2]
    crop = frame[int(region[1] * fh):int(region[3] * fh), int(region[0] * fw):int(region[2] * fw)]
    return crop if crop.size else frame


UNKNOWN_SCALES = (0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.15, 1.3, 1.5, 1.75, 2.0, 2.5)


NEAR_SIZES = (0.985, 1.015, 0.97, 1.03, 0.955, 1.045)
FIT_SEARCH = tuple(1 + 0.025 * i for i in range(-4, 5))   # a text-height estimate can be out by about 10%


def same_picture(before, now):
    """True only if nothing worth reading changed. Counts changed pixels at full size: an average over the whole
    window hides a new line of chat, which touches well under 1% of it."""
    if before is None or before.shape != now.shape:
        return False
    return int(np.count_nonzero(cv2.absdiff(before, now) > 30)) < 20


def valid_fit(value):
    """[scale, window width] saved by 'Match text size to chat', or None."""
    if (isinstance(value, (list, tuple)) and len(value) == 2 and all(type(v) in (int, float) for v in value)
            and 0.25 <= value[0] <= 4 and 0 < value[1] <= 20000):
        return [float(value[0]), int(value[1])]
    return None


def text_color(img):
    """(b, g, r) of the lettering in a screenshot of light or coloured text on a darker box, or None."""
    bg = np.median(img.reshape(-1, 3), axis=0)
    value = img.max(axis=2).astype(int)
    ink = (np.abs(img - bg).max(axis=2) > 37) & (value > bg.max() + 40)
    if np.count_nonzero(ink) < 20:
        return None
    core = ink & (value >= np.percentile(value[ink], 50))    # the brighter half skips soft edges
    return tuple(int(c) for c in np.median(img[core], axis=0))


def text_map(img, color):
    """Grayscale picture of how close each pixel is to the text colour (255 = exactly that colour)."""
    d = cv2.absdiff(img, np.full(img.shape, color, np.uint8))
    d = cv2.max(cv2.max(d[:, :, 0], d[:, :, 1]), d[:, :, 2])
    return cv2.subtract(np.full(d.shape, 255, np.uint8), cv2.convertScaleAbs(d, alpha=2.5))


def shot_score(frame, tmpl_gray, ref_w, area, fit=None, clean=False, ink=None, near=False, good=1.0, spot=None):
    """How well a grayscale screenshot matches the window picture (0..1). Cheap by design:
    only the read area is searched, in grayscale, shrunk only as far as the screenshot's own size
    allows, so the score doesn't depend on how large the read area is.
    ref_w > 0: the screenshot was taken at that window width, so it is rescaled once to this window.
    ref_w == 0: its scale is unknown (a cropped picture from elsewhere), so a range of scales is tried.
    fit = [scale, width]: resized to match the chat text in a window that wide; sizes close to it are tried.
    near: if the expected size scores under `good`, sizes up to 4.5% either side are tried too.
    spot: pass a list to receive [score, (x, y, w, h)], the best match in read-area pixels."""
    if float(tmpl_gray.std()) < 3.0:                         # a flat colour has nothing to compare (OpenCV would say 1.0)
        return 0.0
    # ink: match by text colour; tmpl_gray is then text_map() of the screenshot, and the top-hat isn't used
    if ink:
        g0, clean = text_map(crop_rel(frame, area), ink), False
    else:
        g0 = cv2.cvtColor(crop_rel(frame, area), cv2.COLOR_BGR2GRAY)
    # clean: a top-hat keeps thin bright strokes (light text) and removes most of what shows through behind them
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    if clean:
        g0 = cv2.morphologyEx(g0, cv2.MORPH_TOPHAT, kernel)
    scales = (template_scale(frame.shape[1], ref_w),) if ref_w and ref_w > 0 else UNKNOWN_SCALES

    def one(s):
        t = tmpl_gray
        if s != 1.0:
            t = cv2.resize(t, (max(1, int(t.shape[1] * s)), max(1, int(t.shape[0] * s))),
                           interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_LINEAR)
        if clean:
            t = cv2.morphologyEx(t, cv2.MORPH_TOPHAT, kernel)
        g = g0
        f = min(1.0, 24.0 / min(t.shape[:2]))                # from the screenshot only, never from the read area
        if f < 1.0:
            g = cv2.resize(g, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
            t = cv2.resize(t, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        if t.shape[0] < 4 or t.shape[1] < 4 or t.shape[0] > g.shape[0] or t.shape[1] > g.shape[1]:
            return 0.0
        g, t = cv2.GaussianBlur(g, (3, 3), 0), cv2.GaussianBlur(t, (3, 3), 0)   # smooths resampling differences
        _, score, _, at = cv2.minMaxLoc(cv2.matchTemplate(g, t, cv2.TM_CCOEFF_NORMED))
        if not np.isfinite(score):
            return 0.0
        if spot is not None and (not spot or score > spot[0]):
            used = f if f < 1.0 else 1.0
            spot[:] = [score, tuple(round(v / used) for v in (*at, t.shape[1], t.shape[0]))]
        return float(score)

    if fit:
        base = fit[0] * template_scale(frame.shape[1], fit[1])
        return max(one(base * k) for k in FIT_SEARCH)
    if len(scales) == 1:
        best = one(scales[0])
        for k in NEAR_SIZES if near else ():
            if best >= good:
                break
            best = max(best, one(scales[0] * k))
        return best
    coarse = [(one(c), c) for c in scales]
    best = max(coarse)[1]
    return max([sc for sc, _ in coarse] + [one(best * k) for k in (0.92, 0.96, 1.04, 1.08)])   # refine around the best


def estimate_scale(frame, img, lo=0.35, hi=2.8, work_w=480):
    """Uniform scale s so that img resized by s matches frame's native pixel size. -> (s, score).
    Coarse search on a shrunk copy, then refined +-7% at full size. Used to rebuild a foreign screenshot at native scale."""
    gray = lambda a: a if a.ndim == 2 else cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
    F, I = gray(frame), gray(img)
    w = min(1.0, work_w / F.shape[1])
    Fc = cv2.GaussianBlur(cv2.resize(F, None, fx=w, fy=w, interpolation=cv2.INTER_AREA), (3, 3), 0)

    def score(sc, F_, scale_in):
        k = sc * scale_in
        tw, th = int(I.shape[1] * k), int(I.shape[0] * k)
        if tw < 12 or th < 12 or tw > F_.shape[1] or th > F_.shape[0]:
            return -1.0
        t = cv2.resize(I, (tw, th), interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_LINEAR)
        t = cv2.GaussianBlur(t, (3, 3), 0)
        if float(t.std()) < 3.0:
            return -1.0
        r = float(cv2.matchTemplate(F_, t, cv2.TM_CCOEFF_NORMED).max())
        return r if np.isfinite(r) else -1.0

    coarse = np.geomspace(lo, hi, 28)
    best = coarse[int(np.argmax([score(c, Fc, w) for c in coarse]))]
    fine = best * np.geomspace(0.93, 1.07, 15)
    Fb = cv2.GaussianBlur(F, (3, 3), 0)
    fs = [score(c, Fb, 1.0) for c in fine]
    i = int(np.argmax(fs))
    return float(fine[i]), float(fs[i])


def box_scale(base, live):
    """(width, height) of the same words boxed on the saved picture and on a live snap -> (scale, boxes agree).
    The longer side gives the scale: a pixel of error matters least there."""
    rw, rh = live[0] / base[0], live[1] / base[1]
    return (rw if base[0] >= base[1] else rh), abs(rw / rh - 1) <= 0.25


def migrate_old(old):
    """The earlier Event detector saved 'events' (roles + users columns). Fold those into one Role ID cell."""
    rows = old.get("rows") or []
    if not rows or not isinstance(rows[0].get("kw", ""), str):
        return {}
    out = []
    for r in rows:
        users = ", ".join("u:" + u for u in parse_ids(r.get("users", "")))
        out.append({"name": r.get("name", ""), "custom": list(r.get("custom", [])),
                    "role": ", ".join(x for x in ((r.get("roles") or "").strip(), users) if x), "kw": r.get("kw", "")})
    return {"custom": list(old.get("custom", [])), "rows": out, "interval": old.get("interval", "10"),
            "cooldown": old.get("cooldown", "120"), "region": old.get("region")}


# ---------------------------------------------------------------- widgets
# ---------------------------------------------------------------- sharing events (import / export)
BUNDLE_FORMAT = "multirbx-events"
MAX_MEMBER = 20 * 1024 * 1024      # a bundle comes from someone else, so cap what is read from it
MAX_RECORDS = 500


MAX_SETS = 30
MAX_AREAS = 30
DEFAULT_AREA = "Default"


def clean_sets(saved, current):
    """Saved sets -> (list of {name, on} with unique names, at least one; the set being shown)."""
    sets = []
    for s in saved or []:
        name = str(s.get("name", "")).strip()[:40] if isinstance(s, dict) else ""
        if name and name not in (x["name"] for x in sets):
            sets.append({"name": name, "on": bool(s.get("on", True))})
    sets = sets or [{"name": "Set 1", "on": True}]
    return sets, current if current in (s["name"] for s in sets) else sets[0]["name"]


def shot_size_text(row):
    w, h = row.get("shot_ref_w") or 0, row.get("shot_ref_h") or 0
    if w and h:
        return f"{w}x{h}"
    return f"{w} wide (height not recorded)" if w else "not recorded"


def valid_area(value):
    """[left, top, right, bottom] as fractions of the window, or None if it isn't a usable box."""
    if (isinstance(value, (list, tuple)) and len(value) == 4 and all(type(v) in (int, float) for v in value)
            and 0 <= value[0] < value[2] <= 1 and 0 <= value[1] < value[3] <= 1):
        return [float(v) for v in value]
    return None


def sized_area(size_from, x, y):
    """A box as wide and tall as size_from with its top left at (x, y), pushed back inside the window."""
    w, h = size_from[2] - size_from[0], size_from[3] - size_from[1]
    x, y = min(max(x, 0.0), 1.0 - w), min(max(y, 0.0), 1.0 - h)
    return (x, y, x + w, y + h)


def area_text(area, launch_size=""):
    if not area:
        return "the whole window"
    x0, y0, x1, y1 = area
    text = f"{x0:.0%}-{x1:.0%} across, {y0:.0%}-{y1:.0%} down"
    size = re.fullmatch(r"\s*(\d+)\s*[x×*]\s*(\d+)\s*", launch_size or "", re.IGNORECASE)
    if size:
        w, h = int(size.group(1)), int(size.group(2))
        text += f" (at {w}x{h}: {round((x1 - x0) * w)}x{round((y1 - y0) * h)} pixels)"
    return text


def window_size_report(rows, launch_size, area=None):
    lines = ["MultiRBX shared events", "",
             f"Window size setting used for launching: {launch_size or 'not set'}", "",
             f"Detection area: {area_text(area, launch_size)}", "",
             "Window size each screenshot was taken at:"]
    shots = [r for r in rows if r.get("shot")]
    lines += [f"  {r.get('name') or '(no name)'}: {shot_size_text(r)}" for r in shots] or ["  (no screenshots)"]
    lines += ["", "For the best screenshot matching, use the same window size as above, or take the screenshots again."]
    return "\n".join(lines) + "\n"


def export_bundle(path, custom, rows, role_text, shot_dir, launch_size, area=None):
    """Write the records, their screenshots, the role names and window_size.txt to one file.
    The Discord webhook link is never included. -> number of screenshots written"""
    out, files = [], {}
    for n, row in enumerate(rows, start=1):
        row = dict(row)
        source = os.path.join(shot_dir, row["shot"]) if row.get("shot") else ""
        if source and os.path.isfile(source):
            member = f"screenshots/{n}.png"
            with open(source, "rb") as f:
                files[member] = f.read()
            row["shot"] = member
        else:
            row["shot"] = None
        out.append(row)
    area = valid_area(area)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("events.json", json.dumps({"format": BUNDLE_FORMAT, "version": 1, "custom": custom,
                                              "rows": out, "roles": role_text, "area": area}, indent=2))
        z.writestr("window_size.txt", window_size_report(out, launch_size, area).replace("\n", "\r\n"))
        for member, data in files.items():
            z.writestr(member, data)
    return len(files)


def read_bundle(path):
    """-> (custom column names, records, role file text, window size text, detection area or None). Nothing is unpacked to disk;
    each record's "png" holds its screenshot bytes (or None). ValueError if it isn't a usable export."""
    def member(z, name):
        if z.getinfo(name).file_size > MAX_MEMBER:
            raise ValueError("a file inside is too large")
        return z.read(name)

    def number(value):
        return value if type(value) is int and 0 <= value <= 20000 else 0

    try:
        with zipfile.ZipFile(path) as z:
            data = json.loads(member(z, "events.json").decode("utf-8"))
            if data.get("format") != BUNDLE_FORMAT:
                raise ValueError("it isn't a MultiRBX event export")
            custom = [str(c).strip() for c in data.get("custom", []) if str(c).strip()][:20]
            rows = []
            for r in data["rows"][:MAX_RECORDS]:
                rows.append({"name": str(r.get("name", "")), "role": str(r.get("role", "")),
                             "kw": str(r.get("kw", "")), "set": str(r.get("set") or "").strip()[:40], "custom": [str(v) for v in r.get("custom", [])],
                             "use_shot": bool(r.get("use_shot")), "on": bool(r.get("on", True)),
                             "ocr_check": bool(r.get("ocr_check")), "hook": str(r.get("hook") or "")[:400], "hook_roles": str(r.get("hook_roles") or "")[:2000],
                             "shot_ref_w": number(r.get("shot_ref_w")), "shot_ref_h": number(r.get("shot_ref_h")),
                             "shot_fit": valid_fit(r.get("shot_fit")),
                             "png": member(z, str(r["shot"])) if r.get("shot") else None})
            sizes = member(z, "window_size.txt").decode("utf-8", "replace") if "window_size.txt" in z.namelist() else ""
            return (custom, rows, str(data.get("roles", "")), sizes.replace("\r\n", "\n"),
                    valid_area(data.get("area")))
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"it couldn't be read ({type(e).__name__})") from e


class ScrollFrame(ttk.Frame):
    def __init__(self, parent, height=170):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, height=height, highlightthickness=0)
        xs = ttk.Scrollbar(self, orient="horizontal", command=self.canvas.xview)
        ys = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=xs.set, yscrollcommand=ys.set)
        self.wheel_canvas = self.canvas                  # ui.py scrolls it with the wheel (Shift = sideways)
        self.inner = ttk.Frame(self.canvas)
        self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        xs.pack(side="bottom", fill="x")
        ys.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)


class AreaPicker(tk.Toplevel):
    """Snap an instance, then drag a box over the part of its window the OCR should read."""
    VIEW_W, VIEW_H = 720, 420

    def __init__(self, parent, app, cap_mode, current, on_done, name="Default"):
        super().__init__(parent)
        self.title("Set OCR area - snap an instance, then drag a box over the text to read")
        self.transient(parent.winfo_toplevel())
        self.app, self.cap_mode, self.on_done = app, cap_mode, on_done
        self.rel = tuple(current) if current else None
        self.photo, self.dw, self.dh, self._p0 = None, self.VIEW_W, self.VIEW_H, None
        everywhere = {DEFAULT_AREA: parent.region, **parent.areas}
        self.sizes = {n: r for n, r in everywhere.items() if r and n != name}
        self.sized = None                                    # the area whose size was copied: a click moves the box
        top = ttk.Frame(self)
        top.pack(fill="x", padx=6, pady=6)
        self.inst_var = tk.StringVar()
        self.inst_box = ttk.Combobox(top, textvariable=self.inst_var, width=28, state="readonly",
                                     postcommand=self._refresh)
        self.inst_box.pack(side="left")
        ttk.Button(top, text="Snap instance", command=self.capture_now).pack(side="left", padx=6)
        if self.sizes:
            ttk.Label(top, text="Use the size of").pack(side="left", padx=(12, 4))
            pick = ttk.Combobox(top, values=list(self.sizes), width=20, state="readonly")
            pick.pack(side="left")
            pick.bind("<<ComboboxSelected>>", lambda _e: self.use_size(pick.get()))
            ttk.Label(self, foreground="gray", text="After choosing a size, click the picture to move the box "
                      "there. Drag to draw a new size instead.").pack(anchor="w", padx=6)
        self.canvas = tk.Canvas(self, width=self.VIEW_W, height=self.VIEW_H, bg="#202020", highlightthickness=0)
        self.canvas.pack(padx=6)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Button(bar, text="Use this area", command=self.accept).pack(side="left")
        ttk.Button(bar, text="Clear (whole window)", command=self.clear).pack(side="left", padx=6)
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="left")
        ttk.Label(self, foreground="gray", text="The area is saved as a proportion of the window, so it fits "
                  "every instance. The instance you snapped is remembered too.").pack(anchor="w", padx=6, pady=(0, 6))
        self._refresh()
        if self.inst_var.get():
            self.capture_now()

    def _pid(self):
        sel = self.inst_var.get()
        return int(sel.split(" ")[0]) if sel[:1].isdigit() else None

    def _refresh(self):
        items = [f"{pid} - {label}" for pid, label in self.app.list_instances()]
        self.inst_box["values"] = items
        if self.inst_var.get() not in items:
            self.inst_var.set(items[0] if items else "")

    def capture_now(self):
        pid = self._pid()
        if pid is None:
            messagebox.showinfo("Set OCR area", "Open a Roblox instance first.", parent=self)
            return
        try:
            hwnd = find_hwnd(pid)
            if not hwnd:
                raise RuntimeError("Couldn't find that instance's window.")
            frame = capture(hwnd, self.cap_mode)
        except Exception as e:
            messagebox.showerror("Set OCR area", str(e), parent=self)
            return
        fh, fw = frame.shape[:2]
        scale = min(self.VIEW_W / fw, self.VIEW_H / fh)
        self.dw, self.dh = max(1, int(fw * scale)), max(1, int(fh * scale))
        self.photo = vision.ImageTk.PhotoImage(vision.Image.fromarray(frame[:, :, ::-1]).resize((self.dw, self.dh)))
        self.canvas.config(width=self.dw, height=self.dh)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        self._draw()
        if is_blank(frame):
            messagebox.showwarning("Set OCR area", "The picture is black. Try the 'Screen' capture mode and "
                                   "make sure the window isn't minimized.", parent=self)

    def _draw(self):
        self.canvas.delete("sel")
        if self.rel:
            x0, y0, x1, y1 = self.rel
            self.canvas.create_rectangle(x0 * self.dw, y0 * self.dh, x1 * self.dw, y1 * self.dh,
                                         outline="#00ff66", width=2, tags="sel")

    def _press(self, e):
        self._p0 = (e.x, e.y)

    def _drag(self, e):
        if self._p0:
            self.canvas.delete("sel")
            self.canvas.create_rectangle(*self._p0, e.x, e.y, outline="#00ff66", width=2, tags="sel")

    def _release(self, e):
        if not self._p0:
            return
        x0, x1 = sorted((min(max(self._p0[0], 0), self.dw), min(max(e.x, 0), self.dw)))
        y0, y1 = sorted((min(max(self._p0[1], 0), self.dh), min(max(e.y, 0), self.dh)))
        self._p0 = None
        if x1 - x0 >= 8 and y1 - y0 >= 8:
            self.rel = (x0 / self.dw, y0 / self.dh, x1 / self.dw, y1 / self.dh)
            self.sized = None
        elif self.sized and x1 - x0 < 8 and y1 - y0 < 8:     # a click: centre the copied size on it
            src = self.sizes[self.sized]
            self.rel = sized_area(src, e.x / self.dw - (src[2] - src[0]) / 2, e.y / self.dh - (src[3] - src[1]) / 2)
        self._draw()

    def use_size(self, name):
        src = self.sizes[name]
        self.sized = name
        self.rel = sized_area(src, *(self.rel or src)[:2])   # keep this box's corner; with no box, copy exactly
        self._draw()

    def accept(self):
        if not self.rel:
            messagebox.showinfo("Set OCR area", "Drag a box over the area first (or press Clear).", parent=self)
            return
        pid = self._pid()
        label = dict(self.app.list_instances()).get(pid)
        self.on_done(self.rel, instance_key(pid, label) if pid is not None else None)
        self.destroy()

    def clear(self):
        self.on_done(None, None)
        self.destroy()


class ShotPicker(tk.Toplevel):
    """Get a picture of the event - snap an instance while it shows, or load a screenshot file - then drag a box
    around just the part that identifies the event (a banner, an icon, a line of text)."""
    VIEW_W, VIEW_H = 720, 420

    def __init__(self, parent, app, cap_mode, on_done, area=None):
        super().__init__(parent)
        self.area = area                                     # the OCR read area (proportions of the window)
        self.title("Event screenshot - snap an instance or load a file, then drag a box around the event")
        self.transient(parent.winfo_toplevel())
        self.app, self.cap_mode, self.on_done = app, cap_mode, on_done
        self.frame, self.rel, self.photo = None, None, None
        self.dw, self.dh, self._p0 = self.VIEW_W, self.VIEW_H, None
        top = ttk.Frame(self)
        top.pack(fill="x", padx=6, pady=6)
        self.inst_var = tk.StringVar()
        self.inst_box = ttk.Combobox(top, textvariable=self.inst_var, width=26, state="readonly",
                                     postcommand=self._refresh)
        self.inst_box.pack(side="left")
        ttk.Button(top, text="Snap instance", command=self.snap).pack(side="left", padx=6)
        ttk.Button(top, text="Load image file...", command=self.load_file).pack(side="left")
        ttk.Button(top, text="Rescale to native", command=self.rescale_native).pack(side="left", padx=6)
        ttk.Button(top, text="Match font size to live chat", command=self.match_font).pack(side="left")
        ttk.Button(top, text="Use whole image (unknown size)", command=self.use_whole).pack(side="left", padx=6)
        self.canvas = tk.Canvas(self, width=self.VIEW_W, height=self.VIEW_H, bg="#202020", highlightthickness=0)
        self.canvas.pack(padx=6)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Button(bar, text="Use this screenshot",
                   command=self.accept).pack(side="left")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="left", padx=6)
        self.size_text = tk.StringVar()
        ttk.Label(bar, textvariable=self.size_text).pack(side="right")
        ttk.Label(self, foreground="gray", justify="left", text=(
            "Events are rare, so you can load a screenshot taken when one happened (a picture of the Roblox window "
            "at its normal size).\nA tight box around something that only appears during the event works best.")
                  ).pack(anchor="w", padx=6, pady=(0, 6))
        self._refresh()

    def _refresh(self):
        items = [f"{pid} - {label}" for pid, label in self.app.list_instances()]
        self.inst_box["values"] = items
        if self.inst_var.get() not in items:
            self.inst_var.set(items[0] if items else "")

    def snap(self):
        sel = self.inst_var.get()
        if not sel[:1].isdigit():
            messagebox.showinfo("Event screenshot", "Open a Roblox instance first.", parent=self)
            return
        try:
            hwnd = find_hwnd(int(sel.split(" ")[0]))
            if not hwnd:
                raise RuntimeError("Couldn't find that instance's window.")
            frame = capture(hwnd, self.cap_mode)
        except Exception as e:
            messagebox.showerror("Event screenshot", str(e), parent=self)
            return
        self._show(frame)
        self.size_text.set(f"Snapped at {frame.shape[1]}x{frame.shape[0]}")
        if is_blank(frame):
            messagebox.showwarning("Event screenshot", "The picture is black. Try the 'Screen' capture mode and "
                                   "make sure the window isn't minimized.", parent=self)

    def load_file(self):
        path = filedialog.askopenfilename(parent=self, title="Choose a screenshot",
                                          filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp"), ("All files", "*.*")])
        if not path:
            return
        img = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            messagebox.showerror("Event screenshot", "Couldn't read that image.", parent=self)
            return
        self._show(img)

    def match_font(self):
        """Resize the loaded picture by the sizes of the same words boxed on it and on a live snap."""
        if self.frame is None:
            messagebox.showinfo("Event screenshot", "Load a picture first.", parent=self)
            return

        def done(_name, s, ref):
            h, w = self.frame.shape[:2]
            new = cv2.resize(self.frame, (max(1, round(w * s)), max(1, round(h * s))),
                             interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC)
            if new.shape[0] < 8 or new.shape[1] < 8:
                messagebox.showinfo("Event screenshot", "The resized picture is too small to use.", parent=self)
                return
            if messagebox.askyesno("Event screenshot", f"Resize by {s:.2f}x to {new.shape[1]}x{new.shape[0]} and "
                                   "save it as this record's screenshot?", parent=self):
                self.on_done(new, ref)
                self.destroy()

        pick_scale(self, self.app, self.cap_mode, self.area, {"Loaded picture": self.frame}, done)

    def use_whole(self):
        """The loaded picture is already cropped to the event and its size is unknown: save all of it, with no
        reference width, so scanning tries a range of sizes instead of assuming one."""
        if self.frame is None:
            messagebox.showinfo("Event screenshot", "Load a picture first.", parent=self)
            return
        fh, fw = self.frame.shape[:2]
        if fh < 8 or fw < 8:
            messagebox.showinfo("Event screenshot", "That picture is too small.", parent=self)
            return
        if float(cv2.cvtColor(self.frame, cv2.COLOR_BGR2GRAY).std()) < 3.0:
            messagebox.showinfo("Event screenshot", "That picture is almost a single flat colour, so there is nothing "
                                "to recognise.", parent=self)
            return
        self.on_done(self.frame.copy(), (0, 0))
        self.destroy()

    def rescale_native(self):
        """Rebuild a loaded (foreign) picture at this machine's native scale by matching it against a live
        capture of the chosen instance. Whatever is cropped afterwards is saved at native scale."""
        if self.frame is None:
            messagebox.showinfo("Event screenshot", "Load a picture first.", parent=self)
            return
        sel = self.inst_var.get()
        if not sel[:1].isdigit():
            messagebox.showinfo("Event screenshot", "Open a Roblox instance first.", parent=self)
            return
        try:
            hwnd = find_hwnd(int(sel.split(" ")[0]))
            if not hwnd:
                raise RuntimeError("Couldn't find that instance's window.")
            live = capture(hwnd, self.cap_mode)
        except Exception as e:
            messagebox.showerror("Event screenshot", str(e), parent=self)
            return
        if is_blank(live):
            messagebox.showwarning("Event screenshot", "The live picture is black. Try the 'Screen' capture mode.",
                                   parent=self)
            return
        s, sc = estimate_scale(live, self.frame)
        if sc < 0.5 and self.frame.shape[1] < 0.5 * live.shape[1]:
            messagebox.showinfo("Event screenshot", "This looks like a cropped picture (just the event text), so its "
                                "size can only be found if that text is showing in the instance right now. It isn't, "
                                "so use 'Use whole image (unknown size)' - the scan will search for the right size.",
                                parent=self)
            return
        if sc < 0.5:                                         # nothing in common with the live window was found
            if not messagebox.askyesno(
                    "Event screenshot",
                    f"No confident match with the live window (best {sc:.2f}).\n\nTreat the loaded picture as a "
                    "full window and fit it to the instance's window width instead?", parent=self):
                return
            s = live.shape[1] / self.frame.shape[1]
        h, w = self.frame.shape[:2]
        new = cv2.resize(self.frame, (max(1, round(w * s)), max(1, round(h * s))),
                         interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC)
        self._show(new)
        messagebox.showinfo("Event screenshot", f"Rescaled by {s:.2f} (match {sc:.2f}). "
                            "Now drag a box around the event.", parent=self)

    def _show(self, frame):
        self.frame, self.rel = frame, None
        fh, fw = frame.shape[:2]
        self.size_text.set(f"Picture size: {fw}x{fh}")
        scale = min(self.VIEW_W / fw, self.VIEW_H / fh)
        self.dw, self.dh = max(1, int(fw * scale)), max(1, int(fh * scale))
        self.photo = vision.ImageTk.PhotoImage(vision.Image.fromarray(frame[:, :, ::-1]).resize((self.dw, self.dh)))
        self.canvas.config(width=self.dw, height=self.dh)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)

    def _press(self, e):
        self._p0 = (e.x, e.y)

    def _drag(self, e):
        if self._p0 and self.frame is not None:
            self.canvas.delete("sel")
            self.canvas.create_rectangle(*self._p0, e.x, e.y, outline="#00ff66", width=2, tags="sel")

    def _release(self, e):
        if not self._p0 or self.frame is None:
            return
        x0, x1 = sorted((min(max(self._p0[0], 0), self.dw), min(max(e.x, 0), self.dw)))
        y0, y1 = sorted((min(max(self._p0[1], 0), self.dh), min(max(e.y, 0), self.dh)))
        self._p0 = None
        if x1 - x0 >= 8 and y1 - y0 >= 8:
            self.rel = (x0 / self.dw, y0 / self.dh, x1 / self.dw, y1 / self.dh)

    def accept(self):
        if self.frame is None or not self.rel:
            messagebox.showinfo("Event screenshot", "Snap or load a picture, then drag a box around the event.", parent=self)
            return
        fh, fw = self.frame.shape[:2]
        x0, y0, x1, y1 = (int(round(self.rel[0] * fw)), int(round(self.rel[1] * fh)),
                          int(round(self.rel[2] * fw)), int(round(self.rel[3] * fh)))
        crop = self.frame[y0:y1, x0:x1].copy()
        if crop.shape[0] < 8 or crop.shape[1] < 8:
            messagebox.showinfo("Event screenshot", "The box is too small.", parent=self)
            return
        if float(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY).std()) < 3.0:
            messagebox.showinfo("Event screenshot", "That box is almost a single flat colour, so there is nothing to "
                                "recognise. Include some text, an icon or an edge.", parent=self)
            return
        self.on_done(crop, (fw, fh))
        self.destroy()


class BoxPicker(tk.Toplevel):
    """Show a picture with zoom and scrolling; the user drags a box. on_done(name, (w, h) in picture pixels, ref)."""
    VIEW_W, VIEW_H = 720, 360

    def __init__(self, parent, title, help_text, on_done, pictures=None, app=None, cap_mode=None, area=None):
        super().__init__(parent)
        self.title(title)
        self.transient(parent.winfo_toplevel())
        self.on_done, self.pictures, self.app = on_done, pictures, app
        self.cap_mode, self.area = cap_mode, area
        self.img, self.ref, self.box, self._p0, self.photo, self.z = None, None, None, None, None, 1.0
        ttk.Label(self, text=help_text, wraplength=self.VIEW_W, justify="left").pack(anchor="w", padx=8, pady=6)
        top = ttk.Frame(self)
        top.pack(fill="x", padx=8)
        self.src = tk.StringVar()
        self.src_box = ttk.Combobox(top, textvariable=self.src, width=30, state="readonly")
        self.src_box.pack(side="left")
        if pictures is None:
            self.src_box.config(postcommand=self._refresh)
            ttk.Button(top, text="Snap instance", command=self.snap).pack(side="left", padx=6)
            self._refresh()
        else:
            self.src_box.config(values=list(pictures))
            self.src_box.bind("<<ComboboxSelected>>", lambda _e: self.show(pictures[self.src.get()]))
        ttk.Label(top, text="Zoom").pack(side="left", padx=(12, 4))
        self.zoom = tk.StringVar(value="Fit")
        zoom = ttk.Combobox(top, textvariable=self.zoom, values=("Fit", "1x", "2x", "4x", "8x"), width=5,
                            state="readonly")
        zoom.pack(side="left")
        zoom.bind("<<ComboboxSelected>>", lambda _e: self.draw())
        holder = ttk.Frame(self)
        holder.pack(padx=8, pady=6)
        self.canvas = tk.Canvas(holder, width=self.VIEW_W, height=self.VIEW_H, bg="#202020", highlightthickness=0)
        across = ttk.Scrollbar(holder, orient="horizontal", command=self.canvas.xview)
        down = ttk.Scrollbar(holder, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=across.set, yscrollcommand=down.set)
        self.canvas.grid(row=0, column=0)
        down.grid(row=0, column=1, sticky="ns")
        across.grid(row=1, column=0, sticky="ew")
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(bar, text="Use this box", command=self.accept).pack(side="left")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="left", padx=6)
        self.info = tk.StringVar()
        ttk.Label(bar, textvariable=self.info).pack(side="right")
        if pictures:
            self.src.set(next(iter(pictures)))
            self.show(pictures[self.src.get()])

    def _refresh(self):
        items = [f"{pid} - {label}" for pid, label in self.app.list_instances()]
        self.src_box["values"] = items
        if self.src.get() not in items:
            self.src.set(items[0] if items else "")

    def snap(self):
        sel = self.src.get()
        if not sel[:1].isdigit():
            messagebox.showinfo("Match text size", "Open a Roblox instance first.", parent=self)
            return
        try:
            hwnd = find_hwnd(int(sel.split(" ")[0]))
            if not hwnd:
                raise RuntimeError("Couldn't find that instance's window.")
            frame = capture(hwnd, self.cap_mode)
        except Exception as e:
            messagebox.showerror("Match text size", str(e), parent=self)
            return
        if is_blank(frame):
            messagebox.showwarning("Match text size", "The picture is black. Try the 'Screen' capture mode.",
                                   parent=self)
            return
        self.ref = (frame.shape[1], frame.shape[0])
        self.show(crop_rel(frame, self.area))

    def show(self, img):
        self.img = img
        self.draw()

    def draw(self):
        if self.img is None:
            return
        h, w = self.img.shape[:2]
        self.z = (min(self.VIEW_W / w, self.VIEW_H / h) if self.zoom.get() == "Fit"
                  else float(self.zoom.get()[:-1]))
        size = (max(1, round(w * self.z)), max(1, round(h * self.z)))
        shown = vision.Image.fromarray(self.img[:, :, ::-1]).resize(size, vision.Image.NEAREST)
        self.photo = vision.ImageTk.PhotoImage(shown)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        self.canvas.config(scrollregion=(0, 0, *size))
        self.box = None
        self.info.set(f"Picture {w}x{h}")

    def _point(self, e):
        """The mouse position in picture pixels."""
        h, w = self.img.shape[:2]
        return (min(max(round(self.canvas.canvasx(e.x) / self.z), 0), w),
                min(max(round(self.canvas.canvasy(e.y) / self.z), 0), h))

    def _press(self, e):
        if self.img is not None:
            self._p0 = self._point(e)

    def _drag(self, e):
        if self._p0:
            x, y = self._point(e)
            self.canvas.delete("sel")
            self.canvas.create_rectangle(*(v * self.z for v in (*self._p0, x, y)), outline="#00ff66", tags="sel")
            self.info.set(f"Box {abs(x - self._p0[0])}x{abs(y - self._p0[1])}")

    def _release(self, e):
        if not self._p0:
            return
        x, y = self._point(e)
        w, h = abs(x - self._p0[0]), abs(y - self._p0[1])
        self._p0 = None
        self.box = (w, h) if w >= 4 and h >= 4 else None

    def accept(self):
        if not self.box:
            messagebox.showinfo("Match text size", "Drag a box around the words first.", parent=self)
            return
        name, box, ref = self.src.get(), self.box, self.ref
        self.destroy()
        self.on_done(name, box, ref)


def pick_scale(parent, app, cap_mode, area, pictures, on_done):
    """Step 1: box words on a saved picture (the base). Step 2: box the same words on a live snap.
    on_done(base name, scale, (window width, height) of the live snap)."""
    def base_done(name, base, _ref):
        def live_done(_src, live, ref):
            s, agree = box_scale(base, live)
            if not 0.25 <= s <= 4.0:
                messagebox.showinfo("Match text size", f"A {s:.2f}x change is too large to be right.", parent=parent)
                return
            if not agree and not messagebox.askyesno(
                    "Match text size", "The two boxes have different shapes, so they may not hold the same words. "
                    "Use them anyway?", parent=parent):
                return
            on_done(name, s, ref)

        BoxPicker(parent, "Step 2 of 2 - the size on screen now",
                  f"Snap an instance, then box the SAME words ({base[0]}x{base[1]} on the base) as tightly as you "
                  "did before. Only the read area is shown; zoom in for accuracy.",
                  live_done, app=app, cap_mode=cap_mode, area=area)

    BoxPicker(parent, "Step 1 of 2 - the base to resize from",
              "Pick a picture, then drag a tight box around some words in it. Zoom in for accuracy.",
              base_done, pictures=pictures)


class CropPicker(ShotPicker):
    """Trim a screenshot that is already saved. Pixels are only cut away, never resized."""

    def __init__(self, parent, img, on_done):
        tk.Toplevel.__init__(self, parent)
        self.title("Crop screenshot - drag a box around the part to keep")
        self.transient(parent.winfo_toplevel())
        self.on_done, self.photo, self._p0 = on_done, None, None
        self.canvas = tk.Canvas(self, bg="#202020", highlightthickness=0)
        self.canvas.pack(padx=6, pady=6)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Button(bar, text="Save crop", command=self.accept).pack(side="left")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="left", padx=6)
        self.size_text = tk.StringVar()
        ttk.Label(bar, textvariable=self.size_text).pack(side="right")
        self._show(img)

    def accept(self):
        if not self.rel:
            messagebox.showinfo("Crop screenshot", "Drag a box around the part to keep first.", parent=self)
            return
        fh, fw = self.frame.shape[:2]
        x0, y0, x1, y1 = (int(round(v * d)) for v, d in zip(self.rel, (fw, fh, fw, fh)))
        crop = self.frame[y0:y1, x0:x1].copy()
        if crop.shape[0] < 8 or crop.shape[1] < 8 or float(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY).std()) < 3.0:
            messagebox.showinfo("Crop screenshot", "That box is too small or a single flat colour.", parent=self)
            return
        self.on_done(crop)
        self.destroy()


class InstancePicker(tk.Toplevel):
    """Choose which instances the brief focus visits."""

    def __init__(self, parent, app, chosen, on_done):
        super().__init__(parent)
        self.title("Brief focus - choose instances")
        self.transient(parent.winfo_toplevel())
        self.on_done = on_done
        running = {instance_key(pid, label) for pid, label in app.list_instances()}
        self.keys = list(dict.fromkeys(sorted(running) + [k for k in chosen]))
        self.box = tk.Listbox(self, height=10, width=52, selectmode="extended", exportselection=False)
        self.box.pack(padx=8, pady=8)
        for i, k in enumerate(self.keys):
            desc = app.describe(k)
            self.box.insert("end", k + (f"   ({desc})" if desc else "") + ("" if k in running else "   - not running"))
            if k in chosen:
                self.box.selection_set(i)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(bar, text="Select all", command=lambda: self.box.selection_set(0, "end")).pack(side="left")
        ttk.Button(bar, text="Clear", command=lambda: self.box.selection_clear(0, "end")).pack(side="left", padx=6)
        ttk.Button(bar, text="Save", command=self.save).pack(side="right")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="right", padx=6)

    def save(self):
        self.on_done([self.keys[i] for i in self.box.curselection() if i < len(self.keys)])
        self.destroy()


class AreaManager(tk.Toplevel):
    """Make, redraw and delete the named read areas."""

    def __init__(self, tab):
        super().__init__(tab)
        self.tab = tab
        self.title("Detector areas")
        self.transient(tab.winfo_toplevel())
        self.box = tk.Listbox(self, height=8, width=62, exportselection=False)
        self.box.pack(padx=8, pady=8)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=8, pady=(0, 8))
        for text, command in (("New area...", self.new), ("Set region...", self.draw), ("Delete", self.delete)):
            ttk.Button(bar, text=text, command=command).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Close", command=self.destroy).pack(side="right")
        self.fill()

    def fill(self, select=DEFAULT_AREA):
        self.names = [DEFAULT_AREA] + list(self.tab.areas)
        self.box.delete(0, "end")
        for i, name in enumerate(self.names):
            region = self.tab.region if name == DEFAULT_AREA else self.tab.areas[name]
            self.box.insert("end", f"{name}  -  {area_text(region) if region else 'whole window'}")
            if name == select:
                self.box.selection_set(i)

    def _chosen(self):
        picked = self.box.curselection()
        return self.names[picked[0]] if picked else None

    def new(self):
        name = (simpledialog.askstring("New area", "Name for this area:", parent=self) or "").strip()[:40]
        if not name:
            return
        if name.lower() in (n.lower() for n in self.names) or len(self.tab.areas) >= MAX_AREAS:
            messagebox.showinfo("Detector areas", "That name is taken, or there are too many areas.", parent=self)
            return
        self._pick(name, None)                               # nothing is created unless a region is confirmed

    def draw(self):
        name = self._chosen()
        if name == DEFAULT_AREA:
            def chosen(rel, key):
                self.tab._area_chosen(rel, key)
                if self.winfo_exists():
                    self.fill()
            AreaPicker(self.tab, self.tab.app, CAP_MODES[self.tab.cap_var.get()], self.tab.region, chosen)
        elif name:
            self._pick(name, self.tab.areas[name])

    def _pick(self, name, current):
        new = name not in self.tab.areas

        def chosen(rel, key):
            if new or name in self.tab.areas:                # not one deleted while the picker was open
                self.tab.areas[name] = tuple(rel) if rel else None
                self.tab._areas_changed()
                if self.winfo_exists():
                    self.fill(name)
        AreaPicker(self.tab, self.tab.app, CAP_MODES[self.tab.cap_var.get()], current, chosen, name)

    def delete(self):
        name = self._chosen()
        if not name or name == DEFAULT_AREA:
            return
        if messagebox.askyesno("Detector areas", f"Delete '{name}'? Instances using it go back to {DEFAULT_AREA}.",
                               parent=self):
            del self.tab.areas[name]
            for rule in self.tab.assign.values():
                if rule.get("area") == name:
                    rule.pop("area")
            self.tab._areas_changed()
            self.fill()


class AssignDialog(tk.Toplevel):
    """Give instances their own read area and event sets."""

    def __init__(self, tab):
        super().__init__(tab)
        self.tab = tab
        self.title("Assign areas and sets to instances")
        self.transient(tab.winfo_toplevel())
        self.after_idle(self.grab_set)                       # modal, so areas and sets can't change underneath it
        running = {instance_key(pid, label) for pid, label in tab.app.list_instances()}
        self.running = running
        self.keys = list(dict.fromkeys(sorted(running) + sorted(tab.assign)))
        ttk.Label(self, text="1. Pick one or more instances").pack(anchor="w", padx=8, pady=(8, 0))
        self.box = tk.Listbox(self, height=8, width=80, selectmode="extended", exportselection=False)
        self.box.pack(padx=8, pady=4)
        self.box.bind("<<ListboxSelect>>", self._show)
        ttk.Label(self, text="2. Area they read").pack(anchor="w", padx=8)
        self.area_var = tk.StringVar(value=DEFAULT_AREA)
        ttk.Combobox(self, textvariable=self.area_var, values=[DEFAULT_AREA] + list(tab.areas), state="readonly",
                     width=30).pack(anchor="w", padx=8, pady=4)
        ttk.Label(self, text="3. Event sets they watch").pack(anchor="w", padx=8)
        self.all_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(self, text="All watched sets", variable=self.all_var).pack(anchor="w", padx=8)
        self.set_vars = {}
        grid = ttk.Frame(self)
        grid.pack(fill="x", padx=24)
        for i, item in enumerate(tab.sets):
            var = self.set_vars[item["name"]] = tk.BooleanVar()
            ttk.Checkbutton(grid, text=item["name"] + ("" if item["on"] else " (not watched)"), variable=var,
                            command=lambda: self.all_var.set(False)).grid(row=i // 3, column=i % 3, sticky="w", padx=4)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=8, pady=8)
        ttk.Button(bar, text="Apply to selected", command=self.apply).pack(side="left")
        ttk.Button(bar, text="Close", command=self.destroy).pack(side="right")
        self.fill()

    def fill(self, selected=()):
        self.box.delete(0, "end")
        for i, key in enumerate(self.keys):
            rule = self.tab.assign.get(key, {})
            sets = rule.get("sets")
            desc = self.tab.app.describe(key)
            self.box.insert("end", key + (f" ({desc})" if desc else "")
                            + ("" if key in self.running else " - not running")
                            + f"   |   area: {rule.get('area', DEFAULT_AREA)}   |   sets: "
                            + ("all" if sets is None else ", ".join(sets) or "none"))
            if i in selected:
                self.box.selection_set(i)

    def _show(self, _event=None):
        picked = self.box.curselection()
        if not picked:
            return
        rule = self.tab.assign.get(self.keys[picked[0]], {})
        self.area_var.set(rule.get("area", DEFAULT_AREA))
        sets = rule.get("sets")
        self.all_var.set(sets is None)
        for name, var in self.set_vars.items():
            var.set(sets is not None and name in sets)

    def apply(self):
        picked = self.box.curselection()
        if not picked:
            messagebox.showinfo("Assign", "Pick at least one instance first.", parent=self)
            return
        rule = {}
        if self.area_var.get() != DEFAULT_AREA:
            rule["area"] = self.area_var.get()
        if not self.all_var.get():
            rule["sets"] = [n for n, v in self.set_vars.items() if v.get()]
        for i in picked:
            if rule:
                self.tab.assign[self.keys[i]] = dict(rule)
            else:
                self.tab.assign.pop(self.keys[i], None)
        self.tab._areas_changed()
        self.fill(picked)


# ---------------------------------------------------------------- the tab
class EventTab(ttk.Frame):
    def __init__(self, parent, app, data_dir):
        super().__init__(parent)
        self.app = app
        self.dir = os.path.join(data_dir, "event_detector")
        os.makedirs(self.dir, exist_ok=True)
        self.role_path = os.path.join(self.dir, "role_id.txt")
        self.shot_dir = os.path.join(self.dir, "shots")
        os.makedirs(self.shot_dir, exist_ok=True)
        self.dead = False
        self.stop = threading.Event()
        self.thread = None
        self._save_job = None
        self._ocr_released = False
        self.cur_row = None
        self.enabled = {}                                    # record id -> switched on (read by the watch thread)
        self.ocr = ocr_acquire()
        if not DEPS_OK:
            ttk.Label(self, padding=16, justify="left", text=(
                "Missing packages: " + DEPS_ERR + "\n\nInstall them, then restart:\n"
                "    python -m pip install opencv-python numpy pillow rapidocr-onnxruntime")).pack(anchor="w")
            return
        data = app.cfg.get("event_detector")
        if data is None:                                     # first run: carry over the earlier version's records
            data = migrate_old(app.cfg.get("events") or {})
        self.custom_cols = list(data.get("custom", []))
        self.sets, self.cur_set = clean_sets(data.get("sets"), data.get("set"))
        self.old_ocr_check = bool(data.get("fallback", False))
        saved = data.get("rows") or [{}]
        self.rows = [self._new_row(r, r.get("set") or self.sets[0]["name"]) for r in saved]
        shared = app.cfg.get("event_area")                   # set from the disconnect detector's capture, or here
        area = shared if shared is not None else {"region": data.get("region"), "key": data.get("area_key")}
        self.region = tuple(area["region"]) if area.get("region") else None
        self.area_key = area.get("key")
        self.bf_keys = list(data.get("bf_keys", []))
        self.areas = {str(a["name"]): tuple(a["region"]) if a.get("region") else None
                      for a in data.get("areas", []) if a.get("name") and a["name"] != DEFAULT_AREA}
        self.assign = {k: dict(v) for k, v in data.get("assign", {}).items()}
        self.sender_var = tk.StringVar(value=data.get("sender", DEFAULT_SENDER))
        self._build(data)
        self._render_grid()
        self._load_role_file()
        self._update_area_label()
        self.hk = HotkeyListener(lambda _hid: self.after(0, self._toggle_watch), self.log)
        self.hk.start(self._hotkey_specs())

    # ---- records
    def _new_row(self, data=None, set_name=None):
        data = data or {}
        names = [s["name"] for s in self.sets]
        row = {"set": set_name if set_name in names else self.cur_set,
               "name": tk.StringVar(value=data.get("name", "")),
               "custom": [tk.StringVar(value=v) for v in data.get("custom", [])],
               "role": tk.StringVar(value=data.get("role", "")),
               "kw": tk.StringVar(value=data.get("kw", "")),
               "use_shot": tk.BooleanVar(value=bool(data.get("use_shot"))),
               "on": tk.BooleanVar(value=bool(data.get("on", True))), "rid": uuid.uuid4().hex[:8],
               "shot": data.get("shot"), "shot_ref_w": data.get("shot_ref_w", 0),
               "shot_ref_h": data.get("shot_ref_h", 0), "shot_fit": valid_fit(data.get("shot_fit")),
               "ocr_check": tk.BooleanVar(value=bool(data.get("ocr_check", bool(data) and self.old_ocr_check))),
               "hook": tk.StringVar(value=data.get("hook") or "Default"),
               "hook_roles": tk.StringVar(value=data.get("hook_roles", ""))}   # JSON: webhook name -> role IDs
        self._update_enabled(row)
        row["on"].trace_add("write", lambda *_a, rw=row: self._update_enabled(rw))
        while len(row["custom"]) < len(self.custom_cols):
            row["custom"].append(tk.StringVar())
        row["custom"] = row["custom"][:len(self.custom_cols)]
        for v in [row["name"], row["role"], row["kw"], row["use_shot"], row["on"], row["ocr_check"], row["hook"], row["hook_roles"]] + row["custom"]:
            v.trace_add("write", self._dirty)
        return row

    @staticmethod
    def _row_has_data(row):
        return any(v.get().strip() for v in [row["name"], row["role"], row["kw"]] + row["custom"])

    # ---- sets of records
    def _set_on(self, name):
        return next((s["on"] for s in self.sets if s["name"] == name), True)

    def _update_enabled(self, row):
        """A record is watched when its own box and its set are both on. The watch thread reads this."""
        self.enabled[row["rid"]] = bool(row["on"].get()) and self._set_on(row["set"])

    def _visible(self):
        return [r for r in self.rows if r["set"] == self.cur_set]

    def show_set(self, name):
        self.cur_set, self.cur_row = name, None
        self._render_grid()
        self._dirty()

    def _free_set_name(self, title, initial):
        name = (simpledialog.askstring(title, "Name for the set (for example the game it's for):",
                                       initialvalue=initial, parent=self) or "").strip()[:40]
        if not name or name == initial and title == "Rename set":
            return None
        if name in (s["name"] for s in self.sets):
            messagebox.showinfo("Event detector", f"There is already a set called '{name}'.")
            return None
        return name

    def new_set(self):
        if len(self.sets) >= MAX_SETS:
            messagebox.showinfo("Event detector", f"You can have up to {MAX_SETS} sets.")
            return
        n = len(self.sets) + 1
        while f"Set {n}" in (s["name"] for s in self.sets):
            n += 1
        name = self._free_set_name("New set", f"Set {n}")
        if name:
            self.sets.append({"name": name, "on": True})
            self.cur_set = name
            self.rows.append(self._new_row())
            self.show_set(name)

    def rename_set(self):
        old = self.cur_set
        name = self._free_set_name("Rename set", old)
        if not name:
            return
        for s in self.sets:
            if s["name"] == old:
                s["name"] = name
        for row in self.rows:
            if row["set"] == old:
                row["set"] = name
        for rule in self.assign.values():
            if "sets" in rule:
                rule["sets"] = [name if n == old else n for n in rule["sets"]]
        self.show_set(name)

    def delete_set(self):
        if len(self.sets) == 1:
            messagebox.showinfo("Event detector", "This is your only set, so it can't be deleted. You can rename it.")
            return
        gone = self._visible()
        count = sum(self._row_has_data(r) or bool(r.get("shot")) for r in gone)
        if count and not messagebox.askyesno(
                "Event detector", f"Delete the set '{self.cur_set}' and its {count} record(s) and screenshots?"):
            return
        for row in gone:
            self.rows.remove(row)
            self.enabled.pop(row["rid"], None)
            self._drop_shot(row)
        for rule in self.assign.values():            # an empty list stays empty: never silently "all sets"
            if "sets" in rule:
                rule["sets"] = [n for n in rule["sets"] if n != self.cur_set]
        self.sets = [s for s in self.sets if s["name"] != self.cur_set]
        self.show_set(self.sets[0]["name"])

    def toggle_set(self):
        for s in self.sets:
            if s["name"] == self.cur_set:
                s["on"] = bool(self.set_on_var.get())
        for row in self._visible():
            self._update_enabled(row)
        self._render_sets()
        self._dirty()

    def _render_sets(self):
        for w in self.set_bar.winfo_children():
            w.destroy()
        for i, s in enumerate(self.sets):
            ttk.Button(self.set_bar, text=("\u25cf " if s["on"] else "\u25cb ") + s["name"],
                       style="Accent.TButton" if s["name"] == self.cur_set else "TButton",
                       command=lambda n=s["name"]: self.show_set(n)).grid(row=i // 5, column=i % 5, padx=(0, 4),
                                                                           pady=2, sticky="w")
        self.set_on_var.set(self._set_on(self.cur_set))

    def add_row(self):
        row = self._new_row()
        self.rows.append(row)
        self.cur_row = row
        self._render_grid()
        self._dirty()

    def remove_row(self):
        """Removes the record you last clicked in (or the last one)."""
        shown = self._visible()
        row = self.cur_row if self.cur_row in shown else (shown[-1] if shown else None)
        if row is None:
            messagebox.showinfo("Event detector", "There are no records to remove.")
            return
        name = row["name"].get().strip() or "this record"
        if self._row_has_data(row) and not messagebox.askyesno("Event detector", f"Remove '{name}'?"):
            return
        self.rows.remove(row)
        self.enabled.pop(row["rid"], None)
        self._drop_shot(row)
        self.cur_row = None
        self._render_grid()
        self._dirty()

    def add_col(self):
        name = (simpledialog.askstring("Add column", "Name for the new column (for example Zone, Level, Notes):",
                                       parent=self) or "").strip()
        if not name:
            return
        if name.lower() in (c.lower() for c in self.custom_cols):
            messagebox.showinfo("Event detector", f"There is already a column called '{name}'.")
            return
        self.custom_cols.append(name)
        for row in self.rows:
            v = tk.StringVar()
            v.trace_add("write", self._dirty)
            row["custom"].append(v)
        self._render_grid()
        self._dirty()

    def remove_col(self):
        if not self.custom_cols:
            messagebox.showinfo("Event detector", "There are no custom columns to remove.")
            return
        name = simpledialog.askstring("Remove column", "Name of the custom column to remove:",
                                      initialvalue=self.custom_cols[-1], parent=self)
        if name is None:
            return
        matches = [i for i, c in enumerate(self.custom_cols) if c.lower() == name.strip().lower()]
        if not matches:
            messagebox.showinfo("Event detector", f"There is no custom column called '{name.strip()}'.")
            return
        i = matches[-1]
        if any(r["custom"][i].get().strip() for r in self.rows) and not messagebox.askyesno(
                "Event detector", f"Remove the column '{self.custom_cols[i]}' and everything typed in it?"):
            return
        self.custom_cols.pop(i)
        for row in self.rows:
            row["custom"].pop(i)
        self._render_grid()
        self._dirty()

    # ---- layout
    def _build(self, data):
        url = ""
        if self.app.cfg.get("event_webhook"):
            try:
                url = self.app.unprotect_text(self.app.cfg["event_webhook"])
            except Exception:
                url = ""
        self.url_var = tk.StringVar(value=url)
        self.hooks = {}                                  # extra webhooks: name -> link (stored encrypted)
        for name, secret in self.app.cfg.get("event_webhooks", {}).items():
            try:
                self.hooks[name] = self.app.unprotect_text(secret)
            except Exception:
                self.hooks[name] = ""                    # saved on another Windows account: add it again
        self.show_var = tk.BooleanVar(value=False)
        self.int_var = tk.StringVar(value=data.get("interval", "10"))
        self.cd_var = tk.StringVar(value=data.get("cooldown", "120"))
        self.share_var = tk.BooleanVar(value=data.get("share", False))
        self.gone_var = tk.BooleanVar(value=data.get("need_gone", True))
        self.only_var = tk.BooleanVar(value=data.get("only_snapped", False))
        self.cap_var = tk.StringVar(value=data.get("cap", next(iter(CAP_MODES))))
        if self.cap_var.get() not in CAP_MODES:
            self.cap_var.set(next(iter(CAP_MODES)))
        self.hk_var = tk.StringVar(value=self.app.cfg.get("hotkeys", {}).get(   # changed on the Hotkeys page
            "event", data.get("hotkey", "F3")))
        self.desc_var = tk.BooleanVar(value=data.get("use_desc", False))
        self.match_var = tk.StringVar(value=data.get("match", "0.85"))
        self.clean_var = tk.BooleanVar(value=data.get("clean_bg", False))
        self.color_var = tk.BooleanVar(value=data.get("color_match", False))
        self.note_var = tk.StringVar(value=data.get("note", NOTE_MODES[0]))
        if self.note_var.get() not in NOTE_MODES:
            self.note_var.set(NOTE_MODES[0])
        self.bf_var = tk.BooleanVar(value=data.get("bf_on", False))
        self.bf_int_var = tk.StringVar(value=data.get("bf_every", "60"))
        self.bf_hover_var = tk.StringVar(value=data.get("bf_hover", "1.5"))
        self.bf_sync_var = tk.BooleanVar(value=data.get("bf_sync", False))
        self.bf_sway_var = tk.StringVar(value=data.get("bf_sway", "20"))
        self.bf_action_var = tk.StringVar(value=data.get("bf_action", "Sway mouse"))

        self.typo_var = tk.BooleanVar(value=data.get("typos", True))
        self.floor_var = tk.StringVar(value=data.get("fallback_min", "0.70"))
        self._confirmed, self._tmpl_words = {}, {}
        self.near_var = tk.BooleanVar(value=data.get("near_sizes", True))
        self.afk_pause_var = tk.BooleanVar(value=data.get("afk_pause", False))
        self.afk_pause = self.afk_pause_var.get()      # plain copy: the watch thread must not touch Tk
        self.afk_pause_var.trace_add("write", lambda *_: setattr(self, "afk_pause", self.afk_pause_var.get()))

        side, main = ui.page(self)

        box = ui.card(main, "1. Connect Discord", "Paste the webhook link of the channel that should get the message.")
        self.url_entry = side.wide_entry(box, "Webhook URL", self.url_var, show="\u2022")
        ttk.Checkbutton(box, text="Show the link", variable=self.show_var, style="Side.TCheckbutton",
                        command=lambda: self.url_entry.config(show="" if self.show_var.get() else "\u2022")
                        ).pack(anchor="w")
        side.wide_entry(box, "Sender name (blank = default)", self.sender_var)
        ui.toolbar(box, ("Test webhook", self.test_webhook))
        ttk.Label(box, text="More webhooks (pick one per record under 'Send to'):",
                  style="Side.TLabel").pack(anchor="w", pady=(6, 0))
        self.hook_pick = tk.StringVar()
        self.hook_combo = ttk.Combobox(box, textvariable=self.hook_pick, values=list(self.hooks), state="readonly")
        self.hook_combo.pack(fill="x", pady=2)
        ui.toolbar(box, ("Add / change...", self.add_hook), ("Test", self.test_hook), ("Remove", self.remove_hook))

        box = ui.card(main, "2. What should it watch for?",
                      "Keyword: | means or, & means both words. Role ID is who gets pinged.")
        self.set_bar = ttk.Frame(box, style="Card.TFrame")
        self.set_bar.pack(fill="x")
        row = ttk.Frame(box, style="Card.TFrame")
        row.pack(fill="x", pady=(2, 6))
        self.set_on_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row, text="Watch this set", variable=self.set_on_var, style="Side.TCheckbutton",
                        command=self.toggle_set).pack(side="left")
        for text, command in (("New set...", self.new_set), ("Rename set...", self.rename_set),
                              ("Delete set", self.delete_set)):
            ttk.Button(row, text=text, command=command).pack(side="left", padx=(8, 0))
        self.grid_box = ScrollFrame(box, height=ui.px(self, 130))
        self.grid_box.pack(fill="x")
        ui.toolbar(box, ("Use a template...", self.choose_record, True), ("Add record", self.add_row),
                   ("Remove record", self.remove_row))
        ui.toolbar(box, ("Import...", self.import_events), ("Export...", self.export_events))
        ui.toolbar(box, ("Match text size to chat...", self.match_all_sizes), ("Undo size match", self.undo_sizes))

        box = ui.card(main, "3. Areas and instances (optional)",
                      "Unassigned instances use the Default area and every watched set. Changes apply at the next Start.")
        ui.toolbar(box, ("Areas...", lambda: AreaManager(self)), ("Assign to instances...", lambda: AssignDialog(self)))

        box = ui.card(main, "4. Start watching", "Scan once shows what it reads, without pinging anyone.")
        ui.toolbar(box, ("Start watching", self.start_watch, True), ("Stop", self.stop_watch),
                   ("Scan once (no pings)", self.scan_once))
        self.log_box = tk.Text(box, height=6, state="disabled", wrap="word", relief="flat", bg=ui.BG)
        self.log_box.pack(fill="x", pady=(8, 0))

        box = side.section("Basics")
        ui.quick_setup(side, box, self.app, "alert_timing", TIMING_PRESETS,
                       lambda v: (self.int_var.set(v[0]), self.cd_var.set(v[1])),
                       lambda: (self.int_var.get(), self.cd_var.get()))
        side.entry(box, "Check every (s)", self.int_var, 6)
        side.entry(box, "Same event counts again after (s)", self.cd_var, 6)
        side.button(box, "Set area...", self.set_area)
        self.area_lbl = side.label(box, muted=True)

        box = side.section("Role names", opened=False)
        side.label(box, "One per line:  Name = role ID", muted=True)
        self.role_text = tk.Text(box, height=6, width=10, wrap="none")
        self.role_text.pack(fill="x", pady=2)
        self.role_text.bind("<KeyRelease>", self._dirty)
        side.buttons(box, ("Open file", self.open_role_file), ("Reload", self._load_role_file))

        box = side.section("Fine tuning", opened=False)
        side.check(box, "One cooldown for all games", self.share_var)
        side.check(box, "Text must disappear first", self.gone_var)
        side.check(box, "Only scan the snapped instance", self.only_var)
        side.combo(box, "Capture mode", self.cap_var, CAP_MODES)
        side.entry(box, "Screenshot match value", self.match_var, 6)
        side.check(box, "Allow small size differences", self.near_var)
        side.check(box, "Tolerate keyword typos", self.typo_var)
        side.entry(box, "Lowest score to OCR check", self.floor_var, 6)
        side.combo(box, "Note on a retried ping", self.note_var, NOTE_MODES)

        box = side.section("Extra columns", opened=False)
        side.buttons(box, ("Add column", self.add_col), ("Remove column", self.remove_col))
        side.check(box, "First column = game's note", self.desc_var, command=self._render_grid)
        side.check(box, "Ignore chat background (light text)", self.clean_var)
        side.check(box, "Match by text color", self.color_var)

        box = side.section("Anti-AFK", opened=False)
        side.check(box, "Pause during Anti-AFK rounds", self.afk_pause_var)

        box = side.section("Brief focus", opened=False)
        side.label(box, "Briefly brings games forward so chat keeps loading.", muted=True)
        side.check(box, "Use brief focus", self.bf_var)
        side.entry(box, "Every (s)", self.bf_int_var, 6)
        side.check(box, "Scan only while hovering (one delay)", self.bf_sync_var)
        side.entry(box, "Hover for (s)", self.bf_hover_var, 6)
        side.combo(box, "While hovering", self.bf_action_var, ("Sway mouse", "Click", "Both"))
        side.entry(box, "Sway left/right (px, 0 = off)", self.bf_sway_var, 6)
        side.button(box, "Choose instances...", self.choose_focus_instances)
        side.button(box, "Test now", self.test_brief_focus)
        self.bf_lbl = side.label(box, muted=True)
        self._update_bf_label()

        for v in (self.url_var, self.int_var, self.cd_var, self.share_var, self.gone_var, self.only_var,
                  self.cap_var, self.hk_var, self.desc_var, self.match_var, self.clean_var, self.color_var, self.note_var, self.bf_var,
                  self.bf_int_var, self.bf_hover_var, self.bf_sway_var, self.bf_action_var, self.bf_sync_var,
                  self.afk_pause_var, self.sender_var, self.near_var,
                  self.floor_var, self.typo_var):
            v.trace_add("write", self._dirty)

    def choose_record(self):
        ui.gallery_popup(self, "Alert templates", [
            {"key": k, "title": r[0], "text": r[1], "icon": "Words",
             "png": samples.png_bytes(r[3]) if r[3] else None} for k, r in RECORDS.items()],
            "Add this one", self.use_record, "Change the words to what your game shows. Picture templates are "
                                             "drawings: replace them with a real screenshot.")

    def use_record(self, record_id):
        name, _desc, kw, picture = RECORDS[record_id]
        shown = self._visible()
        if len(shown) == 1 and not self._row_has_data(shown[0]) and not shown[0].get("shot"):
            row = shown[0]                                   # fill the untouched first record
        else:
            row = self._new_row()
            self.rows.append(row)
        row["name"].set(name)
        row["kw"].set(kw)
        if picture:
            fname = f"shot_{uuid.uuid4().hex[:10]}.png"
            samples.save(picture, os.path.join(self.shot_dir, fname))
            row["shot"], row["shot_ref_w"] = fname, 0        # size unknown: the scan tries several
            row["shot_ref_h"], row["shot_fit"] = 0, None
            row["use_shot"].set(True)
        self.cur_row = row
        self._render_grid()
        self._dirty()
        self.log(f"Added the record '{name}' - fill in its Role ID.")

    # ---- match every screenshot to the chat text size
    def match_all_sizes(self):
        pictures, rows = {}, {}
        for row in self._visible():
            if not row.get("shot"):
                continue
            img = cv2.imdecode(np.fromfile(os.path.join(self.shot_dir, row["shot"]), np.uint8), cv2.IMREAD_COLOR)
            if img is not None:
                name = f"{len(rows) + 1}. {row['name'].get().strip() or '(no name)'}"
                pictures[name], rows[name] = img, row
        if not pictures:
            messagebox.showinfo("Match text size", "No record has a screenshot yet.")
            return

        def done(base, s, ref):
            fit = valid_fit([s, ref[0]])
            if not fit:
                messagebox.showinfo("Match text size", f"A {s:.2f}x change can't be used.")
                return
            self._choose_fits([(row, name, fit) for name, row in rows.items()], base)

        pick_scale(self, self.app, CAP_MODES[self.cap_var.get()], self.region, pictures, done)

    def _choose_fits(self, found, base):
        """One scale was measured on the base; the user ticks which other screenshots were taken at its size."""
        win = tk.Toplevel(self)
        win.title("Match text size to chat")
        win.transient(self.winfo_toplevel())
        ttk.Label(win, justify="left", wraplength=420, text=(
            "Only the base is ticked. Also tick other CHAT screenshots that were taken at the same size as it. "
            "Leave banners, pop-ups and icons unticked.")).pack(anchor="w", padx=10, pady=10)
        picks = []
        for row, name, fit in found:
            var = tk.BooleanVar(value=name == base)
            ttk.Checkbutton(win, text=f"{name}  (resize x{fit[0]:.2f})", variable=var).pack(anchor="w", padx=14)
            picks.append((row, fit, var))

        def apply():
            self._apply_fits([(row, fit) for row, fit, var in picks if var.get()])
            win.destroy()

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=10)
        ttk.Button(bar, text="Apply", command=apply).pack(side="left")
        ttk.Button(bar, text="Cancel", command=win.destroy).pack(side="left", padx=6)

    def _apply_fits(self, fits):
        for row, fit in fits:
            row["shot_fit"] = fit                  # the saved picture itself is never changed
        if fits:
            self._render_grid()
            self._dirty()
            self.log(f"Matched {len(fits)} screenshot(s) to the chat text size. Use 'Scan once' while an event "
                     "is showing to check the score.")

    def undo_sizes(self):
        done = [r for r in self._visible() if r.get("shot_fit")]
        for row in done:
            row["shot_fit"] = None
        self._render_grid()
        self._dirty()
        self.log(f"Removed the size match from {len(done)} screenshot(s)." if done else "No size match to undo.")

    # ---- import / export
    def export_events(self):
        self._save()
        rows = [r for r in self.app.cfg["event_detector"]["rows"]
                if r["name"] or r["kw"] or r["role"] or r["shot"] or any(r["custom"])]
        if len(self.sets) > 1:
            only = messagebox.askyesnocancel("Export events", f"Export only the set '{self.cur_set}'?\n\n"
                                                              "Yes = just this set.  No = every set.")
            if only is None:
                return
            if only:
                rows = [r for r in rows if r["set"] == self.cur_set]
        if not rows:
            messagebox.showinfo("Export events", "There are no events to export yet.")
            return
        path = filedialog.asksaveasfilename(parent=self, title="Export events", defaultextension=".zip",
                                            initialfile="my_events.zip", filetypes=[("Event export", "*.zip")])
        if not path:
            return
        var = getattr(self.app, "size_var", None)
        launch_size = var.get() if var is not None else self.app.cfg.get("window_size", "")
        try:
            shots = export_bundle(path, list(self.custom_cols), rows, self.role_text.get("1.0", "end-1c"),
                                  self.shot_dir, launch_size, self.region)
        except OSError as e:
            messagebox.showerror("Export events", f"Couldn't save the file: {e}")
            return
        self.log(f"Exported {len(rows)} event(s) and {shots} screenshot(s). Your webhook link is not in the file.")

    def import_events(self):
        path = filedialog.askopenfilename(parent=self, title="Import events",
                                          filetypes=[("Event export", "*.zip"), ("All files", "*.*")])
        if not path:
            return
        try:
            custom, rows, role_text, sizes, area = read_bundle(path)
        except ValueError as e:
            messagebox.showerror("Import events", f"Couldn't import that file: {e}.")
            return
        preview = sizes if len(sizes) <= 1200 else sizes[:1200] + "\n..."
        if not messagebox.askyesno("Import events", f"Add {len(rows)} event(s) to yours? Only import files from "
                                   f"people you trust: imported events can ping roles.\n\n{preview}"):
            return
        added = self._add_imported(custom, rows, role_text)
        if area and list(self.region or []) != area:
            if not self.region or messagebox.askyesno(
                    "Import events", f"The file has its own detection area ({area_text(area)}).\n\n"
                                     f"Yours is {area_text(self.region)}. Replace yours with the one in the file?"):
                self.app.set_event_area(area, None)        # also tells the disconnect detector's picture view
                self.log(f"Detection area set from the file: {area_text(area)}.")
        self.log(f"Imported {added} event(s)" + (f", skipped {len(rows) - added} you already had." if added < len(rows)
                                                 else "."))

    def _add_imported(self, custom, rows, role_text):
        """Adds to what is already there; nothing of the user's own is replaced. -> records added"""
        have = [c.lower() for c in self.custom_cols]
        for name in custom:
            if name.lower() not in have:
                have.append(name.lower())
                self.custom_cols.append(name)
                for row in self.rows:
                    v = tk.StringVar()
                    v.trace_add("write", self._dirty)
                    row["custom"].append(v)

        def png_of(row):
            try:
                with open(os.path.join(self.shot_dir, row["shot"]), "rb") as f:
                    return f.read()
            except (OSError, TypeError):
                return None

        known = {(r["set"], r["name"].get(), r["role"].get(), r["kw"].get(), png_of(r)) for r in self.rows}
        added = 0
        for data in rows:
            png = data.pop("png")
            if png and cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR) is None:
                png = None
            target = data.pop("set", "") or self.cur_set            # older files have no sets
            if target not in (s["name"] for s in self.sets):
                if len(self.sets) >= MAX_SETS:
                    target = self.cur_set
                else:
                    self.sets.append({"name": target, "on": True})
            key = (target, data["name"], data["role"], data["kw"], png)
            if key in known:
                continue
            known.add(key)
            values = {c.lower(): v for c, v in zip(custom, data["custom"])}
            data["custom"] = [values.get(c.lower(), "") for c in self.custom_cols]
            if png:
                data["shot"] = f"shot_{uuid.uuid4().hex[:10]}.png"
                with open(os.path.join(self.shot_dir, data["shot"]), "wb") as f:
                    f.write(png)
            for row in [r for r in self.rows if r["set"] == target]:  # drop that set's untouched empty record
                if not self._row_has_data(row) and not row.get("shot"):
                    self.rows.remove(row)
                    self.enabled.pop(row["rid"], None)
            self.rows.append(self._new_row(data, target))
            added += 1
        if not self.rows:
            self.rows.append(self._new_row())
        mine = self.role_text.get("1.0", "end-1c")
        names = {line.split("=")[0].strip().lower() for line in mine.splitlines()
                 if "=" in line and not line.lstrip().startswith("#")}
        new_roles = [line.strip() for line in role_text.splitlines()
                     if "=" in line and not line.lstrip().startswith("#")
                     and line.split("=")[0].strip().lower() not in names]
        if new_roles:
            self.role_text.insert("end", ("\n" if mine and not mine.endswith("\n") else "") + "\n".join(new_roles) + "\n")
        self.cur_row = None
        self._render_grid()
        self._dirty()
        return added

    def _render_grid(self):
        self._render_sets()
        inner = self.grid_box.inner
        for w in inner.winfo_children():
            w.destroy()
        n = len(self.custom_cols)
        heads = ["On", "Event Name"] + self.custom_cols + ["Role ID", "Keyword", "Match by screenshot", "Send to", ""]
        for c, h in enumerate(heads):
            ttk.Label(inner, text=h, font=("TkDefaultFont", 9, "bold")).grid(row=0, column=c, padx=2, sticky="w")

        def entry(row, var, r, c, width):
            e = ttk.Entry(inner, textvariable=var, width=width)
            e.grid(row=r, column=c, padx=2, pady=1)
            e.bind("<FocusIn>", lambda ev, rw=row: setattr(self, "cur_row", rw))
            return e

        for r, row in enumerate(self._visible(), start=1):
            ttk.Checkbutton(inner, variable=row["on"]).grid(row=r, column=0, padx=(4, 2))
            entry(row, row["name"], r, 1, 14)
            for i, v in enumerate(row["custom"]):
                e = entry(row, v, r, 2 + i, 14)
                if i == 0 and self.desc_var.get():           # filled from the instance description instead
                    e.config(state="disabled")
            entry(row, row["role"], r, 2 + n, 18)
            kw_entry = entry(row, row["kw"], r, 3 + n, 20)
            if row["use_shot"].get():                        # this record matches by screenshot, not keywords
                kw_entry.config(state="disabled")
            shot = ttk.Frame(inner)
            shot.grid(row=r, column=4 + n, padx=2)
            ttk.Checkbutton(shot, text="Use", variable=row["use_shot"], command=self._render_grid).pack(side="left")
            label = "Screenshot set - change..." if row.get("shot") else "Set screenshot..."
            if row.get("shot") and row.get("shot_ref_w") and row.get("shot_ref_h"):
                label = f"{row['shot_ref_w']}x{row['shot_ref_h']} - change..."
            ttk.Button(shot, text=label,
                       command=lambda rw=row: self.set_shot(rw)).pack(side="left", padx=2)
            if row.get("shot"):
                ttk.Button(shot, text="Crop", width=5,
                           command=lambda rw=row: self.crop_shot(rw)).pack(side="left")
            check = ttk.Checkbutton(shot, text="OCR check", variable=row["ocr_check"])
            check.pack(side="left", padx=(6, 0))
            if not row["use_shot"].get():                    # only screenshot matches have a score to double-check
                check.state(["disabled"])
            self._hook_menu(inner, row).grid(row=r, column=5 + n, padx=2)
            ttk.Button(inner, text="\u2715", width=3,
                       command=lambda rw=row: self._remove_this(rw)).grid(row=r, column=6 + n, padx=2)

    def _hook_menu(self, parent, row):
        """A drop-down of tick boxes: every webhook this record posts to (stored as 'a|b')."""
        button = ttk.Menubutton(parent, width=14)
        menu = tk.Menu(button, tearoff=False)
        button["menu"] = menu
        chosen = row["hook"].get().split("|")
        names = ["Default"] + list(self.hooks)
        names += [c for c in chosen if c not in names]           # imported names you haven't added yet
        button.ticks = {name: tk.BooleanVar(value=name in chosen) for name in names}

        def label():
            picked = row["hook"].get().split("|")
            button.config(text=picked[0][:12] + (f" +{len(picked) - 1}" if len(picked) > 1 else ""))

        def changed():
            picked = [name for name, var in button.ticks.items() if var.get()] or ["Default"]
            button.ticks["Default"].set("Default" in picked)     # nothing ticked means Default
            row["hook"].set("|".join(picked))
            label()
        for name in names:
            menu.add_checkbutton(label=name, variable=button.ticks[name], command=changed)
        menu.add_separator()
        menu.add_command(label="Role IDs per webhook...", command=lambda: self.edit_hook_roles(row))
        label()
        return button

    @staticmethod
    def _hook_roles(row):
        try:
            data = json.loads(row["hook_roles"].get() or "{}")
            return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def edit_hook_roles(self, row):
        """Who gets pinged on each ticked webhook. A blank box uses the record's Role ID column."""
        win = tk.Toplevel(self)
        win.title(f"Role IDs - {row['name'].get() or 'record'}")
        win.transient(self.winfo_toplevel())
        ttk.Label(win, text="Blank = use the record's Role ID column.").grid(row=0, column=0, columnspan=2,
                                                                            padx=8, pady=6, sticky="w")
        saved, boxes = self._hook_roles(row), {}
        for r, name in enumerate(row["hook"].get().split("|"), start=1):
            boxes[name] = tk.StringVar(value=saved.get(name, ""))
            ttk.Label(win, text=name).grid(row=r, column=0, padx=8, sticky="w")
            ttk.Entry(win, textvariable=boxes[name], width=34).grid(row=r, column=1, padx=8, pady=2)

        def save():
            saved.update({name: var.get().strip() for name, var in boxes.items()})
            row["hook_roles"].set(json.dumps({k: v for k, v in saved.items() if v}))
            win.destroy()
            if self.thread and self.thread.is_alive():
                self.log("Stop and start watching to use the new role IDs.")
        ttk.Button(win, text="Save", command=save).grid(row=len(boxes) + 1, column=1, padx=8, pady=8, sticky="e")
        win.grab_set()

    def _remove_this(self, row):
        self.cur_row = row
        self.remove_row()

    # ---- saving
    def _dirty(self, *_):
        if self.dead:
            return
        try:
            if self._save_job:
                self.after_cancel(self._save_job)
            self._save_job = self.after(800, self._save)
        except tk.TclError:
            pass

    def _save(self):
        if not DEPS_OK or not hasattr(self, "rows"):
            return
        cfg = self.app.cfg
        cfg["event_detector"] = {
            "custom": list(self.custom_cols),
            "sets": [dict(s) for s in self.sets], "set": self.cur_set,
            "rows": [{"set": r["set"], "name": r["name"].get(), "custom": [v.get() for v in r["custom"]],
                      "role": r["role"].get(), "kw": r["kw"].get(), "use_shot": bool(r["use_shot"].get()),
                      "on": bool(r["on"].get()),
                      "shot": r.get("shot"), "shot_ref_w": r.get("shot_ref_w", 0),
                      "shot_ref_h": r.get("shot_ref_h", 0), "shot_fit": r.get("shot_fit"),
                      "ocr_check": bool(r["ocr_check"].get()),
                      "hook": "" if r["hook"].get() == "Default" else r["hook"].get(),
                      "hook_roles": r["hook_roles"].get()} for r in self.rows],
            "interval": self.int_var.get(), "cooldown": self.cd_var.get(), "share": bool(self.share_var.get()),
            "need_gone": bool(self.gone_var.get()), "only_snapped": bool(self.only_var.get()),
            "cap": self.cap_var.get(), "hotkey": self.hk_var.get(),
            "region": list(self.region) if self.region else None, "area_key": self.area_key,
            "bf_on": bool(self.bf_var.get()), "bf_every": self.bf_int_var.get(), "bf_hover": self.bf_hover_var.get(),
            "bf_sway": self.bf_sway_var.get(),
            "bf_action": self.bf_action_var.get(),
            "bf_sync": bool(self.bf_sync_var.get()),
            "afk_pause": bool(self.afk_pause_var.get()),
            "near_sizes": bool(self.near_var.get()),
            "typos": bool(self.typo_var.get()), "fallback_min": self.floor_var.get(), "sender": self.sender_var.get(), "assign": self.assign,
            "areas": [{"name": n, "region": list(r) if r else None} for n, r in self.areas.items()],
            "bf_keys": list(self.bf_keys), "use_desc": bool(self.desc_var.get()), "match": self.match_var.get(),
            "clean_bg": bool(self.clean_var.get()),
            "color_match": bool(self.color_var.get()),
            "note": self.note_var.get(),
        }
        cfg["event_area"] = {"region": list(self.region) if self.region else None, "key": self.area_key}
        try:
            cfg["event_webhooks"] = {n: self.app.protect_text(u) if u else cfg.get("event_webhooks", {}).get(n, "")
                                     for n, u in self.hooks.items()}
        except Exception:
            pass
        url = self.url_var.get().strip()
        if url:
            try:
                cfg["event_webhook"] = self.app.protect_text(url)
            except Exception:
                pass
        else:
            cfg.pop("event_webhook", None)
        self._write_role_file()
        self.app.save()

    # ---- role_id.txt
    def _load_role_file(self):
        if not os.path.exists(self.role_path):
            with open(self.role_path, "w", encoding="utf-8") as f:
                f.write(ROLE_TEMPLATE)
        with open(self.role_path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        self.role_text.delete("1.0", "end")
        self.role_text.insert("1.0", text)

    def _write_role_file(self):
        try:
            with open(self.role_path, "w", encoding="utf-8") as f:
                f.write(self.role_text.get("1.0", "end-1c"))
        except (OSError, tk.TclError):
            pass

    def open_role_file(self):
        self._write_role_file()
        try:
            os.startfile(self.role_path)
        except OSError as e:
            messagebox.showerror("Event detector", f"Couldn't open the file: {e}")

    # ---- OCR area
    def _areas_changed(self):
        self._dirty()
        if self.thread and self.thread.is_alive():
            self.log("Stop and start watching to use the new areas and assignments.")

    def set_area(self):
        AreaPicker(self, self.app, CAP_MODES[self.cap_var.get()], self.region, self._area_chosen)

    def _area_chosen(self, rel, key):
        self.region = tuple(rel) if rel else None
        self.area_key = key if rel else None
        self._update_area_label()
        self._dirty()

    def apply_area(self, rel, key):
        """Called when the area is set from the disconnect detector's capture."""
        self._area_chosen(rel, key)
        self.log("Read area updated from the disconnect detector's capture.")

    def _update_area_label(self):
        r = self.region
        self.area_lbl.config(text=(
            f"OCR reads {r[0] * 100:.0f}-{r[2] * 100:.0f}% across, {r[1] * 100:.0f}-{r[3] * 100:.0f}% down the window"
            + (f" (set on {self.area_key})." if self.area_key else " (from an imported file).") if r else "OCR reads the whole window (press 'Set area...' to narrow it)."))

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

    def _toggle_watch(self):
        self.bell()
        if self.thread and self.thread.is_alive():
            self.stop_watch()
        else:
            self.start_watch()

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

    # ---- watching
    @staticmethod
    def _num(var, default, low=0.0):
        try:
            return max(low, float(var.get()))
        except ValueError:
            return default

    def _snapshot(self):
        aliases = parse_role_file(self.role_text.get("1.0", "end-1c"))
        events, problems = [], []
        for row in self.rows:
            kw = row["kw"].get().strip()
            on = bool(row["on"].get()) and self._set_on(row["set"])
            if row["use_shot"].get():
                mode, tmpl = "shot", self._load_shot_gray(row)
                ink = None
                if tmpl is not None and self.color_var.get():
                    bgr = cv2.imdecode(np.fromfile(os.path.join(self.shot_dir, row["shot"]), np.uint8), cv2.IMREAD_COLOR)
                    ink = text_color(bgr)                    # None (e.g. dark text): this record stays grayscale
                    if ink:
                        tmpl = text_map(bgr, ink)
                name = row["name"].get().strip() or "screenshot record"
                if tmpl is None:
                    if on:
                        problems.append(f"'{name}': set to match by screenshot but none is saved - skipped")
                    continue
            else:
                mode, tmpl = "kw", None
                if not keyword_groups(kw):
                    continue
                name = row["name"].get().strip() or kw
            roles, users, unknown = resolve_targets(row["role"].get(), aliases)
            if on:
                problems += [f"'{name}': '{u}' isn't a role ID or a name in role_id.txt - not pinged" for u in unknown]
            targets, pings, own = {}, {}, self._hook_roles(row)  # webhook name -> link / (roles, users)
            for hook in row["hook"].get().split("|"):
                if hook != "Default" and hook not in self.hooks:
                    if on:
                        problems.append(f"'{name}': there is no webhook called '{hook}' - using Default")
                    hook = "Default"
                targets[hook] = self.url_var.get().strip() if hook == "Default" else self.hooks[hook]
                if own.get(hook):
                    r_ids, u_ids, bad = resolve_targets(own[hook], aliases)
                    pings[hook] = (r_ids, u_ids)
                    if on:
                        problems += [f"'{name}' ({hook}): '{u}' isn't a role ID or a known name - not pinged"
                                     for u in bad]
            events.append({"targets": targets, "pings": pings, "name": name, "kw": kw, "mode": mode, "tmpl": tmpl, "ink": ink if mode == "shot" else None, "ref_w": row.get("shot_ref_w", 0), "rid": row["rid"],
                           "fit": row.get("shot_fit"), "set": row["set"], "ocr": bool(row["ocr_check"].get()),
                           "roles": roles, "users": users,
                           "custom": [(h, v.get().strip()) for h, v in zip(self.custom_cols, row["custom"])]})
        bf = {"on": bool(self.bf_var.get()), "every": self._num(self.bf_int_var, 60.0, 5.0),
              "hover": self._num(self.bf_hover_var, 1.5, 0.3),
              "sway": 0.0 if self.bf_action_var.get() == "Click" else min(300.0, self._num(self.bf_sway_var, 20.0)),
              "click": self.bf_action_var.get() in ("Click", "Both"),
              "sync": bool(self.bf_sync_var.get()), "keys": list(self.bf_keys)}
        if bf["on"] and not bf["keys"]:
            problems.append("Brief focus is on but no instances are chosen - press 'Choose instances...'")
        use_desc = bool(self.desc_var.get())
        if use_desc and not self.custom_cols:
            problems.append("'First custom column uses the instance's description' is on, but there are no custom "
                            "columns - press 'Add column'")
        return {"areas": dict(self.areas), "assign": {k: dict(v) for k, v in self.assign.items()},
                "sender": clean_sender(self.sender_var.get()), "near": bool(self.near_var.get()), "typos": bool(self.typo_var.get()),
                "fallback": min(0.99, max(0.3, self._num(self.floor_var, 0.7))), "clean": bool(self.clean_var.get()), "events": events, "problems": problems, "bf": bf, "use_desc": use_desc,
                "match": min(0.99, max(0.3, self._num(self.match_var, 0.85))), "url": self.url_var.get().strip(),
                "interval": self._num(self.int_var, 10.0, 3.0), "cooldown": self._num(self.cd_var, 120.0),
                "share": bool(self.share_var.get()), "need_gone": bool(self.gone_var.get()),
                "only_key": self.area_key if self.only_var.get() else None, "area": self.region,
                "cap": CAP_MODES[self.cap_var.get()],
                "note": "reason" if self.note_var.get() == NOTE_MODES[1] else "delay"}

    # ---- screenshots
    def set_shot(self, row):
        ShotPicker(self, self.app, CAP_MODES[self.cap_var.get()], lambda crop, ref: self._shot_saved(row, crop, ref),
                   area=self.region)

    def _shot_saved(self, row, crop, ref):
        fname = f"shot_{uuid.uuid4().hex[:10]}.png"
        ok, buf = cv2.imencode(".png", crop)
        buf.tofile(os.path.join(self.shot_dir, fname))
        self._drop_shot(row)
        row["shot"], row["shot_ref_w"], row["shot_ref_h"] = fname, ref[0], ref[1]
        row["shot_fit"] = None
        row["use_shot"].set(True)
        size = f" (snapped at {ref[0]}x{ref[1]})" if ref[0] and ref[1] else ""
        self.log("Screenshot saved for " + (row["name"].get().strip() or "the record") + size + ".")
        self._render_grid()
        self._dirty()

    def crop_shot(self, row):
        path = os.path.join(self.shot_dir, row["shot"])
        try:
            img = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
        except OSError:
            img = None
        if img is None:
            messagebox.showerror("Crop screenshot", "Couldn't read the saved screenshot.")
            return
        CropPicker(self, img, lambda crop: self._crop_saved(row, crop))

    def _crop_saved(self, row, crop):
        """Only the file name changes: shot_ref_w/h and shot_fit still describe the pixels' scale.
        The uncropped file is left in the folder in case the crop needs to be redone."""
        ok, buf = cv2.imencode(".png", crop)
        if not ok:
            return
        fname = f"shot_{uuid.uuid4().hex[:10]}.png"
        buf.tofile(os.path.join(self.shot_dir, fname))
        old, row["shot"] = row["shot"], fname
        self.log(f"Cropped screenshot to {crop.shape[1]}x{crop.shape[0]}. The uncropped copy is kept as {old}.")
        self._render_grid()
        self._dirty()

    def _drop_shot(self, row):
        if row.get("shot"):
            try:
                os.remove(os.path.join(self.shot_dir, row["shot"]))
            except OSError:
                pass
            row["shot"] = None

    def _load_shot_gray(self, row):
        if not row.get("shot"):
            return None
        return cv2.imdecode(np.fromfile(os.path.join(self.shot_dir, row["shot"]), np.uint8), cv2.IMREAD_GRAYSCALE)

    # ---- brief focus
    def _update_bf_label(self):
        self.bf_lbl.config(text="Brief focus visits: " + (", ".join(self.bf_keys) if self.bf_keys else "no instances chosen")
                           + "  (while watching, at the interval above; it focuses each one, hovers the read area, "
                           "then gives your window back)")

    def choose_focus_instances(self):
        InstancePicker(self, self.app, self.bf_keys, self._focus_instances_chosen)

    def _focus_instances_chosen(self, keys):
        self.bf_keys = list(keys)
        self._update_bf_label()
        self._dirty()

    def _afk_busy(self):
        return self.afk_pause and COORD.afk_round.is_set()

    def _wait_for_afk(self, stop):
        """Hold here until Anti-AFK has finished its round (or the watcher is stopped)."""
        if not self._afk_busy():
            return
        self.log("Paused while Anti-AFK visits the games.")
        while self._afk_busy() and not stop.wait(0.2):
            pass
        if not stop.is_set():
            self.log("Resumed.")

    def _brief_focus(self, pid, snap, stop, frames=None):
        """Focus the instance, hover the middle of the read area for a moment, give focus back. Lowest priority (4)."""
        hwnd = find_hwnd(pid)
        if not hwnd:
            raise RuntimeError("window not found")
        if not COORD.acquire(4, stop):                       # the disconnect detector and both clickers go first
            return False
        try:
            if self._afk_busy():                             # a round began while we waited for the mouse
                return False
            state = focus_begin(hwnd)
            try:
                region = snap["area"] or (0.0, 0.0, 1.0, 1.0)
                w, h = client_size(hwnd)
                x, y = (region[0] + region[2]) / 2 * w, (region[1] + region[3]) / 2 * h
                if not move_in_focus(hwnd, x, y):
                    raise RuntimeError("cursor wouldn't move to the read area")
                # one left click in the middle of the read area, if asked for
                if (snap["bf"].get("click") and not (stop.is_set() or COORD.should_yield(4) or self._afk_busy()
                                                     or abort_pressed())
                        and not click_in_focus(hwnd, x, y)):
                    self.log(f"[{pid}] brief focus: couldn't click the read area")
                # sway around the middle so the game keeps seeing the mouse move; never leaves the read area
                sway = min(snap["bf"].get("sway", 0), max(0.0, (region[2] - region[0]) * w / 2 - 2))
                step = 0
                end = time.time() + snap["bf"]["hover"]
                while time.time() < end:
                    if abort_pressed():
                        stop.set()
                        break
                    if stop.is_set() or COORD.should_yield(4) or self._afk_busy():
                        break
                    if sway:
                        move_in_focus(hwnd, x + (-sway, 0, sway, 0)[step % 4], y)
                        step += 1
                    time.sleep(0.1)
                if self._afk_busy():
                    return False                             # cut short: hover this game again afterwards
                # take the picture now, before the chat background can fade again
                if frames is not None and not stop.is_set():
                    try:
                        shot = capture(hwnd, snap["cap"])
                        if not is_blank(shot):
                            frames[pid] = shot
                    except Exception:
                        pass                                 # the scan takes its own picture instead
            finally:
                focus_end(state, hwnd)
        finally:
            COORD.release()
        return True

    def _focus_when_free(self, pid, snap, stop, frames=None):
        """_brief_focus, repeated if an Anti-AFK round got in the way."""
        while True:
            self._wait_for_afk(stop)
            if stop.is_set():
                return False
            if self._brief_focus(pid, snap, stop, frames):
                return True
            if not self._afk_busy():
                return False

    def _focus_pass(self, labels, snap, cache, stop, announce=False, frames=None):
        done = 0
        for pid, label in labels.items():
            if stop.is_set():
                break
            if instance_key(pid, label) not in snap["bf"]["keys"] or COORD.is_disconnected(pid):
                continue
            try:
                if self._focus_when_free(pid, instance_snap(snap, instance_key(pid, label)), stop, frames):
                    done += 1
                    cache.pop(pid, None)                     # read it fresh now that it has been shown
            except Exception as e:
                self.log(f"[{pid}] {label}: brief focus failed - {e}")
        if announce:
            self.log(f"Brief focus: visited {done} instance(s).")
        return done

    def test_brief_focus(self):
        snap = self._snapshot()
        if not snap["bf"]["keys"]:
            messagebox.showinfo("Event detector", "Press 'Choose instances...' and pick at least one instance first.")
            return
        threading.Thread(target=lambda: self._focus_pass(dict(self.app.list_instances()), snap, {}, threading.Event(),
                                                         announce=True), daemon=True).start()

    def _with_description(self, ev, pid, label, snap):
        """With the option on, the first custom column's value is the description of the instance the event was
        seen on (an instance without a description keeps the typed value)."""
        if snap.get("use_desc") and ev.get("custom"):
            desc = self.app.describe(instance_key(pid, label)).strip()
            if desc:
                return dict(ev, custom=[(ev["custom"][0][0], desc)] + list(ev["custom"][1:]))
        return ev

    def _send(self, url, content, roles, users, detected_at=None, note_mode="delay", sender=None):
        try:
            attempt, took = send_webhook(url, content, roles, users, detected_at, self.log, note_mode=note_mode, sender=sender)
            self.log(f"Webhook sent in {took:.1f}s" + (f" after detection (attempt {attempt})" if detected_at is not None
                                                      else f" (attempt {attempt})") + ".")
        except Exception as e:
            self.log(f"Webhook failed: {e}")

    # ---- extra webhooks
    def add_hook(self):
        name = (simpledialog.askstring("Webhook", "Name for this webhook (an existing name changes its link):",
                                       initialvalue=self.hook_pick.get(), parent=self) or "").strip()[:30]
        if not name or name.lower() == "default" or "|" in name:
            return
        url = (simpledialog.askstring("Webhook", f"Webhook link for '{name}':", show="\u2022", parent=self)
               or "").strip()
        if not url:
            return
        if not valid_webhook(url):
            messagebox.showinfo("Event detector", "That doesn't look like a Discord webhook URL.")
            return
        self.hooks[name] = url
        self._hooks_changed(name)

    def remove_hook(self):
        name = self.hook_pick.get()
        if name not in self.hooks or not messagebox.askyesno(
                "Event detector", f"Remove '{name}'? Records using it go back to Default."):
            return
        del self.hooks[name]
        for row in self.rows:
            kept = [n for n in row["hook"].get().split("|") if n != name]
            row["hook"].set("|".join(kept) or "Default")
        self._hooks_changed("")

    def _hooks_changed(self, pick):
        self.hook_pick.set(pick)
        self.hook_combo.config(values=list(self.hooks))
        self._render_grid()
        self._save()
        if self.thread and self.thread.is_alive():
            self.log("Stop and start watching to use the webhook changes.")

    def test_hook(self):
        url = self.hooks.get(self.hook_pick.get())
        if not url:
            messagebox.showinfo("Event detector", "Pick a webhook first.")
            return
        threading.Thread(target=self._send, args=(url, "MultiRBX event detector: test message (no pings).", [], []),
                         kwargs={"sender": self.sender_var.get()}, daemon=True).start()

    def test_webhook(self):
        url = self.url_var.get().strip()
        if not valid_webhook(url):
            messagebox.showinfo("Event detector", "That doesn't look like a Discord webhook URL "
                                "(https://discord.com/api/webhooks/...).")
            return
        threading.Thread(target=self._send, args=(url, "MultiRBX event detector: test message (no pings).", [], []),
                         kwargs={"sender": self.sender_var.get()},
                         daemon=True).start()

    def start_watch(self):
        if self.thread and self.thread.is_alive():
            self.log("Already watching.")
            return
        snap = self._snapshot()
        for p in snap["problems"]:
            self.log(p)
        if not snap["events"]:
            messagebox.showinfo("Event detector", "Add at least one record with a keyword.")
            return
        if not self._on_count(snap):
            messagebox.showinfo("Event detector", "Every record is switched off. Tick 'On' on at least one, in a "
                                                  "set that has 'Watch this set' ticked.")
            return
        missing = sorted({hook for ev in snap["events"] if self.enabled.get(ev["rid"], True)
                          for hook, url in ev["targets"].items() if not valid_webhook(url)})
        if missing:
            messagebox.showinfo("Event detector", "Enter a valid Discord webhook URL for: " + ", ".join(missing))
            return
        self._save()
        self.stop.clear()
        self.thread = threading.Thread(target=self._watch_loop, args=(snap, False), daemon=True)
        self.thread.start()
        self.log(f"Watching every {snap['interval']:.0f}s for {self._on_count(snap)} of {len(snap['events'])} record(s) "
                 "(the On boxes can be changed while watching).")

    def _on_count(self, snap):
        return sum(1 for ev in snap["events"] if self.enabled.get(ev["rid"], True))

    def stop_watch(self):
        self.stop.set()

    def scan_once(self):
        snap = self._snapshot()
        if not snap["events"]:
            messagebox.showinfo("Event detector", "Add at least one record with a keyword.")
            return
        if not self._on_count(snap):
            messagebox.showinfo("Event detector", "Every record is switched off. Tick 'On' on at least one, in a "
                                                  "set that has 'Watch this set' ticked.")
            return
        for p in snap["problems"]:
            self.log(p)
        threading.Thread(target=self._watch_loop, args=(snap, True), daemon=True).start()

    def _words(self, img):
        """OCR a small picture: enlarged and given a margin, which single short lines need."""
        if img.ndim == 2:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        k = max(1.0, min(4.0, 48.0 / img.shape[0]))
        img = cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_CUBIC)
        img = cv2.copyMakeBorder(img, 16, 16, 16, 16, cv2.BORDER_REPLICATE)
        return " ".join(t for t, _, _ in self.ocr.read(img))

    def _ocr_confirms(self, frame, snap, ev, box):
        """Read only the spot the screenshot matched, and compare it with the screenshot's own words."""
        key = ev["tmpl"].tobytes()
        if key not in self._tmpl_words:
            self._tmpl_words[key] = self._words(ev["tmpl"])
        x, y, w, h = box
        area = crop_rel(frame, snap["area"])
        piece = area[max(0, y - 2):y + h + 2, max(0, x - 2):x + w + 2]
        got = self._words(piece) if piece.size else ""
        return same_words(self._tmpl_words[key], got), self._tmpl_words[key], got

    def _scan_instance(self, frame, pid, snap, cache, once):
        """-> (OCR text, {record index: screenshot score}). A picture that hasn't changed reuses the last result;
        OCR only runs when some record matches by keywords."""
        seen = cv2.cvtColor(crop_rel(frame, snap["area"]), cv2.COLOR_BGR2GRAY)   # only what gets read
        prev = cache.get(pid)
        events = snap["events"]
        on = tuple(i for i, ev in enumerate(events) if self.enabled.get(ev["rid"], True) and allowed(ev, snap))
        if not once and prev is not None and prev[3] == on and same_picture(prev[0], seen):
            return prev[1], prev[2]
        scores, confirmed = {}, set()
        floor = snap.get("fallback")
        for i in on:
            ev = events[i]
            if ev["mode"] != "shot":
                continue
            spot = []
            scores[i] = shot_score(frame, ev["tmpl"], ev["ref_w"], snap["area"], fit=ev["fit"],
                                   clean=snap.get("clean", False), ink=ev.get("ink"),
                                   near=snap.get("near", False), good=snap["match"], spot=spot)
            if not ev.get("ocr") or not spot or not floor <= scores[i] < snap["match"]:
                continue
            ok, want, got = self._ocr_confirms(frame, snap, ev, spot[1])
            if ok:
                confirmed.add(i)
            if once:
                self.log(f"OCR check of '{ev['name']}' ({scores[i]:.2f}): {'confirmed' if ok else 'rejected'} - "
                         f"picture says '{want}', screen says '{got}'")
        self._confirmed[pid] = confirmed
        text = ""
        if any(events[i]["mode"] == "kw" for i in on):
            crop = crop_rel(frame, snap["area"])
            if crop.shape[1] > 1600:
                f = 1600 / crop.shape[1]
                crop = cv2.resize(crop, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
            text = norm(" ".join(t for t, _, _ in self.ocr.read(crop)))
        cache[pid] = (seen, text, scores, on)
        return text, scores

    def _watch_loop(self, snap, once):
        threads = cv2.getNumThreads()
        cv2.setNumThreads(1)                     # one scan must not occupy every core
        try:
            self._watch_loop_inner(snap, once)
        finally:
            cv2.setNumThreads(threads)

    def _watch_loop_inner(self, snap, once):
        if not once:
            try:   # below-normal priority so the games always win
                kernel32.SetThreadPriority(kernel32.GetCurrentThread(), -1)
            except Exception:
                pass
        # a single scan ignores the stop signal that stopping the watcher leaves set
        stop = threading.Event() if once else self.stop
        events = snap["events"]
        cache, active, last_ping, last_err = {}, {}, {}, {}
        bf = snap["bf"] if snap["bf"]["on"] and snap["bf"]["keys"] and not once else None
        next_focus, first_focus = time.time(), True
        while not stop.is_set():
            if not once:
                self._wait_for_afk(stop)
            labels = dict(self.app.list_instances())
            hovered = {}                                     # pid -> picture taken during this pass's visit
            if bf and not bf.get("sync") and time.time() >= next_focus:   # sync hovers inside the scan loop instead
                self._focus_pass(labels, snap, cache, stop, announce=first_focus, frames=hovered)
                first_focus, next_focus = False, time.time() + bf["every"]
            for pid in [p for p in cache if p not in labels]:
                cache.pop(pid)
            active = {k: v for k, v in active.items() if k[1] in labels}
            if once and not labels:
                self.log("No Roblox instances are running.")
            for pid, label in labels.items():
                if stop.is_set():
                    break
                if snap["only_key"] and instance_key(pid, label) != snap["only_key"]:
                    continue
                if COORD.is_disconnected(pid):               # priority 1: nothing to read on a disconnected window
                    continue
                psnap = instance_snap(snap, instance_key(pid, label))
                if not any(allowed(ev, psnap) and self.enabled.get(ev["rid"], True) for ev in events):
                    if once:
                        self.log(f"[{pid}] {label}: nothing assigned to watch - skipped")
                    continue
                sync = bool(bf and bf.get("sync"))
                if sync and instance_key(pid, label) not in bf["keys"]:
                    continue                                 # only games that get hovered are read
                if not once:
                    self._wait_for_afk(stop)
                    if stop.is_set():
                        break
                try:
                    if sync:                                 # hover this game, then compare straight away
                        if not self._focus_when_free(pid, psnap, stop, hovered) or stop.is_set():
                            continue
                        if pid not in hovered:
                            raise RuntimeError("no picture from the hover - try the 'Screen' capture mode")
                    frame = hovered.pop(pid, None)
                    if frame is None:
                        frame = capture(find_hwnd(pid), snap["cap"])
                    if is_blank(frame):
                        raise RuntimeError("picture is black - try the 'Screen' capture mode and keep the window open")
                    text, scores = self._scan_instance(frame, pid, psnap, cache, once)
                    last_err.pop(pid, None)
                    if once:
                        if any(ev["mode"] == "kw" and self.enabled.get(ev["rid"], True) and allowed(ev, psnap) for ev in events):
                            self.log(f"[{pid}] {label} reads: {text[:240] or '(nothing)'}")
                        for i, sc in scores.items():
                            self.log(f"[{pid}] {label}: screenshot '{events[i]['name']}' score {sc:.2f} "
                                     f"(needs {snap['match']:.2f})")
                    for i, ev in enumerate(events):
                        if not self.enabled.get(ev["rid"], True) or not allowed(ev, psnap):  # switched off: skipped, and forgotten so that
                            active.pop((i, pid), None)                   # switching it on counts a visible event as new
                            continue
                        hit = ((scores.get(i, 0.0) >= snap["match"] or i in self._confirmed.get(pid, ()))
                               if ev["mode"] == "shot" else event_matches(text, ev["kw"], snap.get("typos", False)))
                        akey = (i, pid)
                        if not hit:
                            active[akey] = False             # gone, so the next sighting is a new one
                        if once:
                            if hit:
                                self.log(f"[{pid}] '{ev['name']}' matches - would ping")
                            continue
                        if not hit or (snap["need_gone"] and active.get(akey)):
                            continue                          # active: this sighting has been dealt with
                        tag = i if snap["share"] else akey
                        now = time.time()
                        last = last_ping.get(tag)             # (when, which game)
                        if last and now - last[0] < snap["cooldown"]:
                            if last[1] != pid:                # shared cooldown: another game already reported it
                                active[akey] = True
                            continue                          # our own repeat waits, and pings if still showing later
                        last_ping[tag] = (now, pid)
                        active[akey] = True
                        self.log(f"EVENT '{ev['name']}' on {label} - sending webhook")
                        self.after(0, lambda n=ev["name"], l=label: self.app.notify_event(n, l))
                        full, sent = self._with_description(ev, pid, label, snap), set()
                        for hook, url in ev["targets"].items():
                            roles, users = ev["pings"].get(hook, (ev["roles"], ev["users"]))
                            content = build_message(dict(full, roles=roles, users=users), label)
                            if (url, content) in sent:          # same link and same pings: once is enough
                                continue
                            sent.add((url, content))
                            threading.Thread(target=self._send, daemon=True,
                                             args=(url, content, roles, users, now, snap["note"],
                                                   snap["sender"])).start()
                except Exception as e:
                    if last_err.get(pid) != str(e):
                        last_err[pid] = str(e)
                        self.log(f"[{pid}] {e}")
            if once:
                return
            stop.wait(min(snap["interval"], max(0.5, next_focus - time.time())) if bf and not bf.get("sync") else snap["interval"])
        self.log("Event detector stopped.")

    def shutdown(self):
        """Toggle switched off: stop, save, and release the hotkey, pictures and OCR model."""
        self._save()
        self.dead = True
        if getattr(self, "hk", None):
            self.hk.stop()
        self.stop.set()
        if not self._ocr_released:
            self._ocr_released = True
            ocr_release()
