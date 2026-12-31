"""The whole PC app on the phone: reads the widgets on a page and works them for you."""
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog


def pages(app):
    return [t for t in app.pages if t != "Phone remote"]       # pairing is only managed on the PC


def walk(widget):
    for child in widget.winfo_children():
        if isinstance(child, tk.Toplevel) or not child.winfo_manager():
            continue
        yield child
        yield from walk(child)


def dialogs(widget):
    for child in widget.winfo_children():
        if isinstance(child, tk.Toplevel) and child.winfo_viewable() and not child.overrideredirect():
            yield child
        yield from dialogs(child)


def window(app, title):
    """An open dialog comes first, otherwise the page that was asked for."""
    found = list(dialogs(app))
    return (found[-1], True) if found else (app.pages[title][0], False)


def text_of(w):
    var = str(w.cget("textvariable"))
    return str(w.getvar(var) if var else w.cget("text"))


def describe(w):
    kind = w.winfo_class()
    if kind in ("TLabel", "Label"):
        return {"t": "text", "text": text_of(w)} if text_of(w) else None
    if kind in ("TButton", "Button"):
        return {"t": "button", "text": text_of(w)}
    if kind in ("TCheckbutton", "Checkbutton"):
        var = str(w.cget("variable"))
        on = w.instate(["selected"]) if kind[0] == "T" else str(w.getvar(var)) == str(w.cget("onvalue"))
        return {"t": "check", "text": text_of(w), "on": bool(on)}
    if kind in ("TRadiobutton", "Radiobutton"):
        return {"t": "check", "text": text_of(w),
                "on": str(w.getvar(str(w.cget("variable")))) == str(w.cget("value"))}
    if kind == "TCombobox" and str(w.cget("state")) == "readonly":
        return {"t": "pick", "value": w.get(), "options": [str(v) for v in w.tk.splitlist(w.cget("values"))]}
    if kind in ("TEntry", "Entry", "TSpinbox", "Spinbox", "TCombobox"):
        secret = bool(str(w.cget("show")) if kind != "TCombobox" else "")
        return {"t": "input", "value": "" if secret else w.get(), "secret": secret}
    if kind in ("TScale", "Scale"):
        return {"t": "input", "value": str(round(float(w.get()), 2))}
    if kind == "Treeview":
        chosen, rows = set(w.selection()), []

        def add(parent):
            for iid in w.get_children(parent):
                cells = [w.item(iid, "text")] + list(w.item(iid, "values") or [])
                rows.append({"id": iid, "text": "  |  ".join(str(c) for c in cells if str(c)), "on": iid in chosen})
                add(iid)
        add("")
        return {"t": "list", "rows": rows[:100]}
    if kind == "Listbox":
        chosen = w.curselection()
        return {"t": "list", "rows": [{"id": i, "text": v, "on": i in chosen}
                                      for i, v in enumerate(w.get(0, "end")[:100])]}
    if kind == "Text":
        return {"t": "log", "text": w.get("1.0", "end-1c")[-1500:]}
    return None


def disabled(w):
    try:
        return w.instate(["disabled"]) if hasattr(w, "instate") else str(w.cget("state")) == "disabled"
    except tk.TclError:
        return False


def snapshot(app, title):
    win, dialog = window(app, title)
    items = []
    for w in walk(win):
        try:
            item = describe(w)
        except (tk.TclError, ValueError):
            continue
        if item:
            item.update(id=str(w), off=item["t"] != "log" and disabled(w))
            items.append(item)
    return {"title": win.title() if dialog else title, "dialog": dialog, "items": items}


def operate(win, dialog, wid, value):
    if wid == "close" and dialog:
        handler = win.protocol("WM_DELETE_WINDOW")
        return win.tk.call(handler) if handler else win.destroy()
    w = next((w for w in walk(win) if str(w) == wid), None)
    if w is None or disabled(w):
        raise ValueError("That control has changed. Try again.")
    kind = w.winfo_class()
    if kind.endswith("button") or kind.endswith("Button"):
        w.invoke()
    elif kind == "TCombobox" and str(w.cget("state")) == "readonly":
        w.set(value)
        w.event_generate("<<ComboboxSelected>>")
    elif kind in ("TScale", "Scale"):
        w.set(float(value))
    elif kind == "Treeview":
        if value in w.selection():
            w.selection_remove(value)
        elif str(w.cget("selectmode")) == "browse":
            w.selection_set(value)
        else:
            w.selection_add(value)
    elif kind == "Listbox":
        w.selection_clear(0, "end")
        w.selection_set(int(value))
        w.event_generate("<<ListboxSelect>>")
    else:
        w.delete(0, "end")
        w.insert(0, str(value))
        if not dialog:                     # in a dialog, Enter would press OK
            w.event_generate("<Return>")
        w.event_generate("<FocusOut>")


def act(app, title, wid, value, yes, answers):
    """Work one control. Questions the PC app asks are passed back to the phone."""
    said, need, start = [], {}, time.time()
    answers, yes = list(answers), [int(yes)]

    def confirm(*args, **kw):
        if yes[0] > 0:
            yes[0] -= 1
            return True
        need["confirm"] = str(args[1] if len(args) > 1 else kw.get("message", ""))
        return False

    def ask_text(*args, **kw):
        if answers:
            return str(answers.pop(0))
        need.update(ask=str(args[1] if len(args) > 1 else kw.get("prompt", "")),
                    initial=str(kw.get("initialvalue") or ""))
        return None

    def note(*args, **kw):
        said.append(str(args[1] if len(args) > 1 else kw.get("message", "")))

    def no_file(*_args, **_kw):
        said.append("Choosing a file has to be done on the PC.")
        return ""

    fakes = [(messagebox, "showinfo", note), (messagebox, "showwarning", note), (messagebox, "showerror", note),
             (messagebox, "askyesno", confirm), (messagebox, "askyesnocancel", lambda *a, **k: confirm(*a, **k) or None),
             (simpledialog, "askstring", ask_text), (filedialog, "askopenfilename", no_file),
             (filedialog, "asksaveasfilename", no_file)]
    before = [(m, n, getattr(m, n)) for m, n, _ in fakes]
    try:
        for module, name, fake in fakes:
            real = getattr(module, name)
            # if a dialog stays open, anything later is someone at the PC, who gets the real pop-up
            setattr(module, name, lambda *a, _f=fake, _r=real, **k: (_f if time.time() - start < 3 else _r)(*a, **k))
        operate(*window(app, title), wid, value)
    except (ValueError, tk.TclError) as e:
        said.append(str(e))
    finally:
        for module, name, real in before:
            setattr(module, name, real)
    return need or ({"note": " ".join(said)} if said else {})
