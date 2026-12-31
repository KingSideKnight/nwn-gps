"""In-game GPS panel (works in exclusive fullscreen).

  python -m nwngps.ingame ["<destination>"]

In the game:
  Ctrl+Shift+F   destination picker (type to search, Up/Down, Enter, Esc)
  Ctrl+Shift+X   clear the destination (it also clears itself 10 s after you arrive)
  Ctrl+Shift+N   next route: step through the ways there (on foot, by ship, longer ones)
  Ctrl+Shift+G   show / hide the panel
  Ctrl+Shift+M   full-screen world map (press again or Esc to close; click a place to go there)
  Ctrl+Shift+E   export your map to Documents\\NWN GPS\\Exports (to share)
  Ctrl+Shift+I   import friends' maps from Documents\\NWN GPS\\Inbox (backs yours up first)
  Ctrl+Shift+W   map window on / off (the world map in its own window, e.g. on a second monitor)
  Ctrl+Shift + drag the panel with the left mouse button to move it (position is saved)

Loads the DLL from native/build into the running game (no game files change;
a content-hashed copy is loaded so rebuilds never collide with a loaded file),
publishes the panel image through shared memory, reads hotkey/picker events
back, and on Ctrl+C tells the DLL to unhook and unload itself. If this program
dies, the DLL hides the panel after 3 s. Re-injects if the game restarts, and
replaces an older DLL version that is still loaded.
"""
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import math
import mmap
import shutil
import struct
import sys
import threading
import time
from pathlib import Path

from . import maps, panel, walkmesh, worldmap
from .resources import Resources
from .db import DATA_DIR, Store
from .hud import ROUTE_FILE, read_target, resolve_target, set_target
from .memory import k32, modules
from .nav import Navigator
from .fullmap import FullMap, frame_size
from .picker import (EV_CHAR, EV_CLEAR, EV_EXPORT, EV_FULLMAP, EV_IMPORT, EV_KEY, EV_LABELS, EV_MAPCLICK,
                     EV_MAPKEY, EV_MOVED, EV_OPEN, EV_PICKCLICK, EV_ROUTE, EV_TOGGLE, EV_WINDOW, Picker, remember)
from . import share

TOAST_SECONDS = 8.0
INBOX_CHECK_EVERY = 10.0
UPDATE_LOOK_EVERY = 60.0     # seconds between looks at update.json until we've told you once
SETTINGS_LOOK_EVERY = 2.0    # seconds between looks at settings.json's modification time

SUGGEST_NEAR = 15.0      # metres: a map pin this close names a place you save where you stand
POIS_CHECK_EVERY = 1.0   # seconds between checks for pins / doors the recorder just saved
AUTO_CLEAR_AFTER = 3.5    # seconds standing at the destination before it clears itself
KEY_NAMES = {0x0D: "Enter", 0x1B: "Esc", 0x26: "Up", 0x28: "Down", 0x08: "Backspace", 0x2E: "Delete",
             0x09: "Tab", 0x21: "PgUp", 0x22: "PgDn", 0x24: "Home", 0x23: "End"}
from urllib.parse import urlparse

from .session import IN_GAME, UNSUPPORTED, Session

BUILD = Path(__file__).resolve().parent.parent / "native" / "build"
RUNTIME = DATA_DIR / "runtime"
DLL_PREFIX = "nwngps_gl"
DLL_VERSION = 3

SHM_NAME = "nwngps_overlay_v3"
MAGIC = 0x5350474E
MAX_W, MAX_H, HDR = 2048, 2048, 2048
SHM_SIZE = HDR + MAX_W * MAX_H * 4
LEGACY_SHM = [("nwngps_overlay", 192 + 640 * 1024 * 4),          # v1 DLL
              ("nwngps_overlay_v2", 2048 + 640 * 1024 * 4)]      # v2 DLL
FLAG_VISIBLE, FLAG_UNLOAD, FLAG_FULLSCREEN = 1, 2, 4
O_SEQ, O_W, O_H, O_OFFX, O_OFFY, O_ANCHOR, O_FLAGS = 8, 12, 16, 20, 24, 28, 32
O_STATE, O_FRAMES, O_VIEW_W, O_VIEW_H = 36, 40, 44, 48
O_DLLVER, O_CAPTURING, O_EVHEAD, O_MSG, O_EVENTS = 52, 56, 60, 64, 192
O_MAP_INPUT = 1336       # int32 running totals: mouse drag x, y (pixels), wheel (120 per notch)
O_PANEL_DRAG = 1348      # int32 x, y drag since the press (pixels), uint32 1 while held (DLL v5)
O_MAP_RECT = 1360        # uint32 x, y, w, h of the mini map inside the panel (we write it)
O_PY_STATE = 1384        # uint32 PY_STATE_VALID | picker open, uint32 events read when written (DLL v7)
PY_STATE_VALID = 0x100
SNAP_BACK = 0.25         # seconds the mini map takes to glide back to you after a drag
VK_ESCAPE, VK_LEFT, VK_UP, VK_RIGHT, VK_DOWN, VK_HOME = 0x1B, 0x25, 0x26, 0x27, 0x28, 0x24
ZOOM_IN_KEYS, ZOOM_OUT_KEYS = (0x6B, 0xBB), (0x6D, 0xBD)        # numpad / main-row + and -
PAN_KEYS = {VK_LEFT: (-1, 0), VK_RIGHT: (1, 0), VK_UP: (0, 1), VK_DOWN: (0, -1)}
EV_RING = 64
STATES = {0: "unloaded", 1: "attached", 2: "hooked", 3: "drawing", 9: "error"}

