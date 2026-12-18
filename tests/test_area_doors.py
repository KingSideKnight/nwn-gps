"""The doors a path on foot may go through (see walkmesh.door_pairs): not ones that lead away."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nwngps import db as dbmod


class AreaDoors(unittest.TestCase):
    def setUp(self):
        self.patch = mock.patch.object(dbmod, "DATA_DIR", Path(tempfile.mkdtemp()))
        self.patch.start()
        self.st = dbmod.Store("w")
        for ref in ("woods", "inn"):
            self.st.upsert_area(ref, ref, "t", 10, 10, visit=True, server="S")

    def tearDown(self):
        self.st.close()
        self.patch.stop()

    def test_doors_into_buildings_are_left_out(self):
        self.st.upsert_poi("woods", "door", "Door", "TTR_UDoor_07", 48.0, 65.0, 0)
        self.st.upsert_poi("woods", "door", "Door", "TTR_UDoor_07", 61.0, 65.0, 0)
        self.st.upsert_poi("woods", "door", "Inn", "inn_door", 20.0, 20.0, 0)
        self.st.upsert_poi("woods", "pin", "Road", None, 99.0, 50.0, 0)
        self.st.add_transition("woods", (20.0, 20.0, 0), "inn", (5.0, 1.0, 0), "S", "S")
        self.assertEqual(self.st.area_doors("woods"), [(48.0, 65.0), (61.0, 65.0)])


if __name__ == "__main__":
    unittest.main()
