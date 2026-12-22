"""Settings window: change keys and options without editing settings.json.

  NWN-GPS.exe settings      (or press S in the NWN GPS window)

Saves Documents\\NWN GPS\\settings.json. A running GPS picks up new keys within a few seconds and
the recorder picks up the map options at the next area change; the game folders apply the next
time NWN GPS starts.
"""
import ctypes
import os
import threading
from pathlib import Path

from . import __version__, config, hotkeys

MODIFIER_VKS = {0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C}
VK_ESCAPE, VK_BACK = 0x1B, 0x08


def key_text(vk, mods):
    """(virtual key, mods 1 Shift / 2 Ctrl / 4 Alt) -> 'Ctrl+Shift+F', or None for keys we can't use."""
    if 0x41 <= vk <= 0x5A or 0x30 <= vk <= 0x39:
        key = chr(vk)
    elif 0x70 <= vk <= 0x7B:
        key = f"F{vk - 0x6F}"
    else:
        return None
    names = [n for bit, n in ((2, "Ctrl"), (1, "Shift"), (4, "Alt")) if mods & bit]
    return "+".join(names + [key]) if names else None


def held_mods():
    """Modifier keys held right now (Windows), as hotkeys mods bits."""
    get = ctypes.windll.user32.GetKeyState
    return (1 if get(0x10) < 0 else 0) | (2 if get(0x11) < 0 else 0) | (4 if get(0x12) < 0 else 0)


def validate(values, base):
    """Form values -> (settings to save, list of problems). `base` is the current settings."""
    problems, keys, seen = [], {}, {}
    for action in hotkeys.ORDER:
        text = (values["hotkeys"].get(action) or "").strip()
        try:
            vk_mods = hotkeys.parse(text)
        except ValueError as e:
            problems.append(f"{hotkeys.LABELS[action]}: {e}")
            continue
        if vk_mods in seen:
            problems.append(f"{text} is used for both {hotkeys.LABELS[seen[vk_mods]]} and {hotkeys.LABELS[action]}")
        seen[vk_mods] = action
        keys[action] = text
    game = values["game_dir"].strip()
    if game and not config._valid(game):
        problems.append("Game folder: that folder doesn't contain bin\\win32\\nwmain.exe "
                        "(leave it empty to find the game by itself)")
    user = values["user_dir"].strip()
    if user and not Path(user).is_dir():
        problems.append("NWN user folder: that folder doesn't exist (leave it empty for the usual one)")
    deaths = [w.strip() for w in values["death_areas"].split(",") if w.strip()]
    out = dict(base)
    out.update(hotkeys=keys, game_dir=game, user_dir=user, death_areas=deaths,
               check_updates=bool(values["check_updates"]), dm_mode=bool(values["dm_mode"]),
               map_window=bool(values.get("map_window", base.get("map_window"))),
               share_places=bool(values.get("share_places", base.get("share_places"))),
               show_party=bool(values.get("show_party", base.get("show_party", True))),
               prefer_roads=bool(values.get("prefer_roads", base.get("prefer_roads", True))),
               arelith_gathering=bool(values.get("arelith_gathering", base.get("arelith_gathering"))))
    return out, problems


def update_message(status, version, url):
    """(text, link) for the Settings window's update check. The link is only ever the release page
    built by updates.release_url (never anything from GitHub's reply), and only for a new release."""
    if status == "new":
        return f"NWN GPS {version} is available: {url}", url
    return {"current": f"You have the newest version ({__version__}).",
            "failed": "Couldn't reach GitHub. Try again later."}.get(status, status), None


