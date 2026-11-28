"""Finding the client's object table: it moves on every server transfer, and the area's id list
also names objects the client has dropped from the table (out of view). The search starts from
our own creature, checks the table against a share of the area, and runs in the background so
the GPS keeps drawing while it looks (~10 s on a live game)."""
import struct
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nwngps import layout as L, memory as M, objects as O, session as S  # noqa: E402

MOD = 0x140000000              # the game module's base (vtables are relative to it)
HEAP = 0x10000000              # one block of fake game memory
TABLE = HEAP + 0x100000        # 65536 buckets x 8 bytes
NODES = HEAP + 0x200000
OBJS = HEAP + 0x300000
AREA = HEAP + 0x1000
IDS = HEAP + 0x2000
INN = HEAP + 0x3000
PLAYER_ID = 0xFFFFFE6A


class FakeMem:
    """A flat block of bytes standing in for the game's private memory."""
    scan_ptrs = M.GameMemory.scan_ptrs

    def __init__(self, size=0x400000):
        self.base, self.data, self.closed = MOD, bytearray(size), False

    def regions(self, private_only=True):
        yield HEAP, len(self.data)

    def read(self, addr, size):
        o = addr - HEAP
        if self.closed or o < 0 or o + size > len(self.data):
            return None
        return bytes(self.data[o:o + size])

    def u64(self, addr):
        b = self.read(addr, 8)
        return struct.unpack("<Q", b)[0] if b else None

    def u32(self, addr):
        b = self.read(addr, 4)
        return struct.unpack("<I", b)[0] if b else None

    def put(self, addr, fmt, *v):
        struct.pack_into(fmt, self.data, addr - HEAP, *v)

    def close(self):
        self.closed = True


def build(in_view=6, out_of_view=10, table=TABLE, decoy=False):
    """An area whose id list has `out_of_view` doors first (in memory too, but not in the
    table), then our creature and `in_view` placeables that are in the table."""
    m = FakeMem()
    objs = []                                       # (kind, id, in table)
    for i in range(out_of_view):
        objs.append(("CNWCDoor", 0x8000E600 + i, False))
    objs.append(("CNWCCreature", PLAYER_ID, True))
    for i in range(in_view):
        objs.append(("CNWCPlaceable", 0x8000BE00 + i, True))
    ids = [oid for _, oid, _ in objs]
    m.put(AREA + L.AREA_OBJECT_IDS, "<Qii", IDS, len(ids), len(ids))
    m.put(IDS, f"<{len(ids)}I", *ids)
    m.put(INN + L.INTERNAL_PLAYER_ID, "<I", PLAYER_ID)
    addr, node = {}, NODES
    for n, (kind, oid, listed) in enumerate(objs):
        obj = OBJS + n * 0x400
        addr[oid] = obj
        m.put(obj, "<Q", MOD + L.VTABLES[kind])
        m.put(obj + L.OBJ_ID, "<I", oid)
        m.put(obj + L.OBJ_AREA, "<Q", AREA)
        if listed:
            key = oid & 0x7FFFFFFF
            m.put(node + L.NODE_KEY, "<I", key)
            m.put(node + L.NODE_OBJ, "<Q", obj)
            m.put(table + (key % L.OBJTABLE_BUCKETS) * 8, "<Q", node)
            if decoy:
                m.put(HEAP + 0x8000 + n * 8, "<Q", node)    # another pointer to the node (a wrong base)
            node += 0x20
    return m, addr


def quiet(*a):
    pass


class Locate(unittest.TestCase):
    def test_found_from_our_creature_when_the_first_objects_are_out_of_view(self):
        m, addr = build()
        t = O.ObjectTable.locate(m, AREA, player_id=PLAYER_ID, log=quiet)
        self.assertIsNotNone(t)
        self.assertEqual(t.base, TABLE)
        self.assertEqual(t.lookup(PLAYER_ID), addr[PLAYER_ID])

    def test_found_without_a_player_id_from_the_objects_in_view(self):
        m, _ = build(in_view=20, out_of_view=4)
        t = O.ObjectTable.locate(m, AREA, log=quiet)
        self.assertEqual(t.base if t else None, TABLE)

    def test_a_wrong_base_is_not_accepted(self):
        m, _ = build(decoy=True)
        t = O.ObjectTable.locate(m, AREA, player_id=PLAYER_ID, log=quiet)
        self.assertEqual(t.base, TABLE)

    def test_nothing_there(self):
        m, _ = build(in_view=0, out_of_view=0)
        m.put(AREA + L.AREA_OBJECT_IDS, "<Qii", 0, 0, 0)
        self.assertIsNone(O.ObjectTable.locate(m, AREA, player_id=None, log=quiet))
        m, _ = build()
        m.put(TABLE, f"<{L.OBJTABLE_BUCKETS}Q", *([0] * L.OBJTABLE_BUCKETS))   # no table at all
        self.assertIsNone(O.ObjectTable.locate(m, AREA, player_id=PLAYER_ID, log=quiet))

    def test_a_table_missing_most_of_the_area_still_counts_if_it_has_us(self):
        m, _ = build(in_view=2, out_of_view=30)
        t = O.ObjectTable(m, TABLE)
        ids = O.area_ids(m, AREA)
        self.assertLess(t.coverage(ids), 0.5)
        self.assertTrue(t.plausible(ids, PLAYER_ID))
        self.assertFalse(O.ObjectTable(m, TABLE + 8).plausible(ids, PLAYER_ID))

    def test_pointer_scan_with_and_without_numpy(self):
        m, addr = build()
        want = [addr[PLAYER_ID], MOD + L.VTABLES["CNWCDoor"]]
        fast = sorted(m.scan_ptrs(want))
        with mock.patch.dict(sys.modules, {"numpy": None}):
            slow = sorted(m.scan_ptrs(want))
        self.assertEqual(fast, slow)
        self.assertEqual(len([v for _, v in fast if v == MOD + L.VTABLES["CNWCDoor"]]), 10)
        self.assertEqual(list(m.scan_ptrs([])), [])


