"""Exits that go to several places: a ship keeps every port you've sailed to and never gets a line on
the world map; a door the server re-pointed still leads only to the newer place."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nwngps import db as dbmod, route as R, worldmap as W  # noqa: E402

SHIP = "The Ferry"
OUTDOORS = SimpleNamespace(is_interior=lambda ts: False)


class Base(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(dbmod, "DATA_DIR", Path(tempfile.mkdtemp()))
        p.start()
        self.addCleanup(p.stop)
        self.s = dbmod.Store("t.world")
        self.addCleanup(self.s.close)
        for a in ("north", "south", "east", "land"):
            self.s.upsert_area(a, a.title(), "tst01", 16, 16)

    def port(self, *areas):
        for a in areas:
            self.s.upsert_poi(a, "pin", SHIP, None, 80, 80, 0)

    def sail(self, a, b, kind="walk", at=(80, 81, 0)):
        time.sleep(0.002)
        return self.s.add_transition(a, at, b, (88, 86, 0), "S", "S", kind=kind, confirmed=kind != "jump")[0]

    def plan(self, a, b):
        index = R.edge_index(self.s.transitions(), places=self.s.exit_places())
        return R.plan(None, a, (80, 80), b, index=index)

    def land(self, a, b):
        self.s.add_transition(a, (80, 159, 0), b, (80, 1, 0), "S", "S")


class Ships(Base):
    def test_every_port_sailed_to_stays_known(self):
        self.port("north", "south", "east")
        self.sail("north", "south")
        self.sail("north", "east")
        for to in ("south", "east"):
            p = self.plan("north", to)
            self.assertEqual([t["to_area"] for t in p], [to])
            self.assertTrue(p[0]["ambiguous"])                      # "pick South if asked"
            self.assertLess(R.step_cost(p[0]), R.AMBIGUOUS_COST)    # but you can count on it

    def test_a_ship_draws_no_line_however_it_was_recorded(self):
        self.port("north", "south", "east")
        self.land("north", "land")                                  # one map: land beside north, east beside south
        self.land("south", "east")
        for kind in ("walk", "portal"):
            self.sail("north", "south", kind)
            self.sail("north", "east", kind)
            self.sail("south", "north", kind)                       # one port so far from this end
            w = W.build(self.s, OUTDOORS)
            self.assertEqual(w.stretched, [])
            self.assertNotEqual(w.cluster["north"], w.cluster["south"])
            self.assertEqual([x for x in W.check(w, self.s, OUTDOORS) if "separate" in x or "no line" in x], [])

    def test_a_trip_from_the_deck_counts_after_one_go(self):
        self.port("north", "south", "east")
        self.sail("north", "south")
        self.sail("north", "east")
        self.sail("south", "east", "jump", at=(88, 86, 0))           # not right by the pin: "a teleport"
        self.assertEqual([t["to_area"] for t in self.plan("south", "east")], ["east"])

    def test_a_ship_that_has_gone_doesnt_sail(self):
        self.port("north", "south", "east")
        self.sail("north", "south")
        self.sail("north", "east")
        self.s.db.execute("UPDATE pois SET retired=1 WHERE area='north'")
        self.assertIsNone(self.plan("north", "south"))


class Doors(Base):
    def door(self):
        self.s.upsert_poi("north", "pin", "Old Gate", None, 80, 80, 0)

    def test_a_repointed_door_leads_to_the_newer_place_only(self):
        self.door()
        self.sail("north", "south")
        self.sail("north", "east")
        self.assertIsNone(self.plan("north", "south"))
        self.assertEqual(self.s.choice_links(), set())
        self.assertFalse(self.plan("north", "east")[0].get("ambiguous"))

    def test_a_gate_that_goes_back_and_forth_keeps_both_but_isnt_counted_on(self):
        self.door()
        self.sail("north", "south")
        self.sail("north", "east")
        self.sail("north", "south")
        for to in ("south", "east"):
            t = self.plan("north", to)[0]
            self.assertTrue(t["ambiguous"])
            self.assertGreater(R.step_cost(t), R.AMBIGUOUS_COST)

    def test_pins_of_one_name_on_an_ordinary_way_across_change_nothing(self):
        self.s.upsert_poi("north", "pin", "City Gates", None, 80, 158, 0)
        self.s.upsert_poi("land", "pin", "City Gates", None, 80, 2, 0)
        self.land("north", "land")
        w = W.build(self.s, OUTDOORS)
        self.assertEqual(w.cluster["north"], w.cluster["land"])
        self.assertEqual(self.s.choice_links(), set())


class MagicPortals(Base):
    def cross(self, to):
        self.s.add_transition("north", (80, 5, 0), "south", to, "S1", "S2", kind="portal")
        self.land("north", "land")
        return W.build(self.s, OUTDOORS)

    def test_one_that_stands_by_the_edge_joins_nothing(self):
        w = self.cross((24, 80, 0))                                 # out in the open, 24 m from the west edge
        self.assertNotIn(("north", "south"), w.links)
        self.assertEqual(w.stretched, [])

    def test_a_server_border_still_does(self):
        self.assertIn(("north", "south"), self.cross((80, 140, 0)).links)     # faces it, way in set back


if __name__ == "__main__":
    unittest.main()
