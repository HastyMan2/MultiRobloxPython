"""Preferences: every setting in Roblox's client settings file, plus shortcuts to each account's own settings.

The file is shared by all game windows and read when a window starts, so your changes are written just before each
launch. Account settings (privacy, content restrictions...) live on Roblox's website and are changed there.
"""
import os
import re
import shutil
import tkinter as tk
from tkinter import messagebox, ttk

import ui

PROP = re.compile(r'<(\w+) name="([^"]+)">(.*?)</\1>', re.S)
CHILD = re.compile(r'<(\w+)>([^<]*)</\1>')
ACCOUNT_URL = "https://www.roblox.com/my/account"
ACCOUNT_PAGES = [("Account info", "#!/info"), ("Privacy & content restrictions", "#!/privacy"),
                 ("Parental controls", "#!/parental-controls"), ("Security", "#!/security"),
                 ("Notifications", "#!/notifications")]


# ---------------------------------------------------------------- the settings file
def _unescape(text):
    for code, char in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'"), ("&amp;", "&")):
        text = text.replace(code, char)
    return text


def _escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def read_settings(text):
    """{name: (type, value)}. A setting made of parts (such as a position) is listed as Name.X, Name.Y."""
    found = {}
    for kind, name, body in PROP.findall(text):
        if "<" not in body:
            found[name] = (kind, _unescape(body))
        else:
            for part, value in CHILD.findall(body):
                found[f"{name}.{part}"] = ("number", _unescape(value))
    return found


def check_value(kind, value):
    """The value as it should be written. ValueError when it doesn't suit the setting's type."""
    if kind == "bool":
        word = value.strip().lower()
        if word not in ("true", "false"):
            raise ValueError("Use true or false.")
        return word
    if kind in ("int", "int64", "token"):
        try:
            return str(int(value.strip()))
        except ValueError:
            raise ValueError("Use a whole number.")
    if kind in ("float", "double", "number"):
        try:
            number = float(value.strip())
        except ValueError:
            raise ValueError("Use a number.")
        if number != number or number in (float("inf"), float("-inf")):
            raise ValueError("Use an ordinary number.")
        return value.strip()
    return value


def change_settings(text, changes):
    """Write {name: value} into the file's text; only existing settings are touched.
    -> (new text, names that aren't in the file or don't suit their type)."""
    skipped = []
    have = read_settings(text)
    for key, value in changes.items():
        try:
            if key not in have:
                raise ValueError("missing")
            new = _escape(check_value(have[key][0], str(value)))
        except ValueError:
            skipped.append(key)
            continue
        name, part = key, None
        if not re.search(r'name="' + re.escape(key) + '"', text):
            name, _, part = key.rpartition(".")
        for m in PROP.finditer(text):
            if m.group(2) != name:
                continue
            start, end = m.start(3), m.end(3)
            if part:
                inner = re.search(rf"<{re.escape(part)}>([^<]*)</{re.escape(part)}>", text[start:end])
                start, end = start + inner.start(1), start + inner.end(1)
            text = text[:start] + new + text[end:]
            break
    return text, skipped


def write_settings(path, changes):
    """Apply changes to the file at `path`, keeping a copy of the original. Returns the names skipped."""
    if not path:
        raise RuntimeError("no Roblox settings file yet - start Roblox once so it creates one")
    with open(path, "r", encoding="utf-8", newline="") as f:
        text = f.read()
    new, skipped = change_settings(text, changes)
    if new != text:
        if not os.path.exists(path + ".multirbx.bak"):
            shutil.copyfile(path, path + ".multirbx.bak")
        tmp = path + ".multirbx.tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        os.replace(tmp, path)
    return skipped


# ---------------------------------------------------------------- the page
def build(app, page, settings_path):
    return Panel(app, page, settings_path)