class Background(unittest.TestCase):
    def session(self, m):
        s = S.Session(log=quiet)
        s.mem, s.vt = m, {k: MOD + v for k, v in L.VTABLES.items()}
        return s

    def wait_for(self, s, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end:
            cre = s._player(INN, AREA)
            if cre:
                return cre
            time.sleep(0.01)
        return None

    def test_the_search_doesnt_hold_up_drawing(self):
        m, addr = build()
        go = threading.Event()
        real = O.ObjectTable.locate.__func__

        def slow(cls, *a, **kw):
            go.wait(5)
            return real(cls, *a, **kw)
        s = self.session(m)
        with mock.patch.object(O.ObjectTable, "locate", classmethod(slow)):
            t0 = time.time()
            self.assertIsNone(s._player(INN, AREA))
            self.assertIsNone(s._player(INN, AREA))
            self.assertLess(time.time() - t0, 0.5)              # returned at once, twice
            self.assertTrue(s.locating)
            go.set()
            self.assertEqual(self.wait_for(s), addr[PLAYER_ID])
        self.assertFalse(s.locating)

    def test_a_moved_table_is_found_again_and_an_old_one_reused(self):
        m, addr = build()
        s = self.session(m)
        self.assertEqual(self.wait_for(s), addr[PLAYER_ID])
        # server transfer: the table moves
        m.put(TABLE, f"<{L.OBJTABLE_BUCKETS}Q", *([0] * L.OBJTABLE_BUCKETS))
        moved = TABLE + 0x80000
        moved_m, _ = build(table=moved)
        m.data[:] = moved_m.data
        s.next_locate = 0
        self.assertEqual(self.wait_for(s), addr[PLAYER_ID])
        self.assertEqual(s.table.base, moved)
        # ... and back where it was before: no search needed
        back, _ = build()
        m.data[:] = back.data
        with mock.patch.object(O.ObjectTable, "locate", side_effect=AssertionError("searched")):
            self.assertEqual(s._player(INN, AREA), addr[PLAYER_ID])
        self.assertEqual(s.table.base, TABLE)

    def test_failures_back_off_and_a_reconnect_drops_a_late_result(self):
        m, _ = build()
        s = self.session(m)
        with mock.patch.object(O.ObjectTable, "locate", return_value=None):
            s._player(INN, AREA)
            end = time.time() + 2
            while s.locating and time.time() < end:
                s._player(INN, AREA)
                time.sleep(0.01)
        self.assertGreater(s.next_locate, time.time() + 3)      # waits before trying again
        self.assertIsNone(s._player(INN, AREA))
        self.assertFalse(s.locating)

        go = threading.Event()
        s2 = self.session(m)
        with mock.patch.object(O.ObjectTable, "locate", side_effect=lambda *a, **k: go.wait(5) and None):
            s2._player(INN, AREA)
            s2._detach()                                       # the game closed mid-search
            self.assertFalse(m.closed)                         # not closed under the search's feet
            go.set()
            end = time.time() + 2
            while not m.closed and time.time() < end:
                time.sleep(0.01)
            self.assertTrue(m.closed)                          # ... but closed once it's done


class Status(unittest.TestCase):
    def test_finding_your_character_is_shown(self):
        from nwngps.nav import state_text
        self.assertEqual(state_text(S.Snapshot(S.LOADING, note="locating")), "Finding your character...")
        self.assertEqual(state_text(S.Snapshot(S.LOADING)), "Loading...")
        self.assertEqual(state_text(None, "Starting..."), "Starting...")


if __name__ == "__main__":
    unittest.main()
