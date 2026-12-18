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


class SeparatePieces(unittest.TestCase):
    """Arelith's Thousand Stair -> Quarry: a piece of land reached only by stairs sits beside the
    piece it's reached from, joined by a dashed line, instead of being a map of its own."""

    def setUp(self):
        self.patch = mock.patch.object(dbmod, "DATA_DIR", Path(tempfile.mkdtemp()))
        self.patch.start()
        self.st = dbmod.Store("w")
        for a in ("a", "b", "c", "d", "e"):
            self.st.upsert_area(a, a, "t", 8, 8, visit=True, server="S")
        self.st.add_transition("a", (40, 79, 0), "b", (40, 1, 0), "S", "S")      # b north of a
        self.st.add_transition("c", (40, 79, 0), "d", (40, 1, 0), "S", "S")      # d north of c

    def tearDown(self):
        self.st.close()
        self.patch.stop()

    def test_stairs_put_the_smaller_piece_beside_the_other(self):
        self.st.add_transition("b", (40, 40, 0), "c", (79, 40, 0), "S", "S")     # stairs mid-area
        w = worldmap.build(self.st)
        self.assertEqual(w.cluster["c"], w.cluster["a"])
        self.assertEqual(w.cluster["d"], w.cluster["a"])
        members = [x for x in "abcd"]
        self.assertEqual(worldmap._overlapping(w, members), [])
        self.assertEqual(w.origin["d"][1] - w.origin["c"][1], 80.0)            # its own layout kept
        lines = worldmap.join_lines(w, w.cluster["a"])
        self.assertEqual(len(lines), 1)
        (p, q) = lines[0]
        self.assertLess(((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2) ** 0.5, 85.0)  # pushed up close

    def test_bigger_piece_stays_put(self):
        self.st.add_transition("e", (40, 79, 0), "a", (40, 1, 0), "S", "S")      # a-b-e: 3 areas
        before = worldmap.build(self.st)
        self.st.add_transition("c", (40, 40, 0), "b", (40, 40, 0), "S", "S")
        w = worldmap.build(self.st)
        for x in "abe":
            self.assertEqual(w.origin[x], before.origin[x])

    def test_walking_through_a_building_joins_pieces(self):
        # Brogendenstein Gates -> Golden Hall -> Brogendenstein: the hall isn't on the map
        self.st.upsert_area("hall", "hall", "t", 4, 4, visit=True, server="S")
        self.st.upsert_area("hall2", "hall2", "t", 4, 4, visit=True, server="S")
        self.st.add_transition("b", (40, 40, 0), "hall", (20, 20, 0), "S", "S")
        self.st.add_transition("hall", (20, 20, 0), "hall2", (20, 20, 0), "S", "S")
        self.st.add_transition("hall2", (20, 20, 0), "c", (40, 40, 0), "S", "S")
        w = worldmap.build(self.st)
        self.assertEqual(w.cluster["c"], w.cluster["a"])
        self.assertNotIn("hall", w.origin)
        self.assertEqual(worldmap._overlapping(w, list("abcd")), [])
        (p, q), = worldmap.join_lines(w, w.cluster["a"])           # door in b to door in c
        self.assertEqual({p, q}, {w.to_world("b", 40, 40), w.to_world("c", 40, 40)})

    def test_teleports_dont_join_pieces(self):
        self.st.add_transition("b", (40, 40, 0), "c", (40, 40, 0), "S", "S", kind="jump", confirmed=True)
        w = worldmap.build(self.st)
        self.assertNotEqual(w.cluster["c"], w.cluster["a"])
        self.assertEqual(worldmap.join_lines(w, w.cluster["a"]), [])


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

    def _cave(self):
        # Arelith's Jungle Gulch -> Lowland Swamps: both outdoors, the door 14 m in from the east edge
        self.st.upsert_area("swamp", "swamp", "city", 12, 11, visit=True, server="S")
        self.st.upsert_poi("street", "door", "Door", None, 146, 69.2, 0)
        self.st.upsert_poi("swamp", "door", "Door", None, 3.9, 60.8, 0)
        self.st.add_transition("street", (145.8, 68.4, 0), "swamp", (5.4, 60.9, 0), "S", "S")
        self.st.add_transition("swamp", (5.4, 60.9, 0), "street", (144.6, 69.1, 0), "S", "S")

    def test_cave_mouth_gives_way_to_an_ordinary_crossing(self):
        # ...and the swamp really lies east of the park, which an edge walk without a door shows
        self._cave()
        self.st.add_transition("park", (159, 50, 0), "swamp", (1, 50, 0), "S", "S")
        w = worldmap.build(self.st, self.Maps({"city": False, "custom": False}))
        sx, sy = w.origin["street"]
        self.assertEqual((w.origin["swamp"][0] - sx, w.origin["swamp"][1] - sy), (160.0, -100.0))
        self.assertNotIn(("street", "swamp"), w.stretched)          # no line across the map
        self.assertIn("shop", w.origin)                     # the gate 2.5 m from the edge still joins

    def test_gate_well_in_from_the_edge_still_joins_when_nothing_disagrees(self):
        # Cordor's city gates and the Graveyard Gates sit 15-19 m in from the edge
        self._cave()
        w = worldmap.build(self.st, self.Maps({"city": False, "custom": False}))
        self.assertEqual(w.cluster["swamp"], w.cluster["street"])
        self.assertEqual(w.origin["swamp"][0] - w.origin["street"][0], 160.0)
        self.assertNotIn("swamp", [i[3] for i in w.interiors])

    def test_edges_that_dont_face_still_join_off_the_side_walked_out_of(self):
        # Arelith's Graveyard west edge -> Lowland Swamps (South), arriving on its south edge
        self.st.upsert_area("marsh", "marsh", "city", 15, 15, visit=True, server="S")
        self.st.add_transition("street", (4, 55, 0), "marsh", (85.8, 4.7, 0), "S", "S", kind="portal")
        w = worldmap.build(self.st, self.Maps({"city": False, "custom": False}))
        self.assertEqual(w.cluster["marsh"], w.cluster["street"])
        self.assertEqual(w.origin["marsh"][0] - w.origin["street"][0], -150.0)
        self.assertEqual(w.stretched, [])

    def test_weak_join_between_places_already_on_the_map_keeps_its_line(self):
        # Bramble Woods -> Cordor Frontier, once the Deep Thicket had put Bramble Woods elsewhere
        self._cave()
        self.st.add_transition("park", (159, 50, 0), "swamp", (1, 50, 0), "S", "S")
        self.st.add_transition("swamp", (60, 108, 0), "street", (60, 2, 0), "S", "S")   # and north of the swamp
        w = worldmap.build(self.st, self.Maps({"city": False, "custom": False}))
        self.assertIn(("street", "swamp"), w.links)

    def test_cave_mouth_onto_land_already_there_goes_beside_it(self):
        # the Quagmire, "east" of the Gulch, would sit on Lizardfolk Village
        self._cave()
        self.st.upsert_area("village", "village", "city", 12, 12, visit=True, server="S")
        self.st.add_transition("street", (159, 150, 0), "village", (1, 60, 0), "S", "S")   # east of street
        w = worldmap.build(self.st, self.Maps({"city": False, "custom": False}))
        # not pushed in among the land already there: a piece of its own, then moved up beside
        # the street's east edge (where its cave mouth is), below the village, so no line
        self.assertEqual(w.cluster["swamp"], w.cluster["street"])
        self.assertEqual(worldmap._overlapping(w, list(w.origin)), [])
        self.assertNotIn("swamp", [i[3] for i in w.interiors])
        self.assertAlmostEqual(w.origin["swamp"][0] - w.origin["street"][0], 160.0, delta=worldmap.OVERLAP_TOL)
        self.assertEqual(w.stretched, [])


class JoinLines(unittest.TestCase):
    """When a join is drawn as a line: not for areas that sit side by side, the right way round."""

    def world(self, b_origin):
        w = worldmap.World(size={"a": (100.0, 100.0), "b": (100.0, 100.0)})
        w.origin = {"a": (0.0, 0.0), "b": b_origin}
        w.links[("a", "b")] = ("a", (2.0, 50.0), "b", (98.0, 50.0))     # a's west edge leads to b
        return w

    def test_touching_on_the_exit_side_needs_no_line(self):
        self.assertFalse(worldmap._needs_line(self.world((-100.0, 20.0)), "a", "b"))

    def test_a_small_gap_left_by_settling_needs_no_line(self):
        self.assertFalse(worldmap._needs_line(self.world((-108.0, 0.0)), "a", "b"))

    def test_touching_on_the_wrong_side_needs_a_line(self):
        # Arelith's Bramble Woods once touched the Deep Thicket with its east edge
        self.assertTrue(worldmap._needs_line(self.world((100.0, 0.0)), "a", "b"))

    def test_far_apart_needs_a_line(self):
        self.assertTrue(worldmap._needs_line(self.world((-160.0, 0.0)), "a", "b"))


class Crossings(unittest.TestCase):
    """Which edge a link leaves by and arrives on."""

    def edges(self, f, t, sa=(110.0, 110.0), sb=(110.0, 90.0)):
        return worldmap.crossing_edges({"from_x": f[0], "from_y": f[1], "to_x": t[0], "to_y": t[1]}, sa, sb)

    def test_corner_exit_takes_the_edge_facing_the_arrival(self):
        # Arelith's Quagmire -> Bitter Coast: 15 m from the west edge, 16.5 m from the north
        self.assertEqual(self.edges((15.07, 93.54), (65.0, 14.24)), ("N", "S"))

    def test_middle_of_a_small_hall_is_no_edge(self):
        self.assertEqual(self.edges((20, 20), (20, 20), (40, 40), (40, 40)), (None, None))

    def test_narrow_area_the_clearly_nearer_edge(self):
        self.assertEqual(self.edges((108, 50), (15, 40), (110, 110), (40, 90)), ("E", "W"))

    def test_narrow_area_about_as_near_both_takes_the_side_walked_in_from(self):
        self.assertEqual(self.edges((108, 50), (18, 40), (110, 110), (40, 90)), ("E", "W"))


class Check(unittest.TestCase):
    """worldmap.check finds what a player would report as "it didn't link"."""

    class Maps:
        def is_interior(self, tileset):
            return False

    def setUp(self):
        self.patch = mock.patch.object(dbmod, "DATA_DIR", Path(tempfile.mkdtemp()))
        self.patch.start()
        self.st = dbmod.Store("w")
        for a in "abc":
            self.st.upsert_area(a, a, "t", 8, 8, visit=True, server="S")
        self.st.add_transition("a", (40, 79, 0), "b", (40, 1, 0), "S", "S")      # b north of a
        self.st.add_transition("b", (79, 40, 0), "c", (1, 40, 0), "S", "S")      # c east of b

    def tearDown(self):
        self.st.close()
        self.patch.stop()

    def test_a_good_map_has_no_problems(self):
        w = worldmap.build(self.st, self.Maps())
        self.assertEqual(worldmap.check(w, self.st, self.Maps()), [])

    def test_land_left_off_the_map(self):
        w = worldmap.build(self.st, self.Maps())
        del w.origin["c"], w.cluster["c"]
        self.assertEqual(worldmap.check(w, self.st, self.Maps()), ["off the map: c (outdoor land walked into)"])

    def test_pulled_apart_without_a_line(self):
        w = worldmap.build(self.st, self.Maps())
        w.origin["c"] = (w.origin["c"][0] + 300, w.origin["c"][1])
        self.assertEqual(worldmap.check(w, self.st, self.Maps()),
                         ["no line: b -> c (apart, or the wrong way round)"])

    def test_on_separate_maps(self):
        w = worldmap.build(self.st, self.Maps())
        w.cluster["c"] = 9
        self.assertEqual(worldmap.check(w, self.st, self.Maps()), ["on separate maps: b -> c"])

    def test_on_top_of_each_other(self):
        w = worldmap.build(self.st, self.Maps())
        w.origin["c"] = w.origin["a"]
        self.assertIn("on top of each other: a / c", worldmap.check(w, self.st, self.Maps()))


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


class IndoorMarkers(unittest.TestCase):
    """Entrances to places off the world map (buildings, caves) are blue, other pins gold."""

    def setUp(self):
        self.patch = mock.patch.object(dbmod, "DATA_DIR", Path(tempfile.mkdtemp()))
        self.patch.start()
        self.st = dbmod.Store("w")
        for a in ("a", "b", "cave"):
            self.st.upsert_area(a, a, "tcave" if a == "cave" else "t", 4, 4, visit=True, server="S")

    def tearDown(self):
        self.st.close()
        self.patch.stop()

    class Maps:
        def is_interior(self, tileset):
            return tileset == "tcave"

    def test_pins_into_a_cave_are_blue(self):
        # Arelith's Crystal Caves had two entrances: one drawn as a building marker, the other
        # a gold dot like every outdoor exit, so nothing said it led underground
        for name, x, y in (("b", 20.0, 39.0), ("Cave", 10.0, 20.0), ("Cave", 30.0, 20.0), ("Well", 5.0, 5.0)):
            self.st.upsert_poi("a", "pin", name, None, x, y, 0)
        self.st.add_transition("a", (20.0, 39.0, 0), "b", (20.0, 1.0, 0), "S", "S")
        self.st.add_transition("a", (10.0, 20.0, 0), "cave", (20.0, 1.0, 0), "S", "S")
        self.st.add_transition("a", (30.0, 20.0, 0), "cave", (30.0, 1.0, 0), "S", "S")
        w = worldmap.build(self.st, self.Maps())
        self.assertNotIn("cave", w.origin)
        img, P = worldmap.render(w, self.st, None, w.cluster["a"], ppm=4)

        def color(x, y):
            px, py = P(*w.to_world("a", x, y))
            return img.getpixel((round(px), round(py)))
        self.assertEqual(color(10, 20), worldmap.INDOOR)     # the building marker
        self.assertEqual(color(30, 20), worldmap.INDOOR)     # the other way in: a pin
        self.assertEqual(color(20, 39), worldmap.GOLD)       # out to land on the map
        self.assertEqual(color(5, 5), worldmap.GOLD)         # never walked through

    def test_pins_record_where_they_lead(self):
        self.st.upsert_poi("a", "pin", "Cave", None, 10.0, 20.0, 0)
        self.st.upsert_poi("a", "pin", "Well", None, 5.0, 5.0, 0)
        self.st.add_transition("a", (10.0, 20.0, 0), "cave", (20.0, 1.0, 0), "S", "S")
        leads = {p["name"]: p["leads_to"] for p in self.st.area_pois("a")}
        self.assertEqual(leads, {"Cave": "cave", "Well": None})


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

    def test_labels_keep_off_dashed_lines(self):
        # Arelith's Lower Mountains had its name, and the exit pin its label, written right over the
        # line from the Southern Crossroads to Lake Benwick, hiding it
        from PIL import Image, ImageDraw
        from nwngps import worldmap
        d = ImageDraw.Draw(Image.new("RGBA", (400, 300)))
        line = [((100, 106), (390, 106))]
        taken = worldmap._Taken()
        taken.lines = line
        worldmap._label(d, 100, 106, "Road to Light Keep", taken)    # line leads off to the right
        self.assertLess(taken[0][2], 100)                            # so the label went left
        names = worldmap._place_names(d, [(250, 100, "Skull Crags (Lower Mountains)", (150, 100, 350, 280))], line)
        (x, y, _), = names
        box = d.textbbox((x, y), "Skull Crags (Lower Mountains)", font=worldmap._font(14, True), anchor="mt")
        self.assertFalse(worldmap._seg_hits(*line[0], box))
        # with nowhere clear of the line, the name is still written
        self.assertEqual(len(worldmap._place_names(d, [(250, 100, "Name", (150, 100, 350, 112))],
                                                   [((150, 106), (350, 106))])), 1)
