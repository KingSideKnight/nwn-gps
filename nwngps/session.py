"""Resilient view of the game: survives the game not running, menus, loading
screens, relogs, server changes and game restarts.

States:
  NO_GAME   nwmain.exe not running (keeps retrying)
  MENU      game running, no module (main menu, character select, connecting)
  LOADING   module present but area or character not readable yet
  IN_GAME   area + character position readable

`Session.poll()` returns a Snapshot; call it a few times a second.
"""
import ipaddress
import math
import struct
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

from . import gathering, objects
from . import layout as L
from .memory import GameMemory

NO_GAME, MENU, LOADING, IN_GAME = "NO_GAME", "MENU", "LOADING", "IN_GAME"
UNSUPPORTED = "UNSUPPORTED"   # game build whose memory layout we don't know: read nothing, inject nothing
APP_MANAGER_EXPORT = b"?g_pAppManager@@3PEAVCAppManager@@EA"


@dataclass
class Snapshot:
    state: str
    t: float = field(default_factory=time.time)
    world: str = None        # e.g. "nwnarelith.com" (from NWSync URL) or module name
    server: str = None       # e.g. "ARE_CitiesAndPlanes"
    module: str = None
    area: str = None         # resref
    area_name: str = None
    tileset: str = None
    size: tuple = None
    pos: tuple = None
    facing: tuple = None
    area_ptr: int = None
    nwsync: str = None       # the server's NWSync URL (where its custom content comes from)
    note: str = None         # while LOADING: what we're waiting for, if it's us (see nav.state_text)
    party: tuple = ()        # your group in this area, not you: ((kind, x, y), ...), kind "player" / "associate"
    nodes: tuple = ()        # gathering nodes around you (Arelith helper): ((kind, label, x, y), ...)


def find_export(mem, name):
    """RVA of an exported symbol, read from the running module's export table."""
    pe = mem.u32(mem.base + 0x3C)
    exp_rva = mem.u32(mem.base + pe + 24 + 112)
    if not exp_rva:
        return None
    d = mem.read(mem.base + exp_rva, 40)
    nnames, afun, anames, aords = struct.unpack_from("<IIII", d, 24)
    names = mem.read(mem.base + anames, nnames * 4)
    lo, hi = 0, nnames - 1
    while lo <= hi:                                   # export names are sorted: binary search
        mid = (lo + hi) // 2
        n = (mem.read(mem.base + struct.unpack_from("<I", names, mid * 4)[0], 128) or b"").split(b"\0", 1)[0]
        if n == name:
            ordinal = struct.unpack("<H", mem.read(mem.base + aords + mid * 2, 2))[0]
            return mem.u32(mem.base + afun + ordinal * 4)
        lo, hi = (mid + 1, hi) if n < name else (lo, mid - 1)
    return None


def check_layout(mem, vtables=None):
    """(ok, detail): do our vtable addresses still belong to the classes we expect (RTTI)?"""
    bad = []
    for cls, rva in (L.VTABLES if vtables is None else vtables).items():
        col = mem.u64(mem.base + rva - 8)
        td_rva = mem.u32(col + 12) if col else None
        name = mem.cstr(mem.base + td_rva + 0x10, 64) if td_rva else None
        if name != f".?AV{cls}@@":
            bad.append(cls)
    return (not bad, ", ".join(bad))


def world_from(nwsync_url, module_name):
    """Which map a server gets, from where it serves its NWSync content.
    nwsync.nwnarelith.com -> nwnarelith.com (linked servers on one site share a map).
    The path and a non-default port count too, because one site can host several servers'
    content: anphillia.pw/nwsync is not anphillia.pw. An address without a name keeps all of
    it: 142.44.138.113:81."""
    try:
        u = urlparse(nwsync_url) if nwsync_url else None
        host, port = (u.hostname, u.port) if u else (None, None)
    except ValueError:                       # a malformed port
        host, port = None, None
    if not host:
        return (module_name or "unknown").lower()
    try:
        ipaddress.ip_address(host)
        site = f"[{host}]" if ":" in host else host
    except ValueError:
        site = ".".join(host.split(".")[-2:])
    if port and port not in (80, 443):
        site += f":{port}"
    return site + u.path.rstrip("/").lower()


