"""Areas that share a name (Arelith has four "Forest of Despair") are told apart everywhere."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from nwngps import db as dbmod


class SameNames(unittest.TestCase):
    def setUp(self):
        self.patch = mock.patch.object(dbmod, "DATA_DIR", Path(tempfile.mkdtemp()))
        self.patch.start()
        self.st = dbmod.Store("w")
        for ref in ("fod_a", "fod_b", "fod_c"):
            self.st.upsert_area(ref, "Forest of Despair", "t", 10, 10, visit=True, server="S")
            time.sleep(0.01)                     # seen one after another
        self.st.upsert_area("fort", "Blood Moon Fort", "t", 10, 10, visit=True, server="S")

    def tearDown(self):
        self.st.close()
        self.patch.stop()

    def test_first_seen_keeps_the_name_the_others_are_numbered(self):
        self.assertEqual([self.st.area_name(a) for a in ("fod_a", "fod_b", "fod_c", "fort")],
                         ["Forest of Despair", "Forest of Despair #2", "Forest of Despair #3", "Blood Moon Fort"])

    def test_a_new_namesake_is_picked_up(self):
        self.assertEqual(self.st.area_name("fod_c"), "Forest of Despair #3")
        self.st.upsert_area("fod_d", "Forest of Despair", "t", 10, 10, visit=True, server="S")
        self.assertEqual(self.st.area_name("fod_d"), "Forest of Despair #4")

    def test_a_server_pin_shows_which_one_it_leads_to(self):
        self.st.upsert_poi("fort", "pin", "Forest of Despair", None, 5, 50, 0)
        self.st.upsert_poi("fort", "pin", "Forest of Despair", None, 95, 50, 0)
        self.st.add_transition("fort", (5, 50, 0), "fod_b", (95, 50, 0), "S", "S")
        names = sorted(p["name"] for p in self.st.area_pois("fort"))
        self.assertEqual(names, ["Forest of Despair", "Forest of Despair #2"])    # the other: not walked yet

    def test_gps_exit_pins_use_the_number(self):
        self.st.add_transition("fort", (50, 99, 0), "fod_c", (50, 1, 0), "S", "S")
        self.assertIn("To Forest of Despair #3", [p["name"] for p in self.st.area_pois("fort")])

    def test_map_labels_keep_the_number(self):
        from nwngps.worldmap import short_name
        self.assertEqual(short_name("Lowland Swamps (Quagmire) #2"), "Lowland Swamps (Quagmire) #2")
        self.assertEqual(short_name("Cordor (The Walled City) Cultural District"), "Cultural District")
        self.assertEqual(short_name("Cordor (Farmlands) Farm Buildings #2"), "Farm Buildings #2")


if __name__ == "__main__":
    unittest.main()