def imports_window(root):
    """Friends' maps merged into yours, with Undo for each."""
    import tkinter as tk
    from tkinter import messagebox, ttk
    from .cli import import_line
    from .db import Store, latest_world
    win = tk.Toplevel(root)
    win.title("Imported maps")
    win.transient(root)
    frm = ttk.Frame(win, padding=16)
    frm.grid(sticky="nsew")
    latest = latest_world()
    worlds = sorted((w for w in Store.worlds() if not w.endswith(("-share", "preview"))),
                    key=lambda w: (w != latest, w))       # the server you played last first
    if not worlds:
        ttk.Label(frm, text="No maps recorded yet.").grid()
        return
    ttk.Label(frm, text="Friends' maps you've imported, newest first. Undo takes one back out of your map "
                        "(anything you've since seen yourself in the game stays). Your map is backed up first.",
              wraplength=560, foreground="#555").grid(row=0, column=0, columnspan=3, sticky="w")
    world = tk.StringVar(value=worlds[0])
    if len(worlds) > 1:
        ttk.Label(frm, text="Server").grid(row=1, column=0, sticky="w", pady=(8, 0))
        box = ttk.Combobox(frm, textvariable=world, values=worlds, state="readonly", width=30)
        box.grid(row=1, column=1, sticky="w", pady=(8, 0))
        box.bind("<<ComboboxSelected>>", lambda e: fill())
    lst = tk.Listbox(frm, width=90, height=12, activestyle="none")
    lst.grid(row=2, column=0, columnspan=3, sticky="nsew", pady=(8, 0))
    note = ttk.Label(frm, text="", wraplength=560)
    note.grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))
    ids = []

    def fill():
        lst.delete(0, "end")
        ids.clear()
        st = Store(world.get())
        try:
            for r in st.imports():
                ids.append((r["id"], r["file"], r["undone"]))
                lst.insert("end", import_line(r))
        finally:
            st.close()
        if not ids:
            lst.insert("end", "No friends' maps imported yet.")

    def undo():
        sel = lst.curselection()
        if not sel or sel[0] >= len(ids):
            note.configure(text="Pick an import first.", foreground="#b00")
            return
        iid, name, undone = ids[sel[0]]
        if undone:
            note.configure(text="That one is undone already.", foreground="#b00")
            return
        if not messagebox.askyesno("Undo import", f"Take {name} back out of your map?", parent=win):
            return
        st = Store(world.get())
        try:
            out = st.undo_import(iid)
        finally:
            st.close()
        note.configure(text=(f"Done: -{out['areas']} areas, -{out['pois']} places, -{out['transitions']} routes. "
                             f"The file is still in Inbox\\merged if you want it back." if out
                             else "Couldn't undo that one."), foreground="#070" if out else "#b00")
        fill()

    bar = ttk.Frame(frm)
    bar.grid(row=4, column=0, columnspan=3, sticky="we", pady=(8, 0))
    ttk.Button(bar, text="Undo selected import", command=undo).pack(side="left")
    ttk.Button(bar, text="Close", command=win.destroy).pack(side="right")
    fill()