PROPS_EVERY = 3.0       # seconds between reads of the area's placed objects
MAX_PROPS = 5000        # never keep more than this many


class _Search:
    def __init__(self, mem):
        self.mem, self.table, self.done, self.close_mem = mem, None, False, False


class Session:
    def __init__(self, log=print):
        self.log = log
        self.mem = None
        self.table = None
        self.table_area = None
        self.next_locate = 0.0
        self.state = None
        self.lock = threading.Lock()
        self.search = None           # the background search for the object table (a _Search)
        self.read_party = True       # read your group's positions (the "show_party" setting)
        self.read_nodes = False      # read gathering nodes (the "arelith_gathering" setting; Arelith only)
        self.read_props = False      # read placed objects, for paths to go round (see _props)
        self.props_read = (None, 0.0, ())   # (area, when, props): read at most every PROPS_EVERY s
        self.nodes_read = (None, 0.0, ())   # (area, when, nodes): read at most every READ_EVERY s

    # --- attach / detach --------------------------------------------------
    def _attach(self):
        try:
            self.mem = GameMemory()
            self.vt = {k: self.mem.base + v for k, v in L.VTABLES.items()}
            self.table = None
            self.log(f"attached to nwmain.exe pid {self.mem.pid}")
            ok, detail = check_layout(self.mem)
            self.party_ok, bad = check_layout(self.mem, L.PARTY_VTABLES)
            if not self.party_ok:
                self.log(f"party bar layout changed ({bad}): group markers off")
            am = find_export(self.mem, APP_MANAGER_EXPORT)
            self.app_manager_rva = am or L.G_APP_MANAGER
            if am and am != L.G_APP_MANAGER:
                self.log(f"g_pAppManager moved to 0x{am:x} (game update?)")
            self.unsupported = None if ok else (
                "This game version isn't supported yet (memory layout changed: " + detail + "). "
                "The GPS stays off; please check for an update.")
            if self.unsupported:
                self.log(self.unsupported)
            return True
        except (RuntimeError, OSError) as e:
            if "Access is denied" in str(e):
                self.log("can't read the game: it is running as administrator; start it normally")
            self.mem = None
            return False

    def _detach(self):
        if self.mem:
            with self.lock:
                search, self.search = self.search, None
                if search and not search.done:
                    search.close_mem = True              # still reading: it closes the handle
                else:
                    self.mem.close()
        self.mem, self.table = None, None
        self.known_bases = []

    def close(self):
        self._detach()

    def _alive(self):
        # process gone? (reads of the module header fail once it exits)
        return self.mem and self.mem.read(self.mem.base, 2) == b"MZ"

    # --- reading ------------------------------------------------------------
    def _internal(self):
        m = self.mem
        p = m.u64(m.base + getattr(self, "app_manager_rva", L.G_APP_MANAGER))
        for off in L.CHAIN_CLIENT_INTERNAL:
            p = m.u64(p + off) if p else None
        return p

    def _creature(self, table, pid):
        cre = table.lookup(pid) if table and pid else None
        return cre if cre and self.mem.u64(cre) == self.vt["CNWCCreature"] else None

    def _player(self, inn, area):
        """Our creature, via the player id and the object table. The table moves on a server
        transfer or relog; finding it again takes a scan of the game's memory (~10 s), which
        runs in the background so the GPS keeps drawing meanwhile."""
        m = self.mem
        pid = m.u32(inn + L.INTERNAL_PLAYER_ID)
        if self.table:
            cre = self._creature(self.table, pid)
            if cre:
                return cre
            if not self.table.plausible(objects.area_ids(m, area), pid):
                self.log("object table moved (server transfer or relog)")
                self.known_bases = getattr(self, "known_bases", []) + [self.table.base]
                self.table = None
        if not self.table:
            self._collect_locate()
        if not self.table:
            for base in reversed(getattr(self, "known_bases", [])[-4:]):   # a table seen before: instant
                t = objects.ObjectTable(m, base)
                if self._creature(t, pid) and t.plausible(objects.area_ids(m, area), pid):
                    self.log(f"object table back at 0x{base:x}")
                    self.table = t
                    break
        if not self.table:
            if self.search is None and time.time() >= self.next_locate:
                self.search = _Search(m)
                threading.Thread(target=self._locate, args=(self.search, area, pid),
                                 name="locate", daemon=True).start()
            return None
        return self._creature(self.table, pid)

    def _locate(self, search, area, pid):
        try:
            table = objects.ObjectTable.locate(search.mem, area, player_id=pid, log=self.log)
        except Exception as e:                       # a half-loaded area, or the game closing
            self.log(f"object table search failed: {e!r}")
            table = None
        with self.lock:
            search.table, search.done = table, True
            if search.close_mem:                     # detached meanwhile: close it now we're done
                search.mem.close()

    def _collect_locate(self):
        """Take the result of a finished background search, if any."""
        with self.lock:
            search = self.search
            if search is None or not search.done:
                return
            self.search = None
        self.table = search.table
        # back off 5 s, 10 s, 20 s ... up to 30 s while it keeps failing
        self.locate_fails = 0 if self.table else getattr(self, "locate_fails", 0) + 1
        self.next_locate = time.time() + min(30.0, 5.0 * 2 ** max(0, self.locate_fails - 1))

    @property
    def locating(self):
        return self.search is not None

    def _read(self):
        m = self.mem
        inn = self._internal()
        mod = m.u64(inn + L.INTERNAL_MODULE) if inn else None
        if not mod or m.u64(mod) != self.vt["CNWCModule"]:
            return Snapshot(MENU)
        module = m.exostring(mod + L.MODULE_NAME)
        if not module:
            return Snapshot(MENU)
        nwsync = m.exostring(mod + L.MODULE_NWSYNC_URL)
        s = Snapshot(LOADING, module=module,
                     server=m.exostring(mod + L.MODULE_SERVER_NAME) or module,
                     world=world_from(nwsync, module), nwsync=nwsync)
        area = m.u64(mod + L.MODULE_CURRENT_AREA)
        if not area or m.u64(area) != self.vt["CNWCArea"]:
            return s
        rr = lambda off: (m.read(area + off, 16) or b"").split(b"\0", 1)[0].decode("latin-1")
        s.area, s.tileset, s.area_ptr = rr(L.AREA_RESREF), rr(L.AREA_TILESET), area
        s.area_name = m.exostring(area + L.AREA_NAME)
        s.size = (m.u32(area + L.AREA_WIDTH), m.u32(area + L.AREA_HEIGHT))
        cre = self._player(inn, area)
        if not cre or m.u64(cre + L.OBJ_AREA) != area:
            if self.locating:
                s.note = "locating"
            return s
        b = m.read(cre + L.OBJ_POS, 24)
        if not b:
            return s
        s.pos = tuple(round(v, 2) for v in struct.unpack_from("<fff", b, 0))
        s.facing = tuple(round(v, 3) for v in struct.unpack_from("<fff", b, 12))
        s.state = IN_GAME
        if self.read_party and getattr(self, "party_ok", False):
            s.party = self._party(area, cre)
        if gathering.enabled({"arelith_gathering": self.read_nodes}, s.world):
            s.nodes = self._nodes(area, s.area, s.pos)
        if getattr(self, "read_props", False):
            s.props = self._props(area, s.area, s.pos)
        return s

    def _props(self, area, resref, here):
        """The placed objects in this area, scenery included: a sorted tuple of (appearance, x, y,
        facing x, facing y), for walkmesh.Paths.set_props. As with gathering nodes (_nodes), ones
        the game loaded earlier this visit and dropped since are kept, unless one is missing right
        near you: a door blown up, a crate smashed. The same tuple comes back until something
        changes. Forgotten when you leave the area; nothing is saved."""
        was, when, props = self.props_read
        now = time.time()
        if was == resref and now - when < PROPS_EVERY:
            return props
        m, vt, loaded = self.mem, self.vt["CNWCPlaceable"], set()
        for oid in objects.area_ids(m, area):
            o = self.table.lookup(oid) if self.table else None
            b = m.read(o, L.PLC_APPEARANCE + 2) if o else None
            if (not b or len(b) != L.PLC_APPEARANCE + 2 or struct.unpack_from("<Q", b)[0] != vt
                    or struct.unpack_from("<Q", b, L.OBJ_AREA)[0] != area):
                continue
            x, y, _z, fx, fy, _fz = struct.unpack_from("<6f", b, L.OBJ_POS)
            if all(math.isfinite(v) for v in (x, y, fx, fy)):
                loaded.add((struct.unpack_from("<H", b, L.PLC_APPEARANCE)[0], round(x, 2), round(y, 2),
                            round(fx, 3), round(fy, 3)))
            if len(loaded) >= MAX_PROPS:
                break
        if was == resref:
            loaded |= {p for p in props if p not in loaded
                       and math.dist(here[:2], p[1:3]) > gathering.GONE_RANGE}
        new = tuple(sorted(loaded))
        self.props_read = (resref, now, props if was == resref and new == props else new)
        return self.props_read[2]

    def _nodes(self, area, resref=None, here=None):
        """Gathering nodes in this area (see gathering.py): the ones the game has loaded, plus the
        ones it has loaded earlier this visit and dropped since. The game loads a node when you
        come within LOAD_RANGE but drops it any time later, 50-130 m away (measured), so without
        this they'd come and go at random. A remembered node that's missing when you're well
        inside LOAD_RANGE on two reads running was picked or despawned: forgotten. All of it is
        forgotten when you leave the area; nothing is saved. Re-read every READ_EVERY seconds.
        `area` is the area object (the client reuses one for every area: `resref` tells them apart)."""
        key = resref or area
        was, when, nodes = getattr(self, "nodes_read", (None, 0.0, ()))
        now = time.time()
        if was == key and now - when < gathering.READ_EVERY:
            return nodes
        if getattr(self, "nodes_area", None) != key:
            self._log_nodes()
            self.nodes_area, self.nodes_seen, self.nodes_missing = key, {}, {}
            self.nodes_log = {"found": {}, "picked": 0, "other": {}}
        seen, missing, stats = self.nodes_seen, self.nodes_missing, self.nodes_log
        m, vt, loaded = self.mem, self.vt["CNWCPlaceable"], set()
        for oid in objects.area_ids(m, area):
            o = self.table.lookup(oid) if self.table else None
            if not o or m.u64(o) != vt or m.u64(o + L.OBJ_AREA) != area:
                continue
            name, model = m.exostring(o + L.PLC_NAME), m.exostring(o + L.PLC_MODEL)
            hit = gathering.classify(name, model)
            if not hit:
                if name and len(stats["other"]) < 300:     # debug: spot node names we don't know
                    other = stats["other"].setdefault(f"{name} [{model}]", set())
                    other.add(oid)
                continue
            if hit:
                x, y, _z = objects.vec3(m, o + L.OBJ_POS)
                node = (hit[0], hit[1], round(x, 2), round(y, 2))
                k = (node[0], node[1], round(x), round(y))
                seen[k] = node
                stats["found"][k] = node
                loaded.add(k)
                missing.pop(k, None)
                if len(seen) >= gathering.MAX_NODES:
                    break
        if here is not None:
            for k in [k for k in seen if k not in loaded]:
                if math.dist(here[:2], seen[k][2:]) <= gathering.GONE_RANGE:
                    missing[k] = missing.get(k, 0) + 1
                    if missing[k] >= 2:
                        del seen[k], missing[k]
                        stats["picked"] += 1
                else:
                    missing.pop(k, None)
        self.nodes_read = (key, now, tuple(seen.values()))
        return self.nodes_read[2]

    def _log_nodes(self):
        """Debug: one log line per area visit with the gathering helper on: the nodes found
        (by kind and name), how many went missing up close (picked), and the other placeable
        names the game loaded, to spot node names classify() doesn't know. Log only."""
        stats, area = getattr(self, "nodes_log", None), getattr(self, "nodes_area", None)
        self.nodes_log = None
        if not stats or area is None or not hasattr(self, "log"):
            return
        found = list(stats["found"].values())
        kinds = {}
        for kind, label, _x, _y in found:
            kinds.setdefault(kind, {}).setdefault(label, 0)
            kinds[kind][label] += 1
        parts = [f"{kind} {sum(n.values())} (" + ", ".join(f"{lb} x{c}" for lb, c in sorted(n.items())) + ")"
                 for kind, n in sorted(kinds.items())]
        self.log(f"nodes: {area}: {len(found)} found" + (": " + "; ".join(parts) if parts else "")
                 + f"; {stats['picked']} picked")
        other = sorted(stats["other"].items(), key=lambda kv: (-len(kv[1]), kv[0]))
        if other:
            self.log(f"nodes: {area}: other placeables: "
                     + ", ".join(f"{n} x{len(ids)}" for n, ids in other[:40])
                     + (f" (+{len(other) - 40} more)" if len(other) > 40 else ""))

    def _party(self, area, us):
        """Your group members (and their summons, companions...) standing in this area, from the
        party bar. Members elsewhere aren't in the object table or are in another area: skipped."""
        m = self.mem
        bar = m.u64(m.base + L.G_PARTY_BAR)
        if not bar or m.u64(bar) != m.base + L.PARTY_VTABLES["CPanelPartyBar"]:
            return ()
        b = m.read(bar + L.BAR_MEMBERS, 12)
        if not b:
            return ()
        p, n = struct.unpack("<Qi", b)
        if not p or not 0 < n <= L.PARTY_MAX:
            return ()
        raw = m.read(p, n * 8) or b""
        member_vt = m.base + L.PARTY_VTABLES["CPanelPartyMember"]
        out = []
        for panel in struct.unpack(f"<{len(raw) // 8}Q", raw):
            if not panel or m.u64(panel) != member_vt:
                continue
            oid = m.u32(panel + L.MEMBER_ID)
            cre = self._creature(self.table, oid)
            if not cre or cre == us or m.u64(cre + L.OBJ_AREA) != area:
                continue
            pos = m.read(cre + L.OBJ_POS, 8)
            if not pos:
                continue
            x, y = struct.unpack("<ff", pos)
            kind = "player" if m.u64(panel + L.MEMBER_PARENT) == bar else "associate"
            out.append((kind, round(x, 2), round(y, 2)))
        return tuple(out)

    def poll(self):
        if not self.mem and not self._attach():
            snap = Snapshot(NO_GAME)
        elif not self._alive():
            self._log_nodes()
            self.log("game exited")
            self._detach()
            snap = Snapshot(NO_GAME)
        elif getattr(self, "unsupported", None):
            snap = Snapshot(UNSUPPORTED)     # unknown game build: don't read anything
        else:
            try:
                snap = self._read()
            except (TypeError, struct.error):
                snap = Snapshot(LOADING)     # half-built objects during loads
        if snap.state != self.state:
            extra = f" ({snap.server}: {snap.area_name})" if snap.state == IN_GAME else ""
            self.log(f"state {self.state} -> {snap.state}{extra}")
            self.state = snap.state
        return snap
