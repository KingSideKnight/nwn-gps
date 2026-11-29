"""Group members on the maps: read from the party bar, only those in your area, drawn as dots,
and off entirely with the "show_party" setting or when the party bar's layout doesn't check out."""
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nwngps import config, layout as L, panel, session as S, settings_window as SW  # noqa: E402

MOD = 0x140000000
HEAP = 0x10000000
AREA, OTHER_AREA = HEAP + 0x1000, HEAP + 0x2000
BAR, LIST = HEAP + 0x10000, HEAP + 0x20000
PANELS = HEAP + 0x30000          # one 0x400 block per member panel
CRES = HEAP + 0x40000            # one 0x100 block per creature
VT_CRE = MOD + L.VTABLES["CNWCCreature"]
VT_BAR = MOD + L.PARTY_VTABLES["CPanelPartyBar"]
VT_MEMBER = MOD + L.PARTY_VTABLES["CPanelPartyMember"]


class FakeMem:
    def __init__(self, size=0x80000):
        self.base, self.data = MOD, bytearray(size)
        self.static = {}                      # reads inside the game module (the G_PARTY_BAR static)

    def read(self, addr, size):
        if addr in self.static:
            return struct.pack("<Q", self.static[addr])[:size]
        o = addr - HEAP
        if o < 0 or o + size > len(self.data):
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


class Table:
    def __init__(self):
        self.objs = {}

    def lookup(self, oid):
        return self.objs.get(oid)


US_ID = 0xFFFFFED8


def world(members):
    """members: (id, kind, area, (x, y)) - kind "player" or "associate" (of the first player).
    Returns (session, our creature)."""
    m, t = FakeMem(), Table()
    m.static[MOD + L.G_PARTY_BAR] = BAR
    m.put(BAR, "<Q", VT_BAR)
    m.put(BAR + L.BAR_MEMBERS, "<Qii", LIST, len(members), 16)
    us = CRES + 0xF00
    m.put(us, "<Q", VT_CRE)
    m.put(us + L.OBJ_AREA, "<Q", AREA)
    t.objs[US_ID] = us
    first_player = None
    for i, (oid, kind, area, pos) in enumerate(members):
        pnl, cre = PANELS + i * 0x400, CRES + i * 0x100
        m.put(LIST + i * 8, "<Q", pnl)
        m.put(pnl, "<Q", VT_MEMBER)
        m.put(pnl + L.MEMBER_ID, "<I", oid)
        if kind == "player":
            first_player = first_player or pnl
            m.put(pnl + L.MEMBER_PARENT, "<Q", BAR)
        else:
            m.put(pnl + L.MEMBER_PARENT, "<Q", first_player)
        if area is not None:                      # None: not in the client's object table at all
            m.put(cre, "<Q", VT_CRE)
            m.put(cre + L.OBJ_AREA, "<Q", area)
            m.put(cre + L.OBJ_POS, "<fff", *pos, 0.0)
            t.objs[oid] = cre
    s = S.Session(log=lambda *a: None)
    s.mem, s.table, s.vt, s.party_ok = m, t, {"CNWCCreature": VT_CRE}, True
    return s, us


class ReadParty(unittest.TestCase):
    def test_members_and_associates_in_this_area(self):
        s, us = world([(0xFFFFFED7, "player", AREA, (90.8, 65.1)),
                       (0x80047459, "associate", AREA, (91.3, 66.1))])
        self.assertEqual(s._party(AREA, us), (("player", 90.8, 65.1), ("associate", 91.3, 66.1)))

    def test_members_elsewhere_are_left_out(self):
        s, us = world([(0xFFFFFED7, "player", OTHER_AREA, (1.0, 2.0)),   # in the table, other area
                       (0xFFFFFED6, "player", None, (0, 0)),             # not known to the client
                       (0xFFFFFED5, "player", AREA, (5.0, 6.0))])
        self.assertEqual(s._party(AREA, us), (("player", 5.0, 6.0),))

    def test_never_lists_you(self):
        s, us = world([(US_ID, "player", AREA, (0, 0))])
        s.table.objs[US_ID] = us
        self.assertEqual(s._party(AREA, us), ())

    def test_no_bar_or_a_wrong_one_reads_nothing(self):
        s, us = world([(0xFFFFFED7, "player", AREA, (1.0, 1.0))])
        s.mem.put(BAR, "<Q", 0x1234)                     # not a CPanelPartyBar
        self.assertEqual(s._party(AREA, us), ())
        s.mem.static[MOD + L.G_PARTY_BAR] = 0            # no bar (main menu, loading)
        self.assertEqual(s._party(AREA, us), ())

    def test_a_misread_list_size_reads_nothing(self):
        s, us = world([(0xFFFFFED7, "player", AREA, (1.0, 1.0))])
        s.mem.put(BAR + L.BAR_MEMBERS + 8, "<i", 100000)
        self.assertEqual(s._party(AREA, us), ())

    def test_layout_check_covers_the_party_classes(self):
        # the classes are checked separately: a mismatch turns group markers off, not the GPS
        self.assertEqual(set(L.PARTY_VTABLES), {"CPanelPartyBar", "CPanelPartyMember"})
        self.assertFalse(set(L.PARTY_VTABLES) & set(L.VTABLES))


def snap(party):
    return S.Snapshot("IN_GAME", t=0, world="w", server="S", module="m", area="a", area_name="A",
                      tileset="t", size=(8, 8), pos=(40.0, 40.0, 0), facing=(0, 1, 0), area_ptr=0, party=party)


def me_pixels(img, box):
    crop = img.crop(box).convert("RGB")
    me = panel.ME[:3]
    px = crop.load()
    return sum(1 for x in range(crop.width) for y in range(crop.height)
               if sum(abs(a - b) for a, b in zip(px[x, y], me)) < 40)


class DrawParty(unittest.TestCase):
    def spot(self, x, y, r=6):
        """Panel pixels around world (x, y) on an 80 m area's mini map (whole area shown)."""
        side = panel.MAP_SIZE - 20
        px = panel.MAP_RECT[0] + x * side / 80
        py = panel.MAP_RECT[1] + (80 - y) * side / 80
        return (round(px - r), round(py - r), round(px + r), round(py + r))

    def test_dots_where_the_members_stand(self):
        box = self.spot(10, 10)
        without = panel.render(snap(()), None, [], (8, 8))
        with_party = panel.render(snap((("player", 10.0, 10.0),)), None, [], (8, 8))
        self.assertEqual(me_pixels(without, box), 0)
        self.assertGreater(me_pixels(with_party, box), 10)

    def test_associates_are_smaller(self):
        a = me_pixels(panel.render(snap((("associate", 10.0, 10.0),)), None, [], (8, 8)), self.spot(10, 10))
        p = me_pixels(panel.render(snap((("player", 10.0, 10.0),)), None, [], (8, 8)), self.spot(10, 10))
        self.assertGreater(a, 0)
        self.assertLess(a, p)


class Setting(unittest.TestCase):
    def test_on_by_default(self):
        self.assertIs(config.DEFAULTS["show_party"], True)

    def test_settings_window_saves_it(self):
        base = config.load_settings()
        form = {"hotkeys": dict(config.DEFAULT_HOTKEYS), "game_dir": "", "user_dir": "", "death_areas": "fugue",
                "check_updates": True, "dm_mode": False}
        out, _ = SW.validate(dict(form, show_party=False), base)
        self.assertIs(out["show_party"], False)
        out, _ = SW.validate(form, dict(base, show_party=False))      # not on the form: kept
        self.assertIs(out["show_party"], False)


if __name__ == "__main__":
    unittest.main()
