"""Paths on foot don't go where you can't: up or down a cliff that's next to walkable ground on the
map, through an unwalkable strip narrower than a grid cell, or through placed objects (rocks,
rubble in a tunnel), which are read from the game as they load."""
import math
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from nwngps import layout as L, session as S, walkmesh as W  # noqa: E402
from test_walkmesh import FLOOR, FakeRes, SET, wok  # noqa: E402


def mesh(quads):
    """An ASCII walkmesh of quads: (four (x, y, z) corners in order, material)."""
    verts, faces = [], []
    for corners, mat in quads:
        k = len(verts)
        verts += corners
        faces += [(k, k + 1, k + 2, mat), (k, k + 2, k + 3, mat)]
    return ("node aabb m\n" + f"  verts {len(verts)}\n" + "".join(f"    {x} {y} {z}\n" for x, y, z in verts)
            + f"  faces {len(faces)}\n" + "".join(f"    {a} {b} {c} 1 0 0 0 {m}\n" for a, b, c, m in faces)
            + "endnode\n").encode()


def flat(x0, y0, x1, y1, z=0.0, mat=1):
    return [(x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)], mat


# the west half 5 m above the east half, with an upright face between; a ramp down at the north end
CLIFF = mesh([flat(-5, -5, 0, 5, 5.0), flat(0, -5, 5, 3),
              ([(0, -5, 0), (0, 3, 0), (0, 3, 5), (0, -5, 5)], 7),
              ([(0, 3, 5), (5, 3, 0), (5, 5, 0), (0, 5, 5)], 1)])
SLIVER = mesh([flat(-5, -5, 0.1, 5), flat(0.1, -5, 0.2, 3, 0.0, 7), flat(0.1, 3, 0.2, 5), flat(0.2, -5, 5, 5)])
BRIDGE = mesh([flat(-5, -5, 5, 5, 1.0), flat(-0.6, -5, 0.6, 5, 0.0, 7)])      # the bank goes on under it
SLOPE = mesh([([(-5, -5, 0), (5, -5, 8), (5, 5, 8), (-5, 5, 0)], 1)])
PLC = b'2DA V2.0\n\n   Label StrRef ModelName\n0 "A crate" 1 PLC_BOX\n1 Grass **** plc_grass\n2 Gone **** ****\n'
BOX = mesh([([(-1, -3, 0), (1, -3, 0), (1, -3, 2), (-1, -3, 2)], 7), flat(-1, -3, 1, 3, 2.0, 7)])
ONE = [(0, 0, 0)]


def res(tile=FLOOR, rise=None, **over):
    files = {("t_floor", W.WOK): tile, ("placeables", W.TWODA): PLC, ("plc_box", W.PWK): BOX}
    if rise is not None:
        files[("tst01", "set")] = SET.replace(b"Interior=0\n", b"HasHeightTransition=1\nTransition=%d\n" % rise)
    return FakeRes({**files, **over})