PROCESS_INJECT = 0x0002 | 0x0400 | 0x0008 | 0x0020 | 0x0010
k32.VirtualAllocEx.restype = ctypes.c_void_p
k32.VirtualAllocEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wt.DWORD, wt.DWORD]
k32.VirtualFreeEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wt.DWORD]
k32.WriteProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                   ctypes.POINTER(ctypes.c_size_t)]
k32.CreateRemoteThread.restype = wt.HANDLE
k32.CreateRemoteThread.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                                   ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
k32.GetModuleHandleW.restype = wt.HMODULE
k32.GetProcAddress.restype = ctypes.c_void_p
k32.GetProcAddress.argtypes = [wt.HMODULE, ctypes.c_char_p]


def log(m):
    print(time.strftime("%H:%M:%S"), m, flush=True)


def our_modules(pid):
    """Names of our DLLs currently loaded in the game ([] if the game is gone or still starting)."""
    return [n.lower() for n, _ in modules(pid) if n.lower().startswith(DLL_PREFIX)]


def runtime_dirs():
    """Folders to load the DLL from, best first: the app's own folder, then Documents\\NWN GPS.
    (Never AppData\\Local: packaged apps get it redirected, and the game can't see the file.)"""
    from .config import SHARE_DIR, app_dir
    return list(dict.fromkeys([app_dir() / "runtime", SHARE_DIR / "runtime", RUNTIME]))


def dll_source():
    from .config import bundle_dir
    builds = [p for p in (bundle_dir() / "nwngps_gl.dll",            # packaged release
                          BUILD / "nwngps_gl_new.dll", BUILD / "nwngps_gl.dll") if p.exists()]
    if not builds:
        sys.exit("nwngps_gl.dll is missing (developers: run native\\build.cmd)")
    return max(builds, key=lambda p: p.stat().st_mtime)


def runtime_dll(folder=None):
    """The newest build copied to <folder>/nwngps_gl-<hash>.dll (the file actually loaded; the hash
    means a rebuild never has to overwrite a file the game holds). None if folder isn't writable."""
    src = dll_source()
    data = src.read_bytes()
    digest = hashlib.sha1(data).hexdigest()[:10]
    folder = folder or runtime_dirs()[0]
    dst = folder / f"{DLL_PREFIX}-{digest}.dll"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        # Never trust a file by its name: it gets loaded into the game, so its bytes must be ours.
        if not dst.exists() or hashlib.sha256(dst.read_bytes()).digest() != hashlib.sha256(data).digest():
            tmp = dst.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(dst)
        if hashlib.sha256(dst.read_bytes()).digest() != hashlib.sha256(data).digest():
            return None
    except OSError:
        return None          # e.g. a tampered copy is in use and can't be replaced: skip this folder
    return dst


def inject(pid, dll_path):
    """LoadLibraryW(dll_path) inside the game via a remote thread."""
    h = k32.OpenProcess(PROCESS_INJECT, False, pid)
    if not h:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        path = str(dll_path).encode("utf-16-le") + b"\0\0"
        mem = k32.VirtualAllocEx(h, None, len(path), 0x3000, 0x04)
        k32.WriteProcessMemory(h, mem, path, len(path), None)
        load = k32.GetProcAddress(k32.GetModuleHandleW("kernel32.dll"), b"LoadLibraryW")
        t = k32.CreateRemoteThread(h, None, 0, load, mem, 0, None)
        if not t:
            raise ctypes.WinError(ctypes.get_last_error())
        k32.WaitForSingleObject(t, 10000)
        code = wt.DWORD()
        k32.GetExitCodeThread(t, ctypes.byref(code))
        k32.CloseHandle(t)
        k32.VirtualFreeEx(h, mem, 0, 0x8000)
        # The exit code is only the low 32 bits of the HMODULE, which can be 0 for a loaded module:
        # the module list is the reliable answer.
        return code.value != 0 or Path(dll_path).name.lower() in our_modules(pid)
    finally:
        k32.CloseHandle(h)


