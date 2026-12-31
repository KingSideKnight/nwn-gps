"""Choosing between routes: what's on offer, and that the one you pick is the one you keep."""
import math
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from nwngps import nav as N, route as R  # noqa: E402
from test_route_agree import Base as Nav  # noqa: E402
from test_walk_routes import FakePaths, snap_at  # noqa: E402


def edge(a, b, x=50, tx=50, **kw):
    return {"id": f"{a}{b}{x}", "from_area": a, "from_x": x, "from_y": 50, "to_area": b, "to_x": tx, "to_y": 50,
            "kind": "walk", "via_poi": None, **kw}


def graph(*edges):
    out = {}
    for e in edges:
        out.setdefault(e["from_area"], []).append(e)
    return out


def ways(index, goal="d", start=(50, 50)):
    return [(style, "".join(R.way(p))) for style, p in R.alternatives(index, "a", start, goal)]


class OnOffer(unittest.TestCase):
    def test_best_first_then_by_length(self):
        g = graph(edge("a", "b", 60), edge("b", "d"), edge("a", "c", 200), edge("c", "d"),
                  edge("a", "e", 100), edge("e", "d"))
        self.assertEqual(ways(g), [("best", "bd"), ("other", "ed"), ("other", "cd")])

    def test_by_ship_by_portal_and_on_foot(self):
        g = graph(edge("a", "d", 60, ship=True), edge("a", "p", 80, magic=True), edge("p", "d"),
                  edge("a", "b", 200), edge("b", "c"), edge("c", "d"))
        got = dict((R.how(p), "".join(R.way(p))) for _, p in R.alternatives(g, "a", (50, 50), "d"))
        self.assertEqual(got, {"by ship": "d", "by portal": "pd", "on foot": "bcd"})

    def test_a_trip_there_and_back_isnt_a_route(self):
        g = graph(edge("a", "d", 60), edge("a", "s", 70, ship=True), edge("s", "a", ship=True))
        self.assertEqual(ways(g), [("best", "d")])

    def test_a_detour_through_a_building_isnt_another_route(self):
        chain = [edge(x, y) for x, y in zip("abcefg", "bcefgd")]
        g = graph(*chain, edge("b", "i", 55), edge("i", "c"))          # a shop between b and c
        self.assertEqual(ways(g), [("best", "bcefgd")])

    def test_nothing_absurdly_long(self):
        g = graph(edge("a", "d", 60), edge("a", "b", 5000), edge("b", "d"))
        self.assertEqual(ways(g), [("best", "d")])

    def test_no_way_and_already_there(self):
        self.assertEqual(ways(graph(edge("a", "b"))), [])
        self.assertEqual(ways(graph(edge("a", "b")), "a"), [("best", "")])

    def test_what_counts_as_a_portal(self):
        places = {"pois": {"d": [(150, 150)]}, "sizes": {"a": (16, 16), "d": (16, 16)}}
        far = dict(tx=80)
        for t, magic in ((edge("a", "d", 50, **far, kind="jump"), True),
                         (edge("a", "d", 50, **far, kind="portal"), True),        # dropped mid-area
                         (edge("a", "d", 159, **far, kind="portal"), False),      # over the edge: a server border
                         (edge("a", "d", 50, tx=159, kind="portal"), False),      # out at the edge
                         (edge("a", "d", 50, **far), False),
                         (edge("a", "d", 50, **far, ambiguous=True), True)):
            self.assertEqual(R.is_magic(t, places), magic, t)

    def test_metres_leave_out_the_loading_screens(self):
        g = graph(edge("a", "b", 60), edge("b", "d", 90, 10))
        steps = R.plan(None, "a", (50, 50), "d", (30, 50), index=g)
        self.assertEqual(R.route_metres(steps, "a", (50, 50), (30, 50)), 10 + 40 + 20)
        self.assertEqual(R.route_metres(steps, "a", (50, 50), (30, 50), lambda *a: math.inf), 70)