class Cached(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        patch = mock.patch.object(W, "MAP_DIR", self.dir)
        patch.start()
        self.addCleanup(patch.stop)

    def grid(self, tile, tiles=ONE, w=1, rise=None):
        return W.Grids(res(tile, rise)).grid("tst01", w, len(tiles) // w, tiles)


def length(path):
    return sum(math.dist(a, b) for a, b in zip(path, path[1:]))


class Ground(Cached):
    def test_a_cliff_is_walked_round_by_its_ramp(self):
        grid = self.grid(CLIFF)
        self.assertTrue(grid.all())                                    # every cell itself is walkable
        for a, b in (((3.2, 1.2), (6.8, 1.2)), ((6.8, 1.2), (3.2, 1.2))):
            path = W.find_path(grid, a, b)
            self.assertGreater(max(y for _x, y in path), 7.9)
            self.assertGreater(length(path), 12)
            self.assertGreater(W.distances(grid, a, [b])[b], 12)

    def test_every_way_the_tile_is_turned(self):
        for turn in range(4):
            grid = self.grid(CLIFF, [(0, turn, 0)])
            c, s = math.cos(turn * math.pi / 2), math.sin(turn * math.pi / 2)
            a, b = [(5 + c * x - s * y, 5 + s * x + c * y) for x, y in ((-1.8, -3.8), (1.8, -3.8))]
            self.assertGreater(length(W.find_path(grid, a, b)), 12, turn)

    def test_an_unwalkable_strip_narrower_than_a_cell(self):
        grid = self.grid(SLIVER)
        self.assertTrue(grid.all())
        self.assertGreater(max(y for _x, y in W.find_path(grid, (3.2, 1.2), (6.8, 1.2))), 7.9)

    def test_whats_under_a_bridge_doesnt_close_it(self):
        z = W.ground_lines(W.parse_wok(BRIDGE), {1})[0]
        self.assertTrue((z == 1.0).all())
        for orient in range(4):
            self.assertTrue(W.tile_mask(W.parse_wok(BRIDGE), {1}, orient).all())

    def test_whats_level_or_above_does_close_it(self):
        floor = [(-5, -5, 5, -5, 5, 5, 1, 0, 0, 0), (-5, -5, 5, 5, -5, 5, 1, 0, 0, 0)]
        for z in (0.0, 2.0):
            over = [(*t[:6], 2, z, z, z) for t in floor]
            self.assertFalse(W.tile_mask(floor + over, {1}, 0).any())
            self.assertFalse(W.tile_mask(over + floor, {1}, 0).any())

    def test_a_steep_slope_is_still_a_way_up(self):
        self.assertEqual(len(W.find_path(self.grid(SLOPE), (1.2, 5.2), (8.8, 5.2))), 2)

    def test_height_steps_between_tiles(self):
        up = [(0, 0, 0), (0, 0, 1)]
        self.assertFalse(W.line_clear(self.grid(FLOOR, up, 2, rise=5), (18, 5), (22, 5)))
        self.assertTrue(W.line_clear(self.grid(FLOOR, [(0, 0, 1)] * 2, 2, rise=5), (18, 5), (22, 5)))
        self.assertFalse(W.line_clear(self.grid(FLOOR, up, 1, rise=5), (5, 18), (5, 22)))
        # up a slope onto the next tile's floor, 8 m higher: they meet
        r = res(SLOPE, 8, **{})
        r.files[("t_wall", W.WOK)] = FLOOR
        grid = W.Grids(r).grid("tst01", 2, 1, [(0, 0, 0), (1, 0, 1)])
        self.assertTrue(W.line_clear(grid, (2, 5), (30, 5)))

    def test_the_saved_grid_is_the_same(self):
        self.assertTrue((self.grid(CLIFF) == self.grid(CLIFF)).all())
        self.assertEqual(len(list(self.dir.glob(f"*.walk{W.GRID_VERSION}"))), 1)

    def test_nearest_spot_stays_on_this_side_of_the_cliff(self):
        grid = self.grid(mesh([flat(-5, -5, 0, 5, 5.0), flat(0, -5, 5, 5)]))
        self.assertLess(W.nearest_reachable(grid, (2, 5), (9.0, 3.0))[0], 10)
        self.assertIsNone(W.distances(grid, (2.0, 3.0), [(8.0, 3.0)])[(8.0, 3.0)])

    def test_a_silly_tile_height_is_ignored(self):
        self.assertEqual(W.tile_rise(b"[GENERAL]\nHasHeightTransition=1\nTransition=5\n"), 5.0)
        for bad in (b"Transition=1e9\n", b"Transition=1.2.3\n", b"Transition=99999\n", b"", None):
            self.assertEqual(W.tile_rise(bad), 0.0)


class Props(Cached):
    def setUp(self):
        super().setUp()
        self.grids = W.Grids(res())
        self.floor = self.grids.grid("tst01", 1, 1, ONE)

    def mask(self, *props):
        return self.grids.props_mask(self.floor.shape, props)

    def test_shapes_come_from_the_game_files(self):
        self.assertEqual(W.prop_models(PLC), {0: "plc_box", 1: "plc_grass"})
        self.assertEqual(W.prop_models(b"2DA V2.0\n\n Label\n0 x\n"), {})
        self.assertFalse(self.mask((1, 5.0, 5.0, 0.0, 1.0), (2, 5, 5, 0, 1), (99, 5, 5, 0, 1)).any())

    def test_turned_the_way_it_faces(self):
        north, east = self.mask((0, 5.0, 5.0, 0.0, 1.0)), self.mask((0, 5.0, 5.0, 1.0, 0.0))
        self.assertTrue(north[4, 10] and not north[10, 4])             # 2 m wide, 6 m long
        self.assertTrue(east[10, 4] and not east[4, 10])

    def test_nonsense_positions_are_skipped(self):
        for p in ((0, math.nan, 5, 0, 1), (0, 1e30, 5, 0, 1), (0, 5, 5, math.inf, 1)):
            self.assertFalse(self.mask(p).any())

    def test_the_path_goes_round(self):
        a, b = (2.2, 5.2), (7.8, 5.2)
        path, blocked = W.find_path_round(self.floor, self.mask((0, 5.0, 5.0, 0.0, 1.0)), a, b)
        self.assertFalse(blocked)
        self.assertGreater(length(path), 7.5)
        self.assertEqual(W.find_path_round(self.floor, None, a, b), (W.find_path(self.floor, a, b), False))

    def test_no_way_round_goes_through(self):
        wall = self.mask((0, 5.0, 3.0, 0.0, 1.0), (0, 5.0, 8.0, 0.0, 1.0))
        path, blocked = W.find_path_round(self.floor, wall, (2.2, 5.2), (7.8, 5.2))
        self.assertTrue(path and blocked)

    def test_a_goal_with_a_prop_on_it_is_reached(self):
        path, blocked = W.find_path_round(self.floor, self.mask((0, 8.0, 5.0, 0.0, 1.0)), (1.2, 5.2), (8.0, 5.0))
        self.assertTrue(path and not blocked)
        self.assertEqual(path[-1], (8.0, 5.0))

    def test_a_prop_that_loads_later_changes_the_path(self):
        p = W.Paths(log=lambda m: None, make_resources=lambda host: res())
        layout = ("tst01", 2, 1, ((0, 0, 0), (0, 0, 0)))
        a, b = (2.2, 5.2), (17.8, 5.2)
        p.set_area("a", layout)

        def walked(cond):
            end = time.time() + 5
            while time.time() < end:
                w = p.walk("a", a, b)
                if w and cond(w):
                    return w
                time.sleep(0.01)
        self.assertTrue(walked(lambda w: w.length < 15.7))
        p.set_props("a", ((0, 9.0, 5.0, 0.0, 1.0),))
        self.assertTrue(walked(lambda w: w.length > 16.0))
        p.want_here("a", a, [b])
        end = time.time() + 5
        while p.here_cost("a", b) is None and time.time() < end:
            time.sleep(0.01)
        self.assertLess(p.here_cost("a", b), 25)                       # round it, not W.BLOCKED_DETOUR more
        p.set_props("b", ((0, 9.0, 5.0, 0.0, 1.0),))                   # another area's: nothing to do with it
        self.assertTrue(walked(lambda w: True))


class FakeMem:
    """Placed objects as the client holds them: id -> (vtable, area, x, y, facing, appearance)."""

    def __init__(self, objs):
        self.objs = objs

    def read(self, o, n):
        vt, area, x, y, face, app = self.objs[o]
        b = bytearray(0x210)
        struct.pack_into("<Q", b, 0, vt)
        struct.pack_into("<Q", b, L.OBJ_AREA, area)
        struct.pack_into("<6f", b, L.OBJ_POS, x, y, 0.0, *face, 0.0)
        struct.pack_into("<H", b, L.PLC_APPEARANCE, app)
        return bytes(b[:n])


class Reading(unittest.TestCase):
    def setUp(self):
        self.s = S.Session(log=lambda m: None)
        self.s.vt = {"CNWCPlaceable": 7}
        self.objs = {1: (7, 50, 10.0, 10.0, (0.0, 1.0), 12), 2: (7, 50, 100.0, 10.0, (1.0, 0.0), 13),
                     3: (8, 50, 1.0, 1.0, (0.0, 1.0), 14), 4: (7, 51, 1.0, 1.0, (0.0, 1.0), 15)}
        self.s.mem = FakeMem(self.objs)
        self.s.table = SimpleNamespace(lookup=lambda oid: oid if oid in self.objs else None)
        patch = mock.patch.object(S.objects, "area_ids", lambda m, a: (1, 2, 3, 4, 5))
        patch.start()
        self.addCleanup(patch.stop)

    def read(self, area="a"):
        self.s.props_read = (self.s.props_read[0], 0.0, self.s.props_read[2])
        return self.s._props(50, area, (10.0, 12.0, 0.0))

    def test_placed_objects_of_this_area_only(self):
        got = self.read()
        self.assertEqual(got, ((12, 10.0, 10.0, 0.0, 1.0), (13, 100.0, 10.0, 1.0, 0.0)))
        self.assertIs(self.read(), got)                                # nothing changed: the same tuple

    def test_dropped_far_away_is_kept_gone_nearby_is_not(self):
        self.read()
        del self.objs[1], self.objs[2]
        self.assertEqual([p[0] for p in self.read()], [13])
        self.assertEqual(self.read("b"), ())                           # another area: forgotten


if __name__ == "__main__":
    unittest.main()
