"""Which map a server gets (session.world_from), and carrying maps over from the shorter names
0.1.15 and earlier used (db.legacy_world / adopt_legacy)."""
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nwngps import db as dbmod
from nwngps.db import Store, db_name, legacy_world
from nwngps.session import world_from


class WorldFrom(unittest.TestCase):
    def test_linked_servers_on_one_site_share_a_map(self):
        self.assertEqual(world_from("http://nwsync.nwnarelith.com", "x"), "nwnarelith.com")
        self.assertEqual(world_from("https://nwsync.nwnarelith.com/", "x"), "nwnarelith.com")

    def test_a_path_on_a_shared_site_is_its_own_world(self):
        self.assertEqual(world_from("http://anphillia.pw/nwsync", "x"), "anphillia.pw/nwsync")
        self.assertEqual(world_from("http://anphillia.pw/NWSync/", "x"), "anphillia.pw/nwsync")
        self.assertNotEqual(db_name(world_from("http://anphillia.pw/nwsync", "x")),
                            db_name(world_from("http://anphillia.pw", "x")))

    def test_an_address_keeps_all_its_numbers_and_its_port(self):
        self.assertEqual(world_from("http://142.44.138.113", "x"), "142.44.138.113")
        self.assertEqual(world_from("http://142.44.138.113:81", "x"), "142.44.138.113:81")
        self.assertEqual(world_from("http://[2001:db8::1]:81/repo", "x"), "[2001:db8::1]:81/repo")

    def test_default_ports_dont_count(self):
        self.assertEqual(world_from("http://nwsync.example.com:80", "x"), "example.com")
        self.assertEqual(world_from("https://nwsync.example.com:443", "x"), "example.com")
        self.assertEqual(world_from("http://nwsync.example.com:8080", "x"), "example.com:8080")

    def test_no_nwsync_or_a_bad_one_falls_back_to_the_module(self):
        self.assertEqual(world_from(None, "My Module"), "my module")
        self.assertEqual(world_from("", None), "unknown")
        self.assertEqual(world_from("http://host:notaport/x", "Mod"), "mod")

    def test_legacy_names_match_what_older_versions_used(self):
        for world, old in (("nwnarelith.com", "nwnarelith.com"), ("anphillia.pw/nwsync", "anphillia.pw"),
                           ("142.44.138.113:81", "138.113"), ("142.44.138.113", "138.113"),
                           ("example.com:8080", "example.com"), ("[2001:db8::1]:81/repo", "2001:db8::1"),
                           ("my module", "my module")):
            self.assertEqual(legacy_world(world), old, world)


class AdoptLegacy(unittest.TestCase):
    SERVER = "Prisoners of the Mist BETA EE v2_33r"

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.patch = mock.patch.object(dbmod, "DATA_DIR", self.dir)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def old_map(self, world="anphillia.pw", servers=(SERVER,)):
        s = Store(world)
        for i, server in enumerate(servers):
            s.upsert_area(f"area{i}", f"Area {i}", "tcr10", 8, 8, visit=True, server=server)
            s.upsert_poi(f"area{i}", "door", f"Door {i}", None, 10.0, 10.0, 0.0)
        s.close()

    def test_the_old_map_is_copied_and_kept(self):
        self.old_map()
        s = Store("anphillia.pw/nwsync", server=self.SERVER)
        self.assertEqual(s.adopted_from, "anphillia_pw.sqlite")
        self.assertEqual(s.path.name, "anphillia_pw_nwsync.sqlite")
        self.assertEqual(s.stats()["areas"], 1)
        self.assertEqual(s.my_world(), "anphillia_pw_nwsync")
        s.close()
        self.assertTrue((self.dir / "anphillia_pw.sqlite").exists())
        self.assertEqual(list(self.dir.glob("*.adopting-*")), [])
        again = Store("anphillia.pw/nwsync", server=self.SERVER)      # only once
        self.assertIsNone(again.adopted_from)
        again.close()

    def test_another_servers_map_is_left_alone(self):
        self.old_map(servers=("Anphillia",))
        s = Store("anphillia.pw/nwsync", server=self.SERVER)
        self.assertIsNone(s.adopted_from)
        self.assertEqual(s.stats()["areas"], 0)
        s.close()

    def test_a_map_of_two_servers_is_left_alone(self):
        self.old_map(servers=(self.SERVER, "Anphillia"))
        s = Store("anphillia.pw/nwsync", server=self.SERVER)
        self.assertIsNone(s.adopted_from)
        s.close()

    def test_without_a_server_name_nothing_is_copied(self):
        self.old_map()
        s = Store("anphillia.pw/nwsync")
        self.assertIsNone(s.adopted_from)
        s.close()

    def test_an_existing_map_is_never_replaced(self):
        self.old_map()
        Store("anphillia.pw/nwsync").close()
        s = Store("anphillia.pw/nwsync", server=self.SERVER)
        self.assertIsNone(s.adopted_from)
        self.assertEqual(s.stats()["areas"], 0)
        s.close()

    def test_unchanged_names_dont_copy_anything(self):
        self.old_map(world="nwnarelith.com", servers=("ARE_Surface",))
        s = Store("nwnarelith.com", server="ARE_Surface")
        self.assertIsNone(s.adopted_from)
        self.assertEqual(s.stats()["areas"], 1)
        s.close()

    def test_an_address_hosted_map_moves_to_its_full_address(self):
        self.old_map(world="138.113", servers=("Amia",))
        s = Store("142.44.138.113:81", server="Amia")
        self.assertEqual(s.adopted_from, "138_113.sqlite")
        self.assertEqual(s.path.name, "142_44_138_113_81.sqlite")
        s.close()

    def test_a_broken_old_file_is_ignored(self):
        (self.dir / "anphillia_pw.sqlite").write_bytes(b"not a database at all" * 100)
        s = Store("anphillia.pw/nwsync", server=self.SERVER)
        self.assertIsNone(s.adopted_from)
        s.close()


if __name__ == "__main__":
    unittest.main()
