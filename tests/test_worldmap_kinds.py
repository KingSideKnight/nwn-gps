import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nwngps import db as dbmod, worldmap  # noqa: E402


class WorldMapKinds(unittest.TestCase):
    def setUp(self):
        self.patch = mock.patch.object(dbmod, "DATA_DIR", Path(tempfile.mkdtemp()))
        self.patch.start()
        self.st = dbmod.Store("w")
        for a in ("a", "b", "c", "fugue"):
            self.st.upsert_area(a, a, "t", 4, 4, visit=True, server="S")

    def tearDown(self):
        self.st.close()
        self.patch.stop()

    def test_walk_off_north_edge_places_areas(self):
        self.st.add_transition("a", (20, 39, 0), "b", (20, 1, 0), "S", "S")
        w = worldmap.build(self.st)
        self.assertEqual(w.origin["b"], (0.0, 40.0))

    def test_jumps_and_deaths_at_edges_place_nothing(self):
        self.st.add_transition("a", (20, 39, 0), "c", (20, 1, 0), "S", "S", kind="jump", confirmed=False)
        self.st.add_transition("a", (20, 1, 0), "fugue", (20, 39, 0), "S", "S", kind="death", confirmed=False)
        w = worldmap.build(self.st)
        self.assertNotIn("c", w.origin)
        self.assertNotIn("fugue", w.origin)
        self.assertEqual(w.interiors, [])

    def test_disagreeing_link_is_reported_and_the_busier_one_wins(self):
        for _ in range(3):
            self.st.add_transition("a", (20, 39, 0), "b", (20, 1, 0), "S", "S")     # b north of a
        self.st.add_transition("b", (39, 20, 0), "a", (1, 20, 0), "S", "S")         # says a east of b
        w = worldmap.build(self.st)
        self.assertEqual(w.origin["b"][1] - w.origin["a"][1], 40.0)
        self.assertTrue(w.conflicts)


class DoorOnAnEdge(unittest.TestCase):
    """A shop entered by a door on a street's north edge (Arelith's Emma Lane, a custom tileset
    whose Interior flag can't be read) passes the edge test but isn't the next stretch of land."""

    class Maps:
        def __init__(self, flags):
            self.flags = flags

        def is_interior(self, tileset):
            return self.flags.get(tileset)

    def setUp(self):
        self.patch = mock.patch.object(dbmod, "DATA_DIR", Path(tempfile.mkdtemp()))
        self.patch.start()
        self.st = dbmod.Store("w")
        self.st.upsert_area("street", "street", "city", 16, 20, visit=True, server="S")
        self.st.upsert_area("shop", "shop", "custom", 4, 5, visit=True, server="S")
        self.st.upsert_area("park", "park", "city", 16, 10, visit=True, server="S")
        self.st.add_transition("street", (120, 1, 0), "park", (120, 98, 0), "S", "S")   # park south of street
        self.st.upsert_poi("street", "door", "Door", None, 28, 197.5, 0)
        self.st.add_transition("street", (28.4, 196.8, 0), "shop", (24.6, 11.3, 0), "S", "S")

    def tearDown(self):
        self.st.close()
        self.patch.stop()

    def test_door_into_an_unknown_tileset_hangs_off_its_door(self):
        w = worldmap.build(self.st, self.Maps({"city": False}))          # "custom": not readable
        self.assertNotIn("shop", w.origin)
        self.assertEqual([i[3] for i in w.interiors], ["shop"])

    def test_city_gate_between_known_outdoor_areas_stays_on_the_map(self):
        w = worldmap.build(self.st, self.Maps({"city": False, "custom": False}))
        self.assertIn("shop", w.origin)
        self.assertEqual(w.origin["shop"][1] - w.origin["street"][1], 200.0)

    def test_edge_walk_without_a_door_still_places_unknown_tilesets(self):
        self.st.upsert_area("wood", "wood", "custom", 10, 10, visit=True, server="S")
        self.st.add_transition("street", (159, 100, 0), "wood", (1, 50, 0), "S", "S")    # east edge, no door
        w = worldmap.build(self.st, self.Maps({"city": False}))
        self.assertEqual(w.origin["wood"][0] - w.origin["street"][0], 160.0)

    def test_door_a_tile_in_from_the_edge_is_a_cave_mouth_not_a_gate(self):
        # Arelith's Jungle Gulch -> Lowland Swamps: both outdoors, the door 14 m in from the east edge
        self.st.upsert_area("swamp", "swamp", "city", 12, 11, visit=True, server="S")
        self.st.upsert_poi("street", "door", "Door", None, 146, 69.2, 0)
        self.st.upsert_poi("swamp", "door", "Door", None, 3.9, 60.8, 0)
        self.st.add_transition("street", (145.8, 68.4, 0), "swamp", (5.4, 60.9, 0), "S", "S")
        self.st.add_transition("swamp", (5.4, 60.9, 0), "street", (144.6, 69.1, 0), "S", "S")
        w = worldmap.build(self.st, self.Maps({"city": False, "custom": False}))
        self.assertNotIn("swamp", w.origin)
        self.assertIn("swamp", [i[3] for i in w.interiors])
        self.assertIn("shop", w.origin)                     # the gate 2.5 m from the edge still joins

    def test_cave_door_only_walked_out_of_still_hangs_off(self):
        self.st.upsert_area("swamp", "swamp", "city", 12, 11, visit=True, server="S")
        self.st.upsert_poi("street", "door", "Door", None, 146, 69.2, 0)
        self.st.upsert_poi("swamp", "door", "Door", None, 3.9, 60.8, 0)
        self.st.add_transition("swamp", (5.4, 60.9, 0), "street", (144.6, 69.1, 0), "S", "S")
        w = worldmap.build(self.st, self.Maps({"city": False, "custom": False}))
        self.assertNotIn("swamp", w.origin)



class FullMapRefresh(unittest.TestCase):
    def test_picks_up_areas_the_recorder_adds_later(self):
        from nwngps.fullmap import FullMap
        with mock.patch.object(dbmod, "DATA_DIR", Path(tempfile.mkdtemp())):
            st = dbmod.Store("w")
            st.upsert_area("a", "a", "t", 4, 4, visit=True, server="S")
            fm = FullMap(st, None)
            v1 = fm.refresh()
            self.assertNotIn("b", fm.world.origin)
            self.assertEqual(fm.refresh(), v1)                  # nothing new: no rebuild
            st.upsert_area("b", "b", "t", 4, 4, visit=True, server="S")   # recorder, a moment later
            st.add_transition("a", (20, 39, 0), "b", (20, 1, 0), "S", "S")
            self.assertNotEqual(fm.refresh(), v1)
            self.assertIn("b", fm.world.origin)
            st.close()


if __name__ == "__main__":
    unittest.main()


class PinLabels(unittest.TestCase):
    def test_overlapping_labels_are_skipped(self):
        from PIL import Image, ImageDraw
        from nwngps import worldmap
        d = ImageDraw.Draw(Image.new("RGBA", (300, 100)))
        taken = []
        worldmap._label(d, 10, 50, "Harbourmaster's Office", taken)
        worldmap._label(d, 14, 52, "Tavern", taken)          # on top of the first: skipped
        worldmap._label(d, 10, 80, "Caravan", taken)         # clear of it: drawn
        self.assertEqual(len(taken), 2)