class Panel:
    def __init__(self, app, page, settings_path):
        self.app, self.settings_path, self.values, self.rows = app, settings_path, {}, []
        body = ttk.Frame(page)
        body.pack(fill="both", expand=True)
        side, main = ui.page(body)

        box = ui.card(main, "Roblox client settings",
                      "Pick a setting, then change it on the right. Your changes are used for every launch.")
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Label(row, text="Search").pack(side="left")
        self.search = tk.StringVar()
        ttk.Entry(row, textvariable=self.search, width=28).pack(side="left", padx=6)
        self.search.trace_add("write", lambda *_: self.fill())
        cols = [("name", "Setting", 220), ("type", "Type", 60), ("now", "In the file", 110), ("mine", "Yours", 110)]
        holder = ttk.Frame(box)
        holder.pack(fill="x", pady=4)
        self.tree = ttk.Treeview(holder, columns=[c[0] for c in cols], show="headings", height=16,
                                 selectmode="browse")
        bar = ttk.Scrollbar(holder, orient="vertical", command=lambda *a: self.tree.yview(*a))
        self.tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        for cid, text, width in cols:
            self.tree.heading(cid, text=text)
            self.tree.column(cid, width=ui.px(app, width), anchor="w")
        self.tree.pack(side="left", fill="x", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.selected)
        ui.toolbar(box, ("Reload file", self.reload), ("Write to file now", self.apply_now),
                   ("Forget all my changes", self.forget_all))
        self.note = tk.StringVar()
        ttk.Label(box, textvariable=self.note, style="Muted.TLabel", justify="left",
                  wraplength=ui.px(app, 520)).pack(anchor="w")

        box = side.section("Change the selected setting")
        self.chosen = tk.StringVar(value="Nothing selected.")
        ttk.Label(box, textvariable=self.chosen, wraplength=ui.px(app, 230)).pack(anchor="w")
        self.value = tk.StringVar()
        self.editor = side.combo(box, "New value", self.value, (), state="normal")
        side.button(box, "Use this value", self.keep, accent=True)
        side.button(box, "Forget this change", self.forget)
        side.label(box, "Used while 'Use Preferences values' is ticked under Launching on the Accounts page.", muted=True)

        box = side.section("Account settings (on Roblox)")
        names = [a["name"] for a in app.cfg.get("accounts", [])]
        self.account = tk.StringVar(value=names[0] if names else "")
        self.account_box = side.combo(box, "Account", self.account, names)
        self.account_box.config(postcommand=lambda: self.account_box.config(
            values=[a["name"] for a in app.cfg.get("accounts", [])]))
        for label, anchor in ACCOUNT_PAGES:
            side.button(box, label, lambda a=anchor: self.open_account(a))
        side.label(box, "Opens Roblox's own page, signed in as that account. Changes are made and saved there.",
                   muted=True)
        self.reload()

    def overrides(self):
        return self.app.cfg.get("client_overrides", {})

    def reload(self):
        path = self.settings_path()
        self.values = {}
        if not path:
            self.note.set("No Roblox settings file yet. Start Roblox once, then press Reload file.")
        else:
            try:
                with open(path, "r", encoding="utf-8", newline="") as f:
                    self.values = read_settings(f.read())
                self.note.set(f"{len(self.values)} settings read from {os.path.basename(path)}. "
                              "Only settings Roblox has put in the file are listed.")
            except (OSError, UnicodeDecodeError) as e:
                self.note.set(f"Couldn't read the settings file: {e}")
        self.fill()

    def fill(self):
        word = self.search.get().strip().lower()
        mine = self.overrides()
        self.rows = [n for n in sorted(set(self.values) | set(mine), key=str.lower) if word in n.lower()]
        self.tree.delete(*self.tree.get_children())
        for i, name in enumerate(self.rows):
            kind, now = self.values.get(name, ("?", "(not in file)"))
            self.tree.insert("", "end", iid=str(i), values=(name, kind, now, mine.get(name, "")))

    def current(self):
        sel = self.tree.selection()
        return self.rows[int(sel[0])] if sel and int(sel[0]) < len(self.rows) else None

    def selected(self, _event=None):
        name = self.current()
        if not name:
            return
        kind, now = self.values.get(name, ("?", ""))
        self.chosen.set(f"{name}  ({kind})")
        self.editor.config(values=("true", "false") if kind == "bool" else ())
        self.value.set(self.overrides().get(name, now))

    def _save(self, mine):
        self.app.cfg["client_overrides"] = mine
        self.app.save()
        keep = self.current()
        self.fill()
        if keep in self.rows:
            self.tree.selection_set(str(self.rows.index(keep)))

    def keep(self):
        name = self.current()
        if not name or name not in self.values:
            messagebox.showinfo("Preferences", "Select a setting from the list first.")
            return
        try:
            value = check_value(self.values[name][0], self.value.get())
        except ValueError as e:
            messagebox.showwarning("Preferences", str(e))
            return
        self._save({**self.overrides(), name: value})
        self.app.preference_changed(name, True)
        self.note.set(f"{name} will be {value} for your next launches.")

    def forget(self):
        name = self.current()
        if name in self.overrides():
            self._save({k: v for k, v in self.overrides().items() if k != name})
            self.app.preference_changed(name, False)
            self.note.set(f"{name} is no longer changed by this app. Its value in the file stays as it is now.")

    def forget_all(self):
        if self.overrides() and messagebox.askyesno("Preferences", "Forget all of your setting changes?"):
            self._save({})
            self.app.preference_changed(None, False)
            self.note.set("All changes forgotten. To undo what was written, use 'Restore original' on Accounts.")

    def apply_now(self):
        mine = self.app.active_overrides()
        if not mine:
            self.note.set("Nothing to write: you haven't changed any settings, or the box on the Accounts page is unticked.")
            return
        try:
            skipped = write_settings(self.settings_path(), mine)
        except (OSError, RuntimeError, UnicodeDecodeError) as e:
            messagebox.showerror("Preferences", str(e))
            return
        self.reload()
        self.note.set("Written. Games already open keep their old settings."
                      + (f" Skipped: {', '.join(skipped)}." if skipped else ""))

    def open_account(self, anchor):
        self.app.open_account_page(self.account.get(), ACCOUNT_URL + anchor)
