import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nwngps import hotkeys as H  # noqa: E402


class Hotkeys(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(H.parse("Ctrl+Shift+F"), (ord("F"), 3))
        self.assertEqual(H.parse("alt+f5"), (0x74, 4))
        self.assertEqual(H.parse("Ctrl + Alt + 7"), (ord("7"), 6))
        for bad in ("F", "Ctrl+", "Win+F", "Ctrl+Space", "Ctrl+F13"):
            with self.assertRaises(ValueError, msg=bad):
                H.parse(bad)

    def test_resolve_falls_back_on_bad_and_duplicate(self):
        warnings = []
        r = H.resolve({"search": "Alt+S", "clear": "nonsense", "map": "Alt+S"}, warn=warnings.append)
        self.assertEqual(r["search"][:2], (ord("S"), 4))
        self.assertEqual(r["clear"][2], "Ctrl+Shift+X")             # invalid -> default
        self.assertEqual(r["map"][2], "Ctrl+Shift+M")               # duplicate of search -> default
        self.assertEqual(len(warnings), 2)

    def test_table_layout_matches_dll_order(self):
        r = H.resolve({})
        (_, t), (at2, t2), (at3, t3) = H.table_bytes(r)
        self.assertEqual(len(t), 7 * 8)
        self.assertEqual(struct.unpack_from("<II", t, 0), (ord("F"), 3))      # HK_SEARCH first
        self.assertEqual(struct.unpack_from("<II", t, 5 * 8), (ord("I"), 3))  # HK_IMPORT
        self.assertEqual(struct.unpack_from("<II", t, 6 * 8), (ord("L"), 3))  # HK_LABELS last in table 1
        self.assertEqual(struct.unpack_from("<II", t2, 0), (ord("W"), 3))     # HK_WINDOW in table 2 (v6)
        self.assertEqual(struct.unpack("<II", t3), (ord("N"), 3))              # HK_ROUTE in table 3 (v8)
        src = (Path(__file__).resolve().parent.parent / "native" / "nwngps_gl.c").read_text(encoding="utf-8")
        self.assertIn(f"#define HK_COUNT {len(H.ORDER)}", src)               # DLL knows every key
        self.assertIn(f"#define HK_TABLE1 {H.TABLE1_COUNT}", src)
        from nwngps import ingame
        self.assertEqual(ingame.O_MAP_INPUT, H.TABLE_OFFSET + H.TABLE1_COUNT * 8)   # map input right after it
        self.assertIn("map_wheel;   /* at offset 1336 */", src)
        self.assertEqual(H.TABLE2_OFFSET, ingame.O_MAP_RECT + 16)            # table 2 right after map_rect
        self.assertIn(f"#define HK_TABLE2 {H.TABLE2_COUNT} ", src)
        self.assertIn(f"hotkeys2[HK_TABLE2][2];                      /* at offset {H.TABLE2_OFFSET} */", src)
        self.assertEqual(ingame.O_PY_STATE, at2 + len(t2))                   # the picker state right after it
        self.assertEqual(at3, ingame.O_PY_STATE + 8)                         # and table 3 after that
        self.assertIn(f"hotkeys3[HK_COUNT - HK_TABLE1 - HK_TABLE2][2];   /* at offset {at3} */", src)
        from nwngps import picker
        self.assertIn(f"#define EV_ROUTE {picker.EV_ROUTE}u", src)

    def test_legend_groups_common_modifiers(self):
        rows = H.legend_rows(H.resolve({}))
        self.assertEqual(rows[0][0], "Ctrl+Shift")
        self.assertEqual(rows[0][1][0], ("F", "Search"))
        mixed = H.legend_rows(H.resolve({"hide": "Alt+H"}))
        self.assertIsNone(mixed[0][0])                               # mixed modifiers: full combos
        self.assertIn(("Alt+H", "Hide"), mixed[0][1])


if __name__ == "__main__":
    unittest.main()
