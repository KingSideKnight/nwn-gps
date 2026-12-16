"""Random worlds with every awkward kind of crossing seen on real servers mixed in, built into
a world map and run through worldmap.check: nothing walked into may go missing, end up on a
map of its own, or lose its line. Each seed is a different world; a failure names its seed."""
import math
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nwngps import db as dbmod
from nwngps import worldmap


class Maps:
    def is_interior(self, tileset):
        return {"land": False, "cave": True}.get(tileset)


def make_world(st, seed, rows=4, cols=5, jitter=2.0):
    """Outdoor areas laid on a grid (each column its own width, each row its own height), joined
    to their neighbours by walks. Returns the outdoor areas."""
    rnd = random.Random(seed)
    cw = [rnd.randint(4, 16) * 10 for _ in range(cols)]
    rh = [rnd.randint(4, 16) * 10 for _ in range(rows)]
    name = lambda r, c: f"a{r}_{c}"
    for r in range(rows):
        for c in range(cols):
            st.upsert_area(name(r, c), name(r, c), "land", cw[c] // 10, rh[r] // 10, visit=True, server="S")
    pairs = [((r, c), (r, c + 1)) for r in range(rows) for c in range(cols - 1)]
    pairs += [((r, c), (r + 1, c)) for r in range(rows - 1) for c in range(cols)]
    rnd.shuffle(pairs)
    # a spanning tree, so everything is connected, plus about half the other neighbours
    parent = {}

    def root(x):
        while parent.get(x, x) != x:
            x = parent[x]
        return x
    chosen = []
    for p, q in pairs:
        if root(p) != root(q):
            parent[root(p)] = root(q)
            chosen.append((p, q))
        elif rnd.random() < 0.5:
            chosen.append((p, q))
    caves = 0
    used = {}
    for p, q in chosen:
        if rnd.random() < 0.5:
            p, q = q, p                      # walk the other way
        (r1, c1), (r2, c2) = p, q
        a, b = name(r1, c1), name(r2, c2)
        wa, ha, wb, hb = cw[c1], rh[r1], cw[c2], rh[r2]
        # exits at least 8 m apart (a second link out of the same spot is, to the recorder, the
        # server re-pointing that door)
        for _ in range(50):
            if r1 == r2:                          # side by side: a shared edge as tall as the row
                along = rnd.uniform(2, ha - 2)    # sometimes right by a corner
                deep = rnd.choice([rnd.uniform(1, 9), rnd.uniform(11, 19)])
                ein = rnd.uniform(1, 24)
                arrive = min(max(along + rnd.uniform(-jitter, jitter), 1), hb - 1)
                if c2 > c1:                       # east
                    fpos, tpos = (wa - deep, along), (ein, arrive)
                else:
                    fpos, tpos = (deep, along), (wb - ein, arrive)
            else:
                along = rnd.uniform(2, wa - 2)
                deep = rnd.choice([rnd.uniform(1, 9), rnd.uniform(11, 19)])
                ein = rnd.uniform(1, 24)
                arrive = min(max(along + rnd.uniform(-jitter, jitter), 1), wb - 1)
                if r2 > r1:                       # north
                    fpos, tpos = (along, ha - deep), (arrive, ein)
                else:
                    fpos, tpos = (along, deep), (arrive, hb - ein)
            if all(math.dist(fpos, u) > 8 for u in used.get(a, ())) and \
                    all(math.dist(tpos, u) > 8 for u in used.get(b, ())):
                break
        used.setdefault(a, []).append(fpos)
        used.setdefault(b, []).append(tpos)
        if deep > 10:                         # a gate set back from the edge
            st.upsert_poi(a, "door", "Gate", None, fpos[0], fpos[1], 0)
        roll = rnd.random()
        if roll < 0.12:                       # through a cave in between
            cave = f"cave{caves}"
            caves += 1
            st.upsert_area(cave, cave, "cave", 4, 4, visit=True, server="S")
            st.upsert_poi(a, "door", "Cave", None, fpos[0], fpos[1], 0)
            st.add_transition(a, (*fpos, 0), cave, (5, 5, 0), "S", "S")
            st.add_transition(cave, (35, 35, 0), b, (*tpos, 0), "S", "S")
            continue
        kind = "portal" if roll < 0.25 else "walk"   # a server boundary at the edge
        st.add_transition(a, (*fpos, 0), b, (*tpos, 0), "S", "S", kind=kind)
        if rnd.random() < 0.6:                # often walked back the same way
            st.add_transition(b, (*tpos, 0), a, (*fpos, 0), "S", "S", kind=kind)
    land = [name(r, c) for r in range(rows) for c in range(cols)]
    # teleports between any two places (cast in the middle of one: from right by an exit, the
    # recorder rightly takes it for that exit): never what joins land, and mustn't confuse it
    def middle(area):
        r, c = map(int, area[1:].split("_"))
        return (cw[c] / 2 + rnd.uniform(-3, 3), rh[r] / 2 + rnd.uniform(-3, 3), 0)
    for _ in range(rnd.randint(0, 3)):
        a, b = rnd.sample(land, 2)
        st.add_transition(a, middle(a), b, middle(b), "S", "S", kind="jump", confirmed=True)
    # an outdoor arena entered by a door in the middle of a district: hangs off its door
    for i in range(rnd.randint(0, 2)):
        a = rnd.choice(land)
        r, c = map(int, a[1:].split("_"))
        arena = f"arena{i}"
        st.upsert_area(arena, arena, "land", 10, 10, visit=True, server="S")
        st.add_transition(a, (cw[c] / 2, rh[r] / 2, 0), arena, (50, 50, 0), "S", "S")
        st.add_transition(arena, (50, 50, 0), a, (cw[c] / 2, rh[r] / 2, 0), "S", "S")
    return land


class RandomWorlds(unittest.TestCase):
    def setUp(self):
        self.patch = mock.patch.object(dbmod, "DATA_DIR", Path(tempfile.mkdtemp()))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def run_seeds(self, seeds, **kw):
        for seed in seeds:
            with self.subTest(seed=seed):
                st = dbmod.Store(f"fuzz{seed}")
                try:
                    land = make_world(st, seed, **kw)
                    w = worldmap.build(st, Maps())
                    self.assertEqual(worldmap.check(w, st, Maps()), [])
                    self.assertEqual({w.cluster.get(a) for a in land}, {w.cluster[land[0]]},
                                     "all the land walked between is one map")
                finally:
                    st.close()

    def test_tidy_worlds(self):
        self.run_seeds(range(40))

    def test_arrivals_well_along_the_edge(self):
        # arrival waypoints often sit well along the edge from the exit (35 m on a real server)
        self.run_seeds(range(100, 130), jitter=35.0)

    def test_big_worlds(self):
        self.run_seeds(range(200, 205), rows=8, cols=9, jitter=10.0)


class Tightening(unittest.TestCase):
    """The pass that pulls blocks of areas closer together (worldmap._tighten)."""

    def setUp(self):
        self.patch = mock.patch.object(dbmod, "DATA_DIR", Path(tempfile.mkdtemp()))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    @staticmethod
    def line_length(w):
        return sum(math.dist(p, q) for c in set(w.cluster.values()) for p, q in worldmap.join_lines(w, c))

    def test_lines_get_shorter_and_fewer(self):
        before = after = lines_before = lines_after = 0
        for seed in range(300, 320):
            st = dbmod.Store(f"t{seed}")
            try:
                make_world(st, seed, rows=6, cols=7, jitter=35.0)
                with mock.patch.object(worldmap, "_tighten", lambda w, cid: None):
                    w = worldmap.build(st, Maps())
                before += self.line_length(w)
                lines_before += len(w.stretched)
                w = worldmap.build(st, Maps())
                after += self.line_length(w)
                lines_after += len(w.stretched)
                self.assertEqual(worldmap.check(w, st, Maps()), [])
            finally:
                st.close()
        self.assertLess(after, before * 0.9)
        self.assertLessEqual(lines_after, lines_before)

    def test_fewer_lines_across_other_areas(self):
        # a line drawn over some other area reads as a join to that area (Arelith's Lake Benwick)
        def crossed(w):
            return sum(len(worldmap.crossings(w, c)) for c in set(w.cluster.values()))
        before = after = 0
        for seed in range(300, 320):
            st = dbmod.Store(f"x{seed}")
            try:
                make_world(st, seed, rows=6, cols=7, jitter=35.0)
                with mock.patch.object(worldmap, "CROSS_COST", 0.0):
                    before += crossed(worldmap.build(st, Maps()))
                w = worldmap.build(st, Maps())
                after += crossed(w)
                self.assertEqual(worldmap.check(w, st, Maps()), [])
            finally:
                st.close()
        self.assertLess(after, before)

    def test_line_across_a_box(self):
        box = (0.0, 0.0, 100.0, 100.0)
        self.assertTrue(worldmap._seg_hits((-50, 50), (150, 50), box))      # right through
        self.assertTrue(worldmap._seg_hits((-50, -40), (60, 60), box))      # across a corner
        self.assertFalse(worldmap._seg_hits((-50, 0), (150, 0), box))       # along its edge
        self.assertFalse(worldmap._seg_hits((100, 50), (150, 50), box))     # starting on its edge
        self.assertFalse(worldmap._seg_hits((-50, 150), (150, 120), box))   # passing by

    def test_same_map_every_time_with_or_without_numpy(self):
        for seed in range(320, 326):
            st = dbmod.Store(f"n{seed}")
            try:
                make_world(st, seed, rows=6, cols=7, jitter=35.0)
                one, two = worldmap.build(st, Maps()), worldmap.build(st, Maps())
                with mock.patch.object(worldmap, "np", None):
                    plain = worldmap.build(st, Maps())
            finally:
                st.close()
            self.assertEqual(one.origin, two.origin)
            for a, (x, y) in one.origin.items():
                self.assertAlmostEqual(plain.origin[a][0], x, places=6)
                self.assertAlmostEqual(plain.origin[a][1], y, places=6)


if __name__ == "__main__":
    unittest.main()
