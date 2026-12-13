"""The GPS's own pins on exits a server leaves unmarked (Store.exit_pins)."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nwngps import db as dbmod
from nwngps.db import Store, exit_name


class ExitPins(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.patch = mock.patch.object(dbmod, "DATA_DIR", self.dir)
        self.patch.start()
        self.s = Store("example.com")
        for resref, name in (("camp", "Vistani Camp"), ("out", "Western Outskirts"), ("farm", "Farmlands"),
                             ("inn", "Blue Water Inn")):
            self.s.upsert_area(resref, name, "tcr10", 16, 16, visit=True)

    def tearDown(self):
        self.s.close()
        self.patch.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_an_unmarked_exit_gets_a_pin_named_after_where_it_goes(self):
        self.s.add_transition("camp", (99.0, 158.0, 0.0), "out", (120.0, 3.0, 0.0))
        pins = self.s.exit_pins("camp")
        self.assertEqual([(p["name"], p["x"], p["y"], p["to_area"]) for p in pins],
                         [("To Western Outskirts", 99.0, 158.0, "out")])
        self.assertTrue(pins[0]["gps"])
        self.assertIn("To Western Outskirts", [p["name"] for p in self.s.area_pois("camp")])

    def test_a_server_pin_or_door_at_the_exit_means_no_gps_pin(self):
        self.s.upsert_poi("camp", "pin", "To the Outskirts", None, 101.0, 156.0, 0.0)
        self.s.upsert_poi("out", "door", "Blue Water Inn", None, 50.0, 50.0, 0.0)
        self.s.add_transition("camp", (99.0, 158.0, 0.0), "out", (120.0, 3.0, 0.0))
        self.s.add_transition("out", (51.0, 49.0, 0.0), "inn", (5.0, 5.0, 0.0), kind="portal")
        self.assertEqual(self.s.exit_pins(), [])

    def test_a_server_pin_further_away_doesnt_count(self):
        self.s.upsert_poi("camp", "pin", "Well", None, 120.0, 140.0, 0.0)
        self.s.add_transition("camp", (99.0, 158.0, 0.0), "out", (120.0, 3.0, 0.0))
        self.assertEqual(len(self.s.exit_pins("camp")), 1)

    def test_one_pin_per_way_out(self):
        self.s.add_transition("camp", (99.0, 158.0, 0.0), "out", (120.0, 3.0, 0.0))
        self.s.add_transition("camp", (104.5, 158.5, 0.0), "out", (125.0, 3.0, 0.0))   # same edge, a bit along
        self.s.add_transition("camp", (10.0, 80.0, 0.0), "farm", (150.0, 80.0, 0.0))   # another way out
        self.assertEqual(sorted(p["name"] for p in self.s.exit_pins("camp")), ["To Farmlands", "To Western Outskirts"])

    def test_teleports_jumps_and_stale_links_get_no_pin(self):
        self.s.add_transition("camp", (50.0, 50.0, 0.0), "farm", (5.0, 5.0, 0.0), kind="jump", confirmed=False)
        tid, _ = self.s.add_transition("camp", (99.0, 158.0, 0.0), "out", (120.0, 3.0, 0.0))
        self.s.mark_stale(tid, "camp", "test")
        self.assertEqual(self.s.exit_pins("camp"), [])

    def test_they_are_never_stored(self):
        self.s.add_transition("camp", (99.0, 158.0, 0.0), "out", (120.0, 3.0, 0.0))
        self.s.exit_pins()
        self.assertEqual(self.s.stats()["pois"], 0)

    def test_search_finds_them(self):
        self.s.add_transition("camp", (99.0, 158.0, 0.0), "out", (120.0, 3.0, 0.0))
        hits = [h for h in self.s.search("outskirts") if h["kind"] == "pin"]
        self.assertEqual([(h["name"], h["area"], h["x"], h["y"]) for h in hits],
                         [("To Western Outskirts", "camp", 99.0, 158.0)])

    def test_names_leave_out_what_both_areas_share(self):
        self.assertEqual(exit_name("Barovia - Vallaki - Northwestern Farmlands",
                                   "Barovia - Lake Zarovich - Southwestern Shore"), "Lake Zarovich - Southwestern Shore")
        self.assertEqual(exit_name("Barovia - Vallaki - Western Outskirts - Vistani Camp",
                                   "Barovia - Vallaki - Western Outskirts"), "Western Outskirts")
        self.assertEqual(exit_name("Vistani Camp", "Western Outskirts"), "Western Outskirts")
        self.assertEqual(exit_name(None, "Blue Water Inn"), "Blue Water Inn")

    def test_a_new_link_changes_the_areas_pin_version(self):
        before = self.s.pois_version("camp")
        self.s.add_transition("camp", (99.0, 158.0, 0.0), "out", (120.0, 3.0, 0.0))
        self.assertNotEqual(self.s.pois_version("camp"), before)


if __name__ == "__main__":
    unittest.main()
