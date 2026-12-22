"""The Arelith Resource Gathering Helper stays off, and stays on Arelith."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import struct  # noqa: E402
from nwngps import config, gathering, layout as L, panel, session as S, settings_window as SW  # noqa: E402
from nwngps.session import Snapshot, world_from  # noqa: E402


class Enabled(unittest.TestCase):
    def test_off_by_default(self):
        self.assertFalse(config.DEFAULTS["arelith_gathering"])
        self.assertFalse(gathering.enabled(config.DEFAULTS, "nwnarelith.com"))

    def test_only_on_arelith(self):
        on = {"arelith_gathering": True}
        arelith = world_from("http://nwsync.nwnarelith.com", "Arelith")
        self.assertTrue(gathering.enabled(on, arelith))
        for other in (world_from("https://anphillia.pw/nwsync", "Ravenloft"), "unknown", None):
            self.assertFalse(gathering.enabled(on, other))
        self.assertFalse(gathering.enabled(None, arelith))

    def test_settings_window_saves_it(self):
        values = {"hotkeys": dict(config.DEFAULT_HOTKEYS), "game_dir": "", "user_dir": "",
                  "death_areas": "fugue", "check_updates": True, "dm_mode": False, "arelith_gathering": True}
        out, problems = SW.validate(values, config.load_settings())
        self.assertEqual(problems, [])
        self.assertTrue(out["arelith_gathering"])
        values.pop("arelith_gathering")
        out, _ = SW.validate(values, dict(config.load_settings(), arelith_gathering=False))
        self.assertFalse(out["arelith_gathering"])     # a form without it keeps what was saved



class Classify(unittest.TestCase):
    def test_arelith_nodes(self):
        # names and models from scans in the Cordor Farmlands and its coal mines
        c = gathering.classify
        self.assertEqual(c("Herb (Lady's Tear)", "K10"), ("herb", "Lady's Tear"))
        self.assertEqual(c("Herb (Sassone)", "bush_001"), ("herb", "Sassone"))
        self.assertEqual(c("Bush (Cotton)", "K10"), ("herb", "Cotton"))
        self.assertEqual(c("Moonflower", "K10"), ("herb", "Moonflower"))
        self.assertEqual(c("Resource (Coal)", "C05"), ("ore", "Coal"))
        self.assertEqual(c("Resource (Sand)", "X0_PEB"), ("ore", "Sand"))
        self.assertEqual(c("Mineral Deposit (Garnet)", "crys_grnt"), ("gem", "Garnet"))
        # from the node logs (2026-12-20): ore veins and lumber trees
        self.assertEqual(c("Ore Vein (Copper)", "ore_brass"), ("ore", "Copper"))
        self.assertEqual(c("Ore Vein (Gold)", "ore_steel"), ("ore", "Gold"))
        self.assertEqual(c("Tree (Softwood)", "M08"), ("wood", "Softwood"))
        self.assertEqual(c("Tree (Hardwood)", "tree_t01"), ("wood", "Hardwood"))
        self.assertEqual(c("Strychnine Tree", "tree_o03"), ("herb", "Strychnine"))

    def test_everything_else_is_left_alone(self):
        for name, model in (("Juniper Berry Bush", "URN02"), ("Enchanted Peace Hybird Tea Rose", "URN02"),
                            ("Scarecrow", "F08"), ("Torch Bracket", "torch_001"), ("Xvart Shaman", "ones"),
                            ("", "K10"), (None, None), ("Resource", "C05"), ("x" * 100, "K10"),
                            ("Tree, Apple, Medium", "tree_a02"), ("Fallen Timber", "X0_TIM"),
                            ("Orc Shaman", "ones")):
            self.assertIsNone(gathering.classify(name, model), name)


MOD, HEAP = 0x140000000, 0x10000000
AREA = HEAP + 0x100


class FakeMem:
    """Placeables at HEAP + 0x1000 * i, their names / models as C strings after them."""
    def __init__(self):
        self.base, self.data = MOD, bytearray(0x40000)

    def read(self, addr, size):
        o = addr - HEAP
        return bytes(self.data[o:o + size]) if 0 <= o and o + size <= len(self.data) else None

    def u64(self, addr):
        b = self.read(addr, 8)
        return struct.unpack("<Q", b)[0] if b else None

    def u32(self, addr):
        b = self.read(addr, 4)
        return struct.unpack("<I", b)[0] if b else None

    def exostring(self, addr):
        p = self.u64(addr)
        b = self.read(p, 64) if p else None
        return b.split(b"\0", 1)[0].decode("latin-1") if b else None

    def put(self, addr, fmt, *v):
        struct.pack_into(fmt, self.data, addr - HEAP, *v)


class Table:
    def __init__(self, objs):
        self.objs = objs

    def lookup(self, oid):
        return self.objs.get(oid)


def session_with(placeables, loaded=None):
    """placeables: (name, model, (x, y), area); loaded: the ids the game has loaded (default all)."""
    m, objs, ids = FakeMem(), {}, []
    vt = MOD + L.VTABLES["CNWCPlaceable"]
    for i, (name, model, (x, y), area) in enumerate(placeables):
        o, oid = HEAP + 0x1000 * (i + 1), 0x100 + i
        m.put(o, "<Q", vt)
        m.put(o + L.OBJ_AREA, "<Q", area)
        m.put(o + L.OBJ_POS, "<fff", x, y, 0.0)
        for off, text in ((L.PLC_NAME, name), (L.PLC_MODEL, model)):
            at = o + 0x800 + off
            m.put(o + off, "<Q", at)
            m.data[at - HEAP:at - HEAP + len(text) + 1] = text.encode() + b"\0"
        ids.append(oid)
        if loaded is None or i in loaded:
            objs[oid] = o
    lst = HEAP + 0x30000
    m.put(AREA + L.AREA_OBJECT_IDS, "<Qii", lst, len(ids), len(ids))
    for i, oid in enumerate(ids):
        m.put(lst + 4 * i, "<I", oid)
    s = S.Session(log=lambda *_: None)
    s.mem, s.vt, s.table = m, {"CNWCPlaceable": vt}, Table(objs)
    return s


class ReadNodes(unittest.TestCase):
    PLACES = [("Resource (Coal)", "C05", (117.5, 79.0), AREA), ("Mineral Deposit (Garnet)", "crys_grnt", (81.0, 87.3), AREA),
              ("Brazier", "I05", (72.6, 100.2), AREA), ("Herb (Harnak)", "K10", (5.0, 5.0), HEAP + 0x200)]

    def test_nodes_in_this_area(self):
        s = session_with(self.PLACES)
        self.assertEqual(s._nodes(AREA), (("ore", "Coal", 117.5, 79.0), ("gem", "Garnet", 81.0, 87.3)))

    def test_only_what_the_game_has_loaded(self):
        s = session_with(self.PLACES, loaded={1})          # the coal is out of range
        self.assertEqual(s._nodes(AREA), (("gem", "Garnet", 81.0, 87.3),))

    def test_read_at_most_every_second(self):
        s = session_with(self.PLACES)
        first = s._nodes(AREA, "mine", (80, 80))
        s.table.objs[0x102] = s.table.objs[0x101]           # would read differently now
        self.assertIs(s._nodes(AREA, "mine", (80, 80)), first)   # cached

    def again(self, s, resref, here):
        s.nodes_read = (None, 0.0, ())                       # skip the once-a-second wait
        return s._nodes(AREA, resref, here)

    def test_dropped_far_away_stays_for_the_visit(self):
        # the game drops a node 50-130 m away whenever it likes: keep showing it
        s = session_with(self.PLACES)
        both = self.again(s, "mine", (90, 85))
        s.table.objs.pop(0x100)                              # the coal, 28 m away... dropped
        self.assertEqual(self.again(s, "mine", (60, 85)), both)   # now 58 m away: still shown

    def test_missing_up_close_was_picked(self):
        s = session_with(self.PLACES)
        self.again(s, "mine", (90, 85))
        s.table.objs.pop(0x101)                              # the garnet, ~9 m away, is gone
        self.assertIn("Garnet", [n[1] for n in self.again(s, "mine", (85, 85))])   # one read: maybe a hiccup
        self.assertEqual([n[1] for n in self.again(s, "mine", (85, 85))], ["Coal"])

    def test_forgotten_on_leaving_the_area(self):
        s = session_with(self.PLACES)
        self.again(s, "mine", (90, 85))
        s.table.objs.clear()
        self.assertEqual(self.again(s, "mine2", (90, 85)), ())     # same area object, another area

    def test_visit_summary_logged_on_leaving(self):
        s = session_with(self.PLACES)
        lines = []
        s.log = lines.append
        self.again(s, "mine", (90, 85))
        self.assertEqual(lines, [])                          # nothing until you leave
        del s.table.objs[0x101]                              # garnet mined, standing next to it
        self.again(s, "mine", (81, 87))
        self.again(s, "mine", (81, 87))
        s.table.objs.clear()                                 # another area: nothing here
        self.again(s, "mine2", (0, 0))
        self.assertEqual(lines[0], "nodes: mine: 2 found: gem 1 (Garnet x1); ore 1 (Coal x1); 1 picked")
        self.assertEqual(lines[1], "nodes: mine: other placeables: Brazier [I05] x1")
        self.again(s, "mine3", (0, 0))
        self.assertEqual(lines[2], "nodes: mine2: 0 found; 0 picked")


class Draw(unittest.TestCase):
    def test_nodes_on_the_mini_map_in_their_colours(self):
        snap = Snapshot("IN_GAME", t=0, world="nwnarelith.com", server="S", module="m", area="a", area_name="A",
                        tileset="t", size=(8, 8), pos=(40, 40, 0), facing=(0, 1, 0), area_ptr=0)
        snap.nodes = (("gem", "Garnet", 20.0, 60.0), ("herb", "Harnak", 60.0, 20.0))
        img = panel.render(snap, None, [], snap.size, None).convert("RGB")
        px = [img.getpixel((x, y)) for x in range(img.width) for y in range(img.height)]
        gem = sum(1 for r, g, b in px if b > 180 and r > 120 and g < 0.75 * r)     # purple
        herb = sum(1 for r, g, b in px if g > 110 and g > r + 40 and g > b + 60)  # green
        self.assertGreater(gem, 10)
        self.assertGreater(herb, 10)
        snap.nodes = ()
        img = panel.render(snap, None, [], snap.size, None).convert("RGB")
        px = [img.getpixel((x, y)) for x in range(img.width) for y in range(img.height)]
        self.assertEqual(sum(1 for r, g, b in px if b > 180 and r > 120 and g < 0.75 * r), 0)


if __name__ == "__main__":
    unittest.main()