UI_FILE = DATA_DIR / "ui.json"
ANCHORS = ["top-right", "top-left", "bottom-right", "bottom-left"]
# Default: bottom-right, raised clear of NWN's compass in that corner (drag to fine-tune).
DEFAULT_POS = {"anchor": 2, "off_x": 16, "off_y": 230}


def load_position():
    try:
        p = json.loads(UI_FILE.read_text())
        return {k: int(p[k]) for k in DEFAULT_POS}
    except (OSError, ValueError, KeyError, TypeError):
        return dict(DEFAULT_POS)


def load_ui():
    try:
        ui = json.loads(UI_FILE.read_text())
        return ui if isinstance(ui, dict) else {}
    except (OSError, ValueError):
        return {}


def save_ui(**changes):
    """Merge into ui.json (panel position, pin names on / off)."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UI_FILE.write_text(json.dumps({**load_ui(), **changes}))


def save_position(pos):
    save_ui(**pos)


class Shm:
    def __init__(self):
        self.m = mmap.mmap(-1, SHM_SIZE, tagname=SHM_NAME)
        struct.pack_into("<II", self.m, 0, MAGIC, DLL_VERSION)
        self.set_position(load_position())
        self.set_flags(FLAG_VISIBLE)
        self.ev_tail = self.u32(O_EVHEAD)
        struct.pack_into("<IIII", self.m, O_MAP_RECT, *panel.MAP_RECT)
        self.set_picker_open(False)

    def panel_drag(self):
        """((x, y) pixels the mini map has been dragged since the press, held?) from the DLL."""
        x, y, held = struct.unpack_from("<iiI", self.m, O_PANEL_DRAG)
        return (x, y), bool(held)

    def set_position(self, pos):
        struct.pack_into("<iiI", self.m, O_OFFX, pos["off_x"], pos["off_y"], pos["anchor"])

    def position(self):
        off_x, off_y, anchor = struct.unpack_from("<iiI", self.m, O_OFFX)
        return {"anchor": anchor, "off_x": off_x, "off_y": off_y}

    def map_input(self):
        """(drag x, drag y, wheel) running totals from the DLL (old DLLs leave them 0)."""
        return struct.unpack_from("<iii", self.m, O_MAP_INPUT)

    def u32(self, off):
        return struct.unpack_from("<I", self.m, off)[0]

    def set_flags(self, f):
        struct.pack_into("<I", self.m, O_FLAGS, f)

    def flags(self):
        return self.u32(O_FLAGS)

    def publish(self, img):
        w, h = img.size
        if not (0 < w <= MAX_W and 0 < h <= MAX_H):
            raise ValueError(f"frame {w}x{h} exceeds the shared buffer")
        seq = self.u32(O_SEQ)
        seq = seq + 1 if seq % 2 == 0 else seq
        struct.pack_into("<I", self.m, O_SEQ, seq)
        struct.pack_into("<II", self.m, O_W, w, h)
        self.m[HDR:HDR + w * h * 4] = img.tobytes()
        struct.pack_into("<I", self.m, O_SEQ, seq + 1)

    def events(self):
        head = self.u32(O_EVHEAD)
        if head - self.ev_tail > EV_RING:
            self.ev_tail = head - EV_RING
        out = []
        while self.ev_tail < head:
            t, code, mods, _ = struct.unpack_from("<IIII", self.m, O_EVENTS + (self.ev_tail % EV_RING) * 16)
            out.append((t, code, mods))
            self.ev_tail += 1
        return out

    def set_picker_open(self, is_open):
        """Tell the DLL whether the picker is open, as of every event read so far: it keeps the
        keyboard exactly while it is (Enter on "Save ..." keeps it open; a click can close it).
        State first, then the count, so the DLL never pairs a new count with an old state."""
        struct.pack_into("<I", self.m, O_PY_STATE, PY_STATE_VALID | (1 if is_open else 0))
        struct.pack_into("<I", self.m, O_PY_STATE + 4, self.ev_tail & 0xFFFFFFFF)

    def status(self):
        msg = bytes(self.m[O_MSG:O_MSG + 128]).split(b"\0", 1)[0].decode(errors="replace")
        return self.u32(O_STATE), self.u32(O_FRAMES), msg, self.u32(O_DLLVER)

    def close(self):
        struct.pack_into("<II", self.m, O_PY_STATE, 0, 0)    # the DLL decides on Enter / Esc again
        self.m.close()


class MapPan:
    """Where the mini map is looking: dragged away while the button is held, then a short glide
    back to following you."""

    def __init__(self):
        self.offset, self.released, self.held = (0, 0), None, False   # released: (offset at release, when)

    @property
    def active(self):
        """Being dragged or gliding back: worth redrawing quickly."""
        return self.held or self.offset != (0, 0)

    def update(self, drag, held, now):
        self.held = held
        if held:
            self.offset, self.released = drag, None
        elif self.offset != (0, 0) and self.released is None:
            self.released = (self.offset, now)
        if self.released:
            (x, y), t = self.released
            f = 1 - (now - t) / SNAP_BACK
            if f <= 0:
                self.offset, self.released = (0, 0), None
            else:
                f = f * f                              # ease out: fast at first, settling on you
                self.offset = (round(x * f), round(y * f))
        return self.offset


def unload_old(pid, shm):
    """Ask any loaded copy of our DLL (v1 or older v2) to unload; wait until it's gone."""
    shm.set_flags(FLAG_UNLOAD)
    legacy = []
    for name, size in LEGACY_SHM:      # older DLL versions listen on their own shared memory
        try:
            m = mmap.mmap(-1, size, tagname=name)
            flags = struct.unpack_from("<I", m, 32)[0]
            struct.pack_into("<I", m, 32, flags | FLAG_UNLOAD)
            legacy.append(m)
        except OSError:
            pass
    for _ in range(60):
        if not our_modules(pid):
            break
        time.sleep(0.1)
    for m in legacy:
        m.close()
    shm.set_flags(FLAG_VISIBLE)
    return not our_modules(pid)


