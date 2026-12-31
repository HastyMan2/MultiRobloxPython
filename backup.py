"""Export every setting and template to one file, and bring them back. Accounts and logins are never included."""
import json
import os
import zipfile
from tkinter import filedialog, messagebox

import ui

FILES = ("config.json", "actions.json", "macros.json")
FOLDERS = ("templates", "item_clicker", "key_clicker", "event_detector")
PRIVATE = ("accounts", "remote")          # logins and paired phones stay on their own PC
MARK = "multirbx-backup.json"
PENDING, UNDO = "pending-import.zip", "before-import.zip"
MAX_BYTES = 500 * 1024 * 1024


def read_config(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def export(app_dir, path):
    with zipfile.ZipFile(path + ".tmp", "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(MARK, json.dumps({"version": 1}))
        cfg = read_config(os.path.join(app_dir, "config.json"))
        z.writestr("config.json", json.dumps({k: v for k, v in cfg.items() if k not in PRIVATE}, indent=2))
        for name in FILES[1:]:
            if os.path.isfile(os.path.join(app_dir, name)):
                z.write(os.path.join(app_dir, name), name)
        for folder in FOLDERS:
            for root, _dirs, names in os.walk(os.path.join(app_dir, folder)):
                for name in names:
                    full = os.path.join(root, name)
                    z.write(full, os.path.relpath(full, app_dir).replace(os.sep, "/"))
    os.replace(path + ".tmp", path)


def allowed(name):
    """Only the files an export writes, so a crafted zip can't put anything elsewhere."""
    parts = name.split("/")
    return name in FILES or (len(parts) > 1 and parts[0] in FOLDERS and
                             all(p not in ("", ".", "..") and "\\" not in p and ":" not in p for p in parts))


def check(path):
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if MARK not in names or not all(n == MARK or allowed(n) for n in names):
            raise ValueError("That isn't a MultiRBX export.")
        if sum(i.file_size for i in z.infolist()) > MAX_BYTES:
            raise ValueError("That file is too big to be a MultiRBX export.")
        for name in FILES:
            if name in names:
                data = json.loads(z.read(name).decode("utf-8"))
                if name == "config.json" and not isinstance(data, dict):
                    raise ValueError("The settings in that file are damaged.")


def apply_pending(app_dir):
    """Runs at startup, before anything has loaded that could save over the imported files."""
    pending = os.path.join(app_dir, PENDING)
    if not os.path.isfile(pending):
        return
    try:
        check(pending)
        export(app_dir, os.path.join(app_dir, UNDO))
        old = read_config(os.path.join(app_dir, "config.json"))
        with zipfile.ZipFile(pending) as z:
            for name in z.namelist():
                if name == MARK:
                    continue
                data = z.read(name)
                if name == "config.json":
                    new = {k: v for k, v in json.loads(data).items() if k not in PRIVATE}
                    new.update({k: old[k] for k in PRIVATE if k in old})
                    data = json.dumps(new, indent=2).encode()
                target = os.path.join(app_dir, *name.split("/"))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as f:
                    f.write(data)
    except (OSError, ValueError, zipfile.BadZipFile) as e:
        messagebox.showwarning("Import", f"The import didn't finish: {e}\nYour old settings are in {UNDO}, in {app_dir}.")
    finally:
        os.remove(pending)


def build(app, page, app_dir, save_cfg):
    def export_all():
        path = filedialog.asksaveasfilename(title="Export all", defaultextension=".zip",
                                            initialfile="multirbx_settings.zip", filetypes=[("Zip file", "*.zip")])
        if not path:
            return
        try:
            save_cfg(app.cfg)
            export(app_dir, path)
        except (OSError, ValueError) as e:
            messagebox.showerror("Export", str(e))
        else:
            messagebox.showinfo("Export", "Exported. The file contains your webhook links, so keep it private.")

    def import_all():
        path = filedialog.askopenfilename(title="Import", filetypes=[("Zip file", "*.zip")])
        if not path or not messagebox.askyesno("Import", "Replace your settings with the ones in this file? "
                                                         "Only import a file you trust."):
            return
        try:
            check(path)
            with open(path, "rb") as source, open(os.path.join(app_dir, PENDING), "wb") as target:
                target.write(source.read())
        except (OSError, ValueError, zipfile.BadZipFile) as e:
            messagebox.showerror("Import", str(e))
            return
        if messagebox.askyesno("Import", "Ready. It applies when MultiRBX next starts. Close it now?"):
            app.destroy()

    box = ui.card(page, "Backup", "Every setting and template in one file. Accounts, logins and paired phones "
                                  "are not included.")
    ui.toolbar(box, ("Export all", export_all, True), ("Import", import_all))
