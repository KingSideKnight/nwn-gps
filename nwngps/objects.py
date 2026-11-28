"""Enumerate the objects of the current area (map pins, doors) without full scans."""
import struct
import time

from . import layout as L

# Share of the area's objects a table must resolve to be the live one. A wrong base can still
# resolve one object (another pointer to its hash node), but next to none of the rest.
MIN_SHARE_WITH_PLAYER = 0.05  # it knows us: a little of the area is enough (most may be out of view)
MIN_SHARE = 0.5               # it doesn't (e.g. no player id yet)


class ObjectTable:
    """The client's id -> object hash table."""

    def __init__(self, mem, base):
        self.mem, self.base = mem, base

    def lookup(self, oid):
        key = oid & 0x7FFFFFFF
        n = self.mem.u64(self.base + (key % L.OBJTABLE_BUCKETS) * 8)
        hops = 0
        while n and hops < 64:
            if self.mem.u32(n + L.NODE_KEY) == key:
                return self.mem.u64(n + L.NODE_OBJ)
            n = self.mem.u64(n + L.NODE_NEXT)
            hops += 1
        return None

    @classmethod
    def locate(cls, mem, area, player_id=None, log=print, max_candidates=24):
        """Find the table from live objects of `area` (doors, placeables, creatures): one pass
        for their vtables, one for pointers to them (the table's hash nodes), one for pointers
        to those nodes (the buckets, which give the table base). Three reads of memory,
        whatever the number of candidates.

        The area's id list also holds objects the client has dropped from its table (out of
        view), so no single object is trusted: our own creature (player_id) is always there and
        goes first, and a table is accepted only if it resolves a fair share of the area."""
        kinds = ("CNWCDoor", "CNWCPlaceable", "CNWCCreature")
        ids = set(area_ids(mem, area))
        if player_id:
            ids.add(player_id)
        if not ids:
            return None
        log("locating object table (one-time scan)...")
        t0 = time.time()
        player, others = None, []
        for obj, _vt in mem.scan_ptrs(mem.base + L.VTABLES[k] for k in kinds):
            if mem.u64(obj + L.OBJ_AREA) != area:
                continue
            oid = mem.u32(obj + L.OBJ_ID)
            if oid is None or oid not in ids:
                continue
            if oid == player_id and player is None:
                player = obj
            elif len(others) < max_candidates:
                others.append(obj)
            if player is not None and len(others) >= max_candidates:
                break
        candidates = ([player] if player else []) + others
        keys = {}
        for obj in candidates:
            oid = mem.u32(obj + L.OBJ_ID)
            if oid is not None:
                keys[obj] = oid
        nodes = {}                                     # node -> the object it holds
        for ref, obj in mem.scan_ptrs(keys):
            node = ref - L.NODE_OBJ
            if mem.u32(node + L.NODE_KEY) == keys[obj] & 0x7FFFFFFF:
                nodes[node] = obj
        tried = set()
        for bref, node in mem.scan_ptrs(nodes):
            obj = nodes[node]
            oid = keys[obj]
            base = bref - ((oid & 0x7FFFFFFF) % L.OBJTABLE_BUCKETS) * 8
            if base in tried:
                continue
            tried.add(base)
            t = cls(mem, base)
            if t.lookup(oid) == obj and t.plausible(ids, player_id, found=oid):
                log(f"object table at 0x{base:x} ({time.time() - t0:.1f}s)")
                return t
        log(f"object table not found ({len(candidates)} candidate objects, {len(nodes)} nodes, "
            f"{time.time() - t0:.1f}s)")
        return None

    def coverage(self, ids, sample=200):
        """Fraction of the given object ids this table resolves (spread over the whole list)."""
        ids = sorted(ids)
        if not ids:
            return 0.0
        step = max(1, len(ids) // sample)
        picked = ids[::step][:sample]
        return sum(1 for i in picked if self.lookup(i)) / len(picked)

    def plausible(self, ids, player_id=None, found=None):
        """Is this the live table for an area with these ids? Out-of-view objects are missing
        from it, so a share is enough; a wrong base resolves almost none. Only objects other
        than us and `found` (the one the base was worked out from) count."""
        others = set(ids) - {player_id, found}
        share = self.coverage(others)
        if player_id and self.lookup(player_id):
            return share >= MIN_SHARE_WITH_PLAYER and share > 0
        return share >= MIN_SHARE


def _exo_list(mem, addr):
    b = mem.read(addr, 16)
    if not b:
        return 0, 0
    p, n, _cap = struct.unpack("<Qii", b)
    return p, max(0, min(n, 100000))


def area_ids(mem, area):
    p, n = _exo_list(mem, area + L.AREA_OBJECT_IDS)
    raw = mem.read(p, n * 4) if p and n else b""
    return struct.unpack(f"<{len(raw)//4}I", raw) if raw else ()


def vec3(mem, addr):
    b = mem.read(addr, 12)
    return struct.unpack("<fff", b) if b and len(b) == 12 else (0.0, 0.0, 0.0)


def map_pins(mem, area):
    vt = mem.base + L.VTABLES["CNWCMapPin"]
    p, n = _exo_list(mem, area + L.AREA_PINS)
    raw = mem.read(p, n * 8) if p and n else b""
    out = []
    for pin in struct.unpack(f"<{len(raw)//8}Q", raw) if raw else ():
        if mem.u64(pin) == vt:
            out.append({"kind": "pin", "name": mem.exostring(pin + L.PIN_TEXT), "tag": None,
                        "pos": vec3(mem, pin + L.OBJ_POS)})
    return out


def doors(mem, area, table):
    vt = mem.base + L.VTABLES["CNWCDoor"]
    out = []
    for oid in area_ids(mem, area):
        o = table.lookup(oid)
        if o and mem.u64(o) == vt:
            out.append({"kind": "door", "name": mem.exostring(o + L.DOOR_NAME),
                        "tag": mem.exostring(o + L.DOOR_TAG), "pos": vec3(mem, o + L.OBJ_POS)})
    return out
