"""One sensible route everywhere: stepping into a building and out again never looks like a way
round, and the map window shows the same route as the in-game panel."""
import json
import math
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from nwngps import db as dbmod, nav as N  # noqa: E402
from test_walk_routes import FakePaths, snap_at  # noqa: E402

DEST = {"kind": "area", "area": "d", "name": "D", "x": None, "y": None}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        p = mock.patch.object(dbmod, "DATA_DIR", self.dir)
        p.start()
        self.addCleanup(p.stop)
        self.s = dbmod.Store("test.world")
        self.addCleanup(self.s.close)
        for a in ("a", "b", "c", "d", "inn"):
            self.s.upsert_area(a, a.upper())
        self.file = self.dir / "nav_route.json"

    def replan(self, nav, x, y=50, area="a"):
        nav.plan_t = 0
        nav.paths.at = (x, y)
        return nav.update(snap_at(area, x, y)).target


class InAndOut(Base):
    """a harbour with an inn beside you; the exit to d is on the far side."""

    def setUp(self):
        super().setUp()
        self.s.add_transition("a", (90, 50, 0), "d", (5, 5, 0))
        self.s.add_transition("a", (20, 50, 0), "inn", (5, 5, 0))
        self.s.add_transition("inn", (5, 5, 0), "a", (21, 50, 0))
        self.paths = FakePaths()
        self.nav = N.Navigator(self.s, DEST, self.paths)

    def blocked(self, extra):
        """The far exit is `extra` metres more from here than the saved tables say."""
        self.paths.here_cost = lambda area, to: (math.dist(self.paths.at, to) + (extra if to[0] == 90 else 0)
                                                 if area == "a" else None)

    def test_not_through_the_inn_and_back(self):
        for extra in (50.0, 200.0, math.inf):
            self.nav.plan = None
            self.blocked(extra)
            self.assertEqual(self.replan(self.nav, 25), (90, 50), extra)
            self.assertEqual(len(self.nav.plan), 1)

    def test_a_building_that_is_the_way_through_still_counts(self):
        self.s.add_transition("inn", (9, 5, 0), "a", (80, 50, 0))      # its back door, past the block
        far = lambda to: math.dist(self.paths.at, to) + (200.0 if to[0] >= 80 else 0)
        self.paths.here_cost = lambda area, to: far(to) if area == "a" else None
        self.assertEqual(self.replan(self.nav, 25), (20, 50))
        self.assertEqual([t["to_area"] for t in self.nav.plan], ["inn", "a", "d"])

    def test_a_route_that_doubles_back_isnt_stuck_to(self):
        self.nav.update(snap_at("a", 25, 50))
        index = self.nav._graph()
        way = {t["to_area"]: t for t in index["a"]}
        self.nav.plan = [way["inn"], index["inn"][0], way["d"]]        # what an earlier guess left us with
        self.nav._informed = True
        with mock.patch.object(N, "SWITCH_MIN", 1000.0):
            self.assertEqual(self.replan(self.nav, 25), (90, 50))


class OneRoute(Base):
    """Two near-equal ways from a to d: through b (exit at x=10) or c (exit at x=90)."""

    def setUp(self):
        super().setUp()
        for mid, x in (("b", 10), ("c", 90)):
            self.s.add_transition("a", (x, 50, 0), mid, (5, 5, 0))
            self.s.add_transition(mid, (95, 5, 0), "d", (50, 5, 0))
        self.panel = N.Navigator(self.s, DEST, FakePaths(), lead=self.file)
        self.window = N.Navigator(self.s, DEST, FakePaths(), follow=self.file)

    def test_the_window_shows_the_panels_route(self):
        self.assertEqual(self.replan(self.window, 52), (90, 50))       # on its own it would go this way
        self.assertEqual(self.replan(self.panel, 45), (10, 50))
        self.assertEqual(self.replan(self.panel, 52), (10, 50))        # the panel sticks to its route
        self.window.paths.at = (52, 50)
        self.assertEqual(self.window.update(snap_at("a", 52, 50)).target, (10, 50))    # at once, not in 3 s
        self.assertEqual(self.window.plan, self.panel.plan)

    def test_on_its_own_when_the_panel_isnt_going_there(self):
        self.replan(self.panel, 45)
        rec = json.loads(self.file.read_text())
        for change in ({"t": time.time() - 60}, {"area": "b"}, {"dest": ["c", "C", None, None]},
                       {"plan": [[999, False]]}, {"plan": 5}, {"t": "x"}):
            self.file.write_text(json.dumps({**rec, **change}))
            self.window.plan = None
            self.assertEqual(self.replan(self.window, 52), (90, 50), change)
        for text in ("", "[]", "{"):
            self.file.write_text(text)
            self.assertEqual(self.replan(self.window, 80), (90, 50), text)
        os.unlink(self.file)
        self.assertEqual(self.replan(self.window, 80), (90, 50))

    def test_ways_back_nobody_walked_are_shared_too(self):
        dest = {**DEST, "area": "a", "name": "A"}
        panel = N.Navigator(self.s, dest, FakePaths(), lead=self.file)
        window = N.Navigator(self.s, dest, FakePaths(), follow=self.file)
        self.replan(panel, 5, 5, "b")
        self.assertTrue(panel.plan[0]["assumed"])
        self.assertEqual(self.replan(window, 5, 5, "b"), panel.update(snap_at("b", 5, 5)).target)
        self.assertEqual(window.plan, panel.plan)


if __name__ == "__main__":
    unittest.main()