def main():
    import tkinter as tk
    from tkinter import filedialog, ttk
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)        # sharp text on scaled displays
    except (AttributeError, OSError):
        pass
    s = config.load_settings()
    root = tk.Tk()
    root.title(f"NWN GPS {__version__} Settings")
    # The settings scroll (there are more than fit on a small screen); the status line and the
    # Save / Close buttons stay in a footer below, always in reach.
    root.resizable(False, True)
    root.columnconfigure(0, weight=1)
    root.rowconfigure(0, weight=1)
    canvas = tk.Canvas(root, highlightthickness=0, borderwidth=0, yscrollincrement=20,
                       background=ttk.Style().lookup("TFrame", "background") or None)
    vbar = ttk.Scrollbar(root, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=vbar.set)
    canvas.grid(row=0, column=0, sticky="nsew")
    vbar.grid(row=0, column=1, sticky="ns")
    frm = ttk.Frame(canvas, padding=16)
    canvas.create_window((0, 0), window=frm, anchor="nw")
    foot = ttk.Frame(root, padding=(16, 0, 16, 12))
    foot.grid(row=1, column=0, columnspan=2, sticky="we")
    row = 0

    def heading(text):
        nonlocal row
        ttk.Label(frm, text=text, font=("Segoe UI", 11, "bold")).grid(row=row, column=0, columnspan=3,
                                                                    sticky="w", pady=(12 if row else 0, 4))
        row += 1

    heading("Keys in the game")
    ttk.Label(frm, text="Click a key, then press the new combination (Ctrl, Shift and/or Alt plus a letter, "
                        "digit or F1-F12). Esc cancels.", wraplength=520, foreground="#555").grid(
        row=row, column=0, columnspan=3, sticky="w")
    row += 1
    key_vars, buttons = {}, {}
    capturing = {"action": None}

    def stop_capture():
        a = capturing["action"]
        if a:
            buttons[a].configure(text=key_vars[a].get())
        capturing["action"] = None

    def start_capture(action):
        stop_capture()
        capturing["action"] = action
        buttons[action].configure(text="press keys...")
        buttons[action].focus_set()

    def on_key(event):
        a = capturing["action"]
        if not a:
            return None
        vk = event.keycode                                    # Windows virtual-key code
        if vk in MODIFIER_VKS:
            return "break"
        if vk == VK_ESCAPE:
            stop_capture()
            return "break"
        text = key_text(vk, held_mods())
        if text is None:
            status.configure(text="Use Ctrl, Shift and/or Alt plus a letter, a digit or F1-F12.", foreground="#b00")
            return "break"
        key_vars[a].set(text)
        status.configure(text="")
        stop_capture()
        return "break"

    for action in hotkeys.ORDER:
        key_vars[action] = tk.StringVar(value=s["hotkeys"].get(action) or config.DEFAULT_HOTKEYS[action])
        ttk.Label(frm, text=hotkeys.LABELS[action]).grid(row=row, column=0, sticky="w", padx=(0, 12))
        b = ttk.Button(frm, text=key_vars[action].get(), width=18, command=lambda a=action: start_capture(a))
        b.grid(row=row, column=1, sticky="w", pady=1)
        b.bind("<KeyPress>", on_key)
        buttons[action] = b
        row += 1

    def reset_keys():
        stop_capture()
        for a, v in key_vars.items():
            v.set(config.DEFAULT_HOTKEYS[a])
            buttons[a].configure(text=v.get())
    ttk.Button(frm, text="Reset keys to defaults", command=reset_keys).grid(row=row, column=1, sticky="w", pady=(4, 0))
    row += 1

    heading("Mapping")
    death = tk.StringVar(value=", ".join(s.get("death_areas") or []))
    ttk.Label(frm, text="Death areas").grid(row=row, column=0, sticky="w")
    ttk.Entry(frm, textvariable=death, width=40).grid(row=row, column=1, columnspan=2, sticky="we")
    row += 1
    ttk.Label(frm, text="Words in the names of the areas you're sent to when you die (comma separated).",
              foreground="#555").grid(row=row, column=1, columnspan=2, sticky="w")
    row += 1
    dm = tk.BooleanVar(value=bool(s.get("dm_mode")))
    ttk.Checkbutton(frm, text="DM mode: record no links between areas (experimental)", variable=dm).grid(
        row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))
    row += 1

    party = tk.BooleanVar(value=s.get("show_party", True) is not False)
    ttk.Checkbutton(frm, text="Show my group members on the maps (in the area you're in, like the game's map)",
                    variable=party).grid(row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))
    row += 1
    roads = tk.BooleanVar(value=s.get("prefer_roads", True) is not False)
    ttk.Checkbutton(frm, text="Prefer roads: walking lines keep to roads where there are some",
                    variable=roads).grid(row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))
    row += 1

    heading("Arelith")
    gather = tk.BooleanVar(value=bool(s.get("arelith_gathering")))
    ttk.Checkbutton(frm, text="Arelith Resource Gathering Helper", variable=gather).grid(
        row=row, column=0, columnspan=3, sticky="w")
    row += 1
    ttk.Label(frm, text="Shows the herb, ore, gem and lumber nodes around you on the maps while you play on Arelith. "
                        "Nothing is saved: mark the ones you want to keep with saved places. Does nothing on "
                        "other servers.", wraplength=520, foreground="#555").grid(row=row, column=0, columnspan=3,
                                                                              sticky="w")
    row += 1

    heading("Map window (experimental)")
    mapwin = tk.BooleanVar(value=bool(s.get("map_window")))
    ttk.Checkbutton(frm, text="Show the map in its own window", variable=mapwin).grid(
        row=row, column=0, columnspan=3, sticky="w")
    row += 1
    ttk.Label(frm, text="For a second monitor, or beside a windowed game. Move and size it as you like; it "
                        "remembers. The Map window key above turns it on and off in the game.",
              wraplength=520, foreground="#555").grid(row=row, column=0, columnspan=3, sticky="w")
    row += 1

    heading("Folders")
    dirs = {}
    for key, label, hint in (("game_dir", "Game folder", "empty = find it by itself"),
                             ("user_dir", "NWN user folder", "empty = Documents\\Neverwinter Nights")):
        dirs[key] = tk.StringVar(value=s.get(key) or "")
        ttk.Label(frm, text=label).grid(row=row, column=0, sticky="w")
        ttk.Entry(frm, textvariable=dirs[key], width=40).grid(row=row, column=1, sticky="we")
        ttk.Button(frm, text="Browse...", command=lambda k=key: dirs[k].set(
            filedialog.askdirectory(parent=root, initialdir=dirs[k].get() or None) or dirs[k].get())).grid(
            row=row, column=2, padx=(6, 0))
        row += 1
        ttk.Label(frm, text=hint, foreground="#555").grid(row=row, column=1, sticky="w")
        row += 1

    heading("Sharing")
    share_pl = tk.BooleanVar(value=bool(s.get("share_places")))
    ttk.Checkbutton(frm, text="Include my saved places in maps I export for friends (they can show "
                              "where you live or keep things)", variable=share_pl).grid(
        row=row, column=0, columnspan=3, sticky="w")
    row += 1

    heading("Updates")
    upd = tk.BooleanVar(value=s.get("check_updates", True) is not False)
    ttk.Checkbutton(frm, text="Check once a day whether a newer NWN GPS is out (asks github.com; "
                              "nothing is downloaded)", variable=upd).grid(row=row, column=0, columnspan=3, sticky="w")
    row += 1
    upd_status = ttk.Label(frm, text=f"You have NWN GPS {__version__}.", foreground="#555")

    def show_update(msg, link):
        """The result of Check now; a new release's page opens on a click."""
        upd_status.configure(text=msg, foreground="#0645ad" if link else "#555", cursor="hand2" if link else "",
                             font=("Segoe UI", 9, "underline") if link else "")
        upd_status.unbind("<Button-1>")
        if link:
            import webbrowser
            upd_status.bind("<Button-1>", lambda _e: webbrowser.open(link))

    def check_now():
        from . import updates
        show_update("Asking GitHub...", None)

        def work():
            msg, link = update_message(*updates.check(config.load_settings(), force=True))
            root.after(0, lambda: show_update(msg, link))
        threading.Thread(target=work, daemon=True).start()
    ttk.Button(frm, text="Check now", command=check_now).grid(row=row, column=0, sticky="w", pady=(4, 0))
    upd_status.grid(row=row, column=1, columnspan=2, sticky="w", pady=(4, 0))
    row += 1

    status = ttk.Label(foot, text="", wraplength=520)
    status.grid(row=0, column=0, sticky="w", pady=(8, 0))
    bar = ttk.Frame(foot)
    bar.grid(row=1, column=0, sticky="we", pady=(8, 0))
    foot.columnconfigure(0, weight=1)

    def save():
        stop_capture()
        values = {"hotkeys": {a: v.get() for a, v in key_vars.items()}, "game_dir": dirs["game_dir"].get(),
                  "user_dir": dirs["user_dir"].get(), "death_areas": death.get(), "check_updates": upd.get(),
                  "dm_mode": dm.get(), "map_window": mapwin.get(), "share_places": share_pl.get(),
                  "show_party": party.get(), "prefer_roads": roads.get(), "arelith_gathering": gather.get()}
        new, problems = validate(values, config.load_settings())
        if problems:
            status.configure(text="Not saved:\n" + "\n".join(problems), foreground="#b00")
            return
        config.save_settings(new)
        status.configure(text="Saved. New keys work in the game within a few seconds; folder changes apply "
                              "the next time you start NWN GPS.", foreground="#070")

    ttk.Button(bar, text="Open NWN GPS folder", command=lambda: os.startfile(config.SHARE_DIR)).pack(side="left")
    ttk.Button(bar, text="Imported maps...", command=lambda: imports_window(root)).pack(side="left", padx=(6, 0))
    ttk.Button(bar, text="Close", command=root.destroy).pack(side="right")
    ttk.Button(bar, text="Save", command=save).pack(side="right", padx=(0, 6))

    def fit_scroll(_e=None):
        """Scroll region = the settings; the scrollbar only shows when they don't all fit."""
        canvas.configure(scrollregion=(0, 0, frm.winfo_reqwidth(), frm.winfo_reqheight()))
        if frm.winfo_reqheight() > canvas.winfo_height() > 1:
            vbar.grid()
        else:
            vbar.grid_remove()
            canvas.yview_moveto(0)

    def wheel(e):
        """Mouse wheel anywhere over the settings window scrolls it (not the imported maps window)."""
        try:
            if e.widget.winfo_toplevel() is not root:
                return
        except (AttributeError, KeyError, tk.TclError):
            return
        if frm.winfo_reqheight() > canvas.winfo_height():
            canvas.yview_scroll((-1 if e.delta > 0 else 1) * max(1, abs(e.delta) // 120) * 3, "units")

    root.update_idletasks()
    w, h = frm.winfo_reqwidth(), frm.winfo_reqheight()
    room = root.winfo_screenheight() - foot.winfo_reqheight() - 140    # leave room for the taskbar and title
    canvas.configure(width=w, height=max(200, min(h, room)))
    frm.bind("<Configure>", fit_scroll)
    canvas.bind("<Configure>", fit_scroll)
    root.bind_all("<MouseWheel>", wheel)
    root.mainloop()


if __name__ == "__main__":
    main()