class InGame:
    def __init__(self):
        self.store, self.session, self.shm = Store(), Session(log=log), Shm()
        self.nwsync_host = None
        self.picker = Picker(self.store)
        dll_source()                        # fail early and clearly if the DLL is missing
        self.next_inject, self.inject_fails = 0.0, 0
        self.nav, self.target, self.pois, self.pois_area = None, object(), [], None
        self.pois_checked = 0.0
        self.injected_pid, self.last_status, self.last_key, self.last_publish = None, None, None, 0.0
        self.visible = True
        self.arrived_at = None
        self.maps, self.map_img = None, None
        self.paths = walkmesh.Paths(log)        # the way on foot inside the area you're in
        self.fullmap, self.fullmap_r, self.last_img = False, None, None
        self.pin_labels = load_ui().get("pin_labels", True) is not False
        self.map_input = (0, 0, 0)            # last drag / wheel totals seen from the DLL
        self.pan = MapPan()                    # dragging the mini map to look around
        self.toast = None                      # (text, kind, expires_at)
        self.inbox_n, self.inbox_checked = 0, 0.0
        self.jobs = share.Jobs(self.store.world, self.notify)
        share.ensure_folders()
        from . import config
        self.settings, self.settings_mtime, self.settings_looked = config.load_settings(), None, 0.0
        self.update_told, self.update_looked = False, 0.0
        self.load_hotkeys()
        self.pub_lock, self.stopping = threading.Lock(), False
        threading.Thread(target=self.heartbeat, name="heartbeat", daemon=True).start()

    def publish(self, img):
        with self.pub_lock:
            if not self.stopping:
                self.shm.publish(img)
                self.last_publish = time.time()

    def load_pois(self, area):
        """The area's pins and doors, re-read only when the recorder (another process) changed them."""
        self.pois_checked = time.time()
        version = self.store.pois_version(area)
        if version != getattr(self, "pois_version", None):
            self.pois = self.store.area_pois(area)
            self.pois_version = version
            # pins into buildings, caves and dungeons are blue, as on the full map; its world map
            # says exactly which those are when it's built and current, else the tilesets do
            fm = getattr(self, "fullmap_r", None)
            world = fm.world if fm and fm.world is not None and fm.built_version == fm.version() else None
            try:
                worldmap.mark_indoor(self.pois, worldmap.off_map(
                    self.store, getattr(self, "maps", None), {p.get("leads_to") for p in self.pois}, world))
            except Exception as e:       # colours only: never stop the panel over them
                log(f"indoor pins: {e!r}")

    def heartbeat(self):
        """Re-send the last frame while the main loop is busy. The DLL hides the panel after 3 s
        without an update (so a dead GPS never leaves a stale panel); one-off work such as the
        object-table scan at login (7 s seen) or a big world-map build must not trip that."""
        while not self.stopping:
            time.sleep(0.5)
            img = self.last_img
            if img is not None and time.time() - self.last_publish > 1.0:
                try:
                    self.publish(img)
                except (ValueError, OSError):
                    pass

    def load_hotkeys(self):
        """Hotkeys from settings.json -> the DLL's key table and the panel legend."""
        from . import config, hotkeys
        hk = hotkeys.resolve(config.load_settings()["hotkeys"], warn=log)
        for at, table in hotkeys.table_bytes(hk):
            self.shm.m[at:at + len(table)] = table
        panel.set_legend(hotkeys.legend_rows(hk), {a: v[2] for a, v in hk.items()})
        self.hotkey_text = ", ".join(f"{v[2]} {hotkeys.LABELS[a].lower()}" for a, v in hk.items())

    def tell_update(self):
        """Once per session: a newer release is out (the launcher's daily check wrote update.json)."""
        if self.update_told or time.time() - self.update_looked < UPDATE_LOOK_EVERY:
            return
        self.update_looked = time.time()
        from . import updates
        found = updates.available() if self.settings.get("check_updates", True) else None
        if found:
            self.update_told = True
            self.notify(f"NWN GPS {found[0]} is available - the NWN GPS window has the link", "info")

    def settings_changed(self):
        """Settings saved (Settings window or by hand) while running: apply the hotkeys now."""
        from . import config
        if time.time() - self.settings_looked < SETTINGS_LOOK_EVERY:
            return
        self.settings_looked = time.time()
        try:
            mtime = config.SETTINGS_FILE.stat().st_mtime
        except OSError:
            return
        if mtime == self.settings_mtime:
            return
        old_keys = self.settings["hotkeys"]
        self.settings_mtime, self.settings = mtime, config.load_settings()
        if self.settings["hotkeys"] != old_keys:     # (the game folder being remembered also saves the file)
            self.load_hotkeys()
            self.last_key = None                      # redraw the legend
            log("settings changed: hotkeys reloaded")
            self.notify("Settings saved - new keys are active", "ok")

    def toggle_map_window(self):
        """Ctrl+Shift+W: the map window (a separate part of NWN GPS) on / off, saved in settings.json."""
        from . import config
        s = config.load_settings()
        s["map_window"] = not s.get("map_window")
        config.save_settings(s)
        log(f"hotkey: map window {'on' if s['map_window'] else 'off'}")
        self.notify("Map window on" if s["map_window"] else "Map window off", "info")

    def notify(self, text, kind="info"):
        """On-screen message in the panel (called from background jobs too)."""
        self.toast = (text, kind, time.time() + TOAST_SECONDS)
        self.inbox_checked = 0.0               # an import may have emptied the inbox
        log(f"message: {text}")

    def current_toast(self):
        t = self.toast
        return (t[0], t[1]) if t and time.time() < t[2] else None

    def apply_flags(self):
        """Visible when the panel is on, or the picker / full map is open; full screen for the map."""
        f = FLAG_VISIBLE if (self.visible or self.picker.open or self.fullmap) else 0
        if self.fullmap and not self.picker.open:
            f |= FLAG_FULLSCREEN
        self.shm.set_flags(f)

    def ensure_dll(self, pid):
        """Load our DLL into the game (once per game process). On failure, retry with backoff -
        never every frame."""
        if time.time() < self.next_inject:
            return False
        loaded = our_modules(pid)
        want = f"{DLL_PREFIX}-{hashlib.sha1(dll_source().read_bytes()).hexdigest()[:10]}.dll"
        if want in loaded:
            log(f"{want} already loaded; reusing it")
            self.injected_pid = pid
            return True
        if loaded:
            log(f"replacing loaded {', '.join(loaded)} with {want}")
            if not unload_old(pid, self.shm):
                log("old DLL did not unload yet (it unloads on the game's next frame); retrying shortly")
                self.next_inject = time.time() + 5
                return False
        for folder in runtime_dirs():
            dll = runtime_dll(folder)
            if dll is None:
                continue
            log(f"loading {dll} into nwmain.exe pid {pid}")
            if inject(pid, dll):
                self.injected_pid, self.inject_fails = pid, 0
                return True
            log(f"  the game refused to load it from {folder}; trying the next folder")
        self.inject_fails += 1
        wait = min(60, 5 * 2 ** (self.inject_fails - 1))
        log(f"could not load the in-game panel (attempt {self.inject_fails}); retrying in {wait} s. "
            "Security software may be blocking it; the recorder keeps working.")
        self.next_inject = time.time() + wait
        return False

    def map_mouse(self):
        """Mouse drag / wheel on the open full map (running totals from the DLL)."""
        now = self.shm.map_input()
        dx, dy, wheel = (a - b for a, b in zip(now, self.map_input))
        self.map_input = now
        if dx or dy:
            # screen pixels -> pixels of the frame we render (the DLL scales it to the window)
            vw, vh = self.shm.u32(O_VIEW_W), self.shm.u32(O_VIEW_H)
            fw, fh = frame_size(vw, vh)
            self.fullmap_r.drag(dx * fw / (vw or fw), dy * fh / (vh or fh))
        if wheel:
            self.fullmap_r.zoom(wheel / 120)

    def map_click(self, sx, sy):
        """A click on the full map: go to the marker or spot under it (window pixels -> frame pixels)."""
        vw, vh = self.shm.u32(O_VIEW_W), self.shm.u32(O_VIEW_H)
        fw, fh = frame_size(vw, vh)
        pick = self.fullmap_r.pick_at(sx * fw / (vw or fw), sy * fh / (vh or fh))
        if pick is None:
            log(f"map click at {sx},{sy}: nothing there")
            return
        remember(pick)
        set_target(None, pick=pick)
        log(f"map click: destination {pick['name']} ({pick['kind']} in {pick['area']})")
        self.notify(f"Destination: {pick['name']}", "ok")

    def here(self):
        """Where you stand, for "Save where I'm standing": the area, position and a suggested
        name (a map pin within SUGGEST_NEAR metres, else the area's name). None if not in game."""
        snap = getattr(self, "snap", None)
        if snap is None or snap.state != IN_GAME or not snap.area or not snap.pos:
            return None
        x, y = snap.pos[0], snap.pos[1]
        z = snap.pos[2] if len(snap.pos) > 2 else 0.0
        pins = [p for p in (self.pois if self.pois_area == snap.area else [])
                if p["kind"] == "pin" and p["name"] and not p.get("gps")
                and math.hypot(p["x"] - x, p["y"] - y) <= SUGGEST_NEAR]
        near = min(pins, key=lambda p: math.hypot(p["x"] - x, p["y"] - y)) if pins else None
        suggest = near["name"] if near else self.store.area_name(snap.area)
        return {"area": snap.area, "x": round(x, 1), "y": round(y, 1), "z": z, "suggest": suggest}

    def save_place(self, place):
        try:
            self.store.save_place(place["area"], place["x"], place["y"], place["name"], z=place.get("z") or 0.0)
        except Exception as e:                      # a locked map file: tell the player, keep going
            log(f"saving place failed: {e!r}")
            self.notify(f"Couldn't save {place['name']}: {e}", "error")
            return
        log(f"saved place {place['name']!r} in {place['area']} at {place['x']},{place['y']}")
        self.notify(f"Saved: {place['name']}", "ok")
        self.pois_area = None                       # redraw the mini map with its star

    def remove_place(self, place):
        try:
            gone = self.store.remove_place(place["id"])
        except Exception as e:
            log(f"removing place failed: {e!r}")
            self.notify(f"Couldn't remove {place['name']}: {e}", "error")
            return
        self.picker.removed()
        log(f"removed saved place {place['name']!r}" if gone else f"saved place {place['id']} was already gone")
        self.notify(f"Removed: {place['name']}", "info")
        self.pois_area = None

    def handle_events(self):
        for t, code, _mods in self.shm.events():
            if t == EV_TOGGLE:
                self.visible = not self.visible
                self.apply_flags()
                log(f"hotkey: panel {'shown' if self.visible else 'hidden'}")
            elif t == EV_FULLMAP:
                self.fullmap = not self.fullmap
                if self.fullmap:
                    if self.maps is None:
                        self.maps = maps.Maps(Resources(self.nwsync_host))
                    self.fullmap_r = self.fullmap_r or FullMap(self.store, self.maps)
                    self.fullmap_r.pin_labels = self.pin_labels
                    self.fullmap_r.reset_view()          # opens on you; scroll / zoom from there
                    self.fullmap_r.rebuild()
                    self.pois_version = None             # re-colour the mini map's pins from it
                    self.map_input = self.shm.map_input()
                self.apply_flags()
                log(f"hotkey: full map {'open' if self.fullmap else 'closed'}")
            elif t == EV_MAPKEY and self.fullmap and self.fullmap_r:
                if code == VK_ESCAPE:
                    self.fullmap = False
                    self.apply_flags()
                    log("full map closed (Esc)")
                elif code == VK_HOME:
                    self.fullmap_r.reset_view()
                elif code in PAN_KEYS:
                    self.fullmap_r.pan(*PAN_KEYS[code])
                elif code in ZOOM_IN_KEYS + ZOOM_OUT_KEYS:
                    self.fullmap_r.zoom(1 if code in ZOOM_IN_KEYS else -1)
            elif t == EV_MAPCLICK and self.fullmap and self.fullmap_r:
                self.map_click(code & 0xFFFF, code >> 16)
            elif t == EV_LABELS:
                self.pin_labels = not self.pin_labels
                if self.fullmap_r:
                    self.fullmap_r.pin_labels = self.pin_labels
                save_ui(pin_labels=self.pin_labels)
                self.notify(f"Pin names {'on' if self.pin_labels else 'off'}", "info")
                log(f"hotkey: pin names {'on' if self.pin_labels else 'off'}")
            elif t == EV_WINDOW:
                self.toggle_map_window()
            elif t == EV_ROUTE:
                if self.nav:
                    self.nav.next_route()
                else:
                    self.notify("Choose a destination first", "info")
                log("hotkey: next route")
            elif t == EV_CLEAR:
                log("hotkey: clear destination")
                set_target(None)
            elif t == EV_EXPORT:
                log("hotkey: export map")
                self.notify("Exporting your map...", "info")
                self.jobs.export()
            elif t == EV_IMPORT:
                log("hotkey: import maps from inbox")
                self.jobs.import_inbox()
            elif t == EV_MOVED:
                pos = self.shm.position()
                save_position(pos)
                log(f"panel moved: {ANCHORS[pos['anchor']] if pos['anchor'] < 4 else pos['anchor']} "
                    f"+{pos['off_x']},{pos['off_y']} (saved)")
            elif t == EV_OPEN:
                self.picker.start(has_destination=self.nav is not None,
                                  dest=self.nav.dest if self.nav else None, here=self.here())
                self.apply_flags()
                log(f"picker opened ({len(self.picker.results)} entries)")
            elif t in (EV_CHAR, EV_KEY):
                if t == EV_KEY:
                    log(f"picker key {KEY_NAMES.get(code, hex(code))} (query {self.picker.query!r}, "
                        f"selected {self.picker.sel})")
                self.picker_result(self.picker.handle(t, code))
            elif t == EV_PICKCLICK:
                row = panel.picker_row_at(self.picker, code & 0xFFFF, code >> 16) if self.picker.open else None
                if row is not None:
                    log(f"picker click on row {row}")
                    self.picker_result(self.picker.click(row))
            else:
                log(f"unknown event {t} {code}")
        self.shm.set_picker_open(self.picker.open)

    def picker_result(self, res):
        if not res:
            return
        action, pick = res
        log(f"picker: {action}" + (f" {pick['name']}" if pick else ""))
        if action == "pick":
            set_target(None, pick=pick)
        elif action == "clear":
            set_target(None)
        elif action == "save":
            self.save_place(pick)
        elif action == "remove":
            self.remove_place(pick)
        self.apply_flags()

    def area_map(self, snap):
        """Tile-art map of the current area (from live memory, else the recorded layout); also
        tells the path finder which area you're in."""
        try:
            layout = maps.area_layout(self.store, self.session.mem, snap)
        except Exception as e:
            log(f"no tile layout for {snap.area}: {e!r}")
            layout = None
        self.paths.set_area(snap.area, layout, self.nwsync_host)
        try:
            if self.maps is None:
                self.maps = maps.Maps(Resources(self.nwsync_host))
        except Exception as e:
            log(f"map unavailable for {snap.area}: {e!r}")
            return None
        return maps.area_image(self.maps, self.store, self.session.mem, snap, log, layout=layout)

    def auto_clear(self, g):
        """Clear the destination once you've been there for a few seconds."""
        if g and g.status == "ARRIVED":
            self.arrived_at = self.arrived_at or time.time()
            g.line2 = f"Destination clears in {max(0, AUTO_CLEAR_AFTER - (time.time() - self.arrived_at)):.0f} s"
            if time.time() - self.arrived_at >= AUTO_CLEAR_AFTER:
                log("arrived; destination cleared")
                set_target(None)
                self.arrived_at = None
        else:
            self.arrived_at = None

    def update_target(self):
        tgt = read_target()
        if tgt != self.target:
            self.target = tgt
            dest = resolve_target(self.store, tgt)
            self.nav = Navigator(self.store, dest, self.paths, lead=ROUTE_FILE) if dest else None
            log(f"destination: {dest['name']} in {self.store.area_name(dest['area'])}" if dest
                else "destination cleared")

    def switch_world(self, snap):
        """Connected to a different server family: use its database and its NWSync content."""
        if snap.nwsync and not self.nwsync_host:
            self.nwsync_host = urlparse(snap.nwsync).hostname
        from .db import db_name
        if not snap.world or db_name(snap.world) == db_name(self.store.world):
            self.store.world = snap.world or self.store.world
            return
        log(f"world: {snap.world} (was {self.store.world})")
        self.store.close()
        self.store = Store(snap.world, server=snap.server)
        self.picker = Picker(self.store)
        self.jobs = share.Jobs(self.store.world, self.notify)
        self.nwsync_host = urlparse(snap.nwsync).hostname if snap.nwsync else None
        self.maps, self.map_img, self.fullmap_r = None, None, None
        self.pois_area, self.target = None, object()          # re-resolve the destination in this world
        self.pois_version = None

    def frame(self):
        self.session.read_party = self.settings.get("show_party", True) is not False
        self.session.read_props = True
        self.session.read_nodes = bool(self.settings.get("arelith_gathering"))   # Arelith only (session checks)
        self.paths.set_prefer_roads(self.settings.get("prefer_roads", True) is not False)
        snap = self.session.poll()
        if snap.state == UNSUPPORTED:
            if not getattr(self, "_unsupported_logged", False):
                log("unsupported game version: not loading anything into the game")
                self._unsupported_logged = True
            return
        if snap.world and snap.state != "NO_GAME":
            self.switch_world(snap)
        pid = self.session.mem.pid if self.session.mem else None
        if pid and pid != self.injected_pid and snap.state != "NO_GAME":
            self.ensure_dll(pid)
        self.snap = snap
        self.handle_events()
        self.update_target()
        if snap.state == IN_GAME and snap.area != self.pois_area:
            self.map_img = self.area_map(snap)   # first: it loads the tilesets load_pois reads
            self.load_pois(snap.area)
            self.pois_area = snap.area
        elif snap.state == IN_GAME and time.time() - self.pois_checked > POIS_CHECK_EVERY:
            self.load_pois(snap.area)         # the recorder saves an area's pins / doors after we arrive
        g = self.nav.update(snap) if self.nav else None
        said = self.nav.pop_said() if self.nav else None
        if said:
            self.notify(said, "info")
        self.auto_clear(g)
        if time.time() - self.inbox_checked > INBOX_CHECK_EVERY:
            self.inbox_n, self.inbox_checked = len(share.inbox_files()), time.time()
        self.settings_changed()
        if snap.state == IN_GAME:
            self.tell_update()
        toast = self.current_toast()
        full = self.fullmap and not self.picker.open and snap.state == IN_GAME
        pan = self.pan.update(*self.shm.panel_drag(), time.time()) if not full else (0, 0)
        # The recorder saves a new area / link / area map a moment after you arrive: redraw then.
        data = self.fullmap_r.refresh() if full and self.fullmap_r else None
        if full and self.fullmap_r:
            self.map_mouse()
        if self.picker.open:
            key = ("picker", self.picker.query, self.picker.sel, len(self.picker.results),
                   bool(self.picker.naming), self.picker.confirm)
        else:
            key = (full, data, full and self.store.places_version(), self.pin_labels, full and self.fullmap_r and self.fullmap_r.view_key(), toast, self.inbox_n, snap.state, snap.note, snap.area, len(self.pois),
                   tuple(round(v * 2) for v in snap.pos[:2]) if snap.pos else None,
                   tuple(round(v, 1) for v in snap.facing[:2]) if snap.facing else None,
                   tuple((k, round(x * 2), round(y * 2)) for k, x, y in getattr(snap, "party", None) or ()),
                   getattr(snap, "nodes", None) or (),
                   (g.status, g.line1, g.line2, g.route, round(g.distance or 0), g.target, len(g.path or ())) if g else None,
                   pan)
        if key != self.last_key:
            if self.picker.open:
                img = panel.render_picker(self.picker, self.store.area_name)
            elif full:
                size = frame_size(self.shm.u32(O_VIEW_W), self.shm.u32(O_VIEW_H))
                img = self.fullmap_r.render(size, snap, g, self.nav, self.map_img, toast)
            else:
                img = panel.render(snap, g, self.pois, snap.size, self.map_img, toast=toast, inbox=self.inbox_n,
                                   pan=pan)
            self.publish(img)
            self.last_img, self.last_key = img, key
        # (while the loop is busy, heartbeat() keeps the last frame alive)
        st = self.shm.status()
        if self.last_status is None or st[0] != self.last_status[0] or st[2] != self.last_status[2]:
            log(f"DLL v{st[3]}: {STATES.get(st[0], st[0])}  frames={st[1]}  {st[2]}")
            self.last_status = st

    def run(self):
        log(f"in-game GPS running (Ctrl+C to stop). In game: {self.hotkey_text}")
        try:
            while True:
                t0 = time.time()
                self.frame()
                quick = self.picker.open or self.pan.active
                time.sleep(max(0.0, (0.03 if quick else 0.1) - (time.time() - t0)))
        except KeyboardInterrupt:
            pass
        finally:
            if self.injected_pid:
                log("unloading the DLL from the game...")
                gone = unload_old(self.injected_pid, self.shm) if our_modules(self.injected_pid) else True
                self.shm.set_flags(FLAG_UNLOAD)   # in case it was minimised: unload on its next frame
                log("DLL unloaded" if gone else "DLL will unload on the game's next frame")
            with self.pub_lock:
                self.stopping = True
            self.shm.close()
            self.session.close()
            self.store.close()


def main():
    if any(a in ("-h", "--help", "/?") for a in sys.argv[1:]):
        print(__doc__)
        return
    from .single import single_instance
    single_instance("ingame")
    if len(sys.argv) > 1:
        set_target(" ".join(sys.argv[1:]))
    InGame().run()


if __name__ == "__main__":
    main()