class Choosing(Nav):
    """From a to d: through b (near) or c (further)."""

    def setUp(self):
        super().setUp()
        for a, x, b in (("a", 40, "b"), ("a", 90, "c"), ("b", 95, "d"), ("c", 95, "d")):
            self.s.add_transition(a, (x, 50, 0), b, (5, 5, 0))
        self.panel = N.Navigator(self.s, DEST, FakePaths(), lead=self.file)
        self.window = N.Navigator(self.s, DEST, FakePaths(), follow=self.file)

    def go(self, nav, x, area="a", y=50):
        nav.plan_t = 0
        nav.paths.at = (x, y)
        return nav.update(snap_at(area, x, y))

    def test_steps_through_them_and_back_round(self):
        g = self.go(self.panel, 30)
        self.assertEqual((g.target, g.route), ((40, 50), "Route 1 of 2: on foot"))
        self.panel.next_route()
        g = self.go(self.panel, 30)
        self.assertEqual((g.target, g.route), ((90, 50), "Route 2 of 2: on foot"))
        self.assertRegex(self.panel.pop_said(), r"^Route 2 of 2: on foot, about \d+ m through 2 areas, the longest walk$")
        self.assertIsNone(self.panel.pop_said())
        self.panel.next_route()
        self.assertEqual(self.go(self.panel, 30).target, (40, 50))

    def test_a_chosen_route_is_kept_however_much_longer(self):
        self.go(self.panel, 30)
        self.panel.next_route()
        for x in (30, 39, 41, 60):
            self.assertEqual(self.go(self.panel, x).target, (90, 50), x)
        g = self.go(self.panel, 5, "c", 5)
        self.assertEqual((g.target, self.panel.choice), ((95, 50), "other"))
        self.go(self.panel, 5, "d", 5)
        self.assertIsNone(self.panel.choice)
        self.panel.pop_said()
        self.assertIsNone(self.panel.pop_said())                       # arriving isn't leaving the route

    def test_leaving_the_chosen_route_goes_back_to_the_best(self):
        self.go(self.panel, 30)
        self.panel.next_route()
        self.go(self.panel, 30)
        self.panel.pop_said()
        g = self.go(self.panel, 5, "b", 5)
        self.assertEqual(g.target, (95, 50))
        self.assertIsNone(self.panel.choice)
        self.assertIn("back to the best", self.panel.pop_said())

    def test_the_only_route(self):
        self.s.add_transition("d", (95, 50, 0), "inn", (5, 5, 0))
        for dest, said in (("inn", "No other route known yet"), ("d", "No route to choose from here")):
            nav = N.Navigator(self.s, {**DEST, "area": dest}, FakePaths(), lead=self.file)
            self.assertEqual(self.go(nav, 5, "d", 5).route, "")
            nav.next_route()
            self.go(nav, 5, "d", 5)
            self.assertEqual(nav.pop_said(), said)

    def test_the_map_window_asks_the_panel(self):
        self.go(self.panel, 30)
        self.assertEqual(self.go(self.window, 30).route, "Route 1 of 2: on foot")
        self.window.next_route()
        self.go(self.window, 30)
        self.assertEqual(self.go(self.panel, 30).target, (90, 50))
        g = self.go(self.window, 30)
        self.assertEqual((g.target, g.route), ((90, 50), "Route 2 of 2: on foot"))
        self.assertEqual(self.go(self.panel, 30).target, (90, 50))     # asked once: one step

    def test_the_map_window_on_its_own(self):
        self.go(self.window, 30)
        self.window.next_route()
        self.assertEqual(self.go(self.window, 30).target, (90, 50))

    def test_an_old_request_isnt_carried_out(self):
        Path(f"{self.file}.next").write_text(str(time.time()))
        nav = N.Navigator(self.s, DEST, FakePaths(), lead=self.file)
        self.assertEqual(self.go(nav, 30).target, (40, 50))


DEST = {"kind": "area", "area": "d", "name": "D", "x": None, "y": None}
del Nav

if __name__ == "__main__":
    unittest.main()
