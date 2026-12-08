"""DPI stage tables: NGENUITY's slider maths and stage rules (hyperx_linux/dpi.py)."""
import unittest

from hyperx_linux import controls as C
from hyperx_linux import dpi
from hyperx_linux.drivers.mouse_dseries import HasteWireless

# NGENUITY's default configuration (Universal mice): 200-26000, step 50
UNIVERSAL = C.DpiStages("dpi_stages", "DPI stages", C.Group.PERFORMANCE, min=200, max=26000, step=50,
                        stops=dpi.STOPS)


def table(active=2, enabled=(True,) * 5, dpis=(400, 800, 1600, 3200, 6400)):
    return {"active": active, "stages": [{"enabled": e, "dpi": d, "color": c}
                                         for e, d, c in zip(enabled, dpis, dpi.DEFAULT_COLORS, strict=True)]}


class Slider(unittest.TestCase):
    def test_worked_values(self):
        # MOUSE-DPI-SENSOR.md §2.2: stops evenly spaced, linear inside each segment
        self.assertAlmostEqual(dpi.position(UNIVERSAL, 1600), 30.0)
        self.assertAlmostEqual(dpi.position(UNIVERSAL, 2000), 35.0)
        self.assertAlmostEqual(dpi.position(UNIVERSAL, 5000), 55.625)
        self.assertEqual(dpi.dpi_at(UNIVERSAL, 47.3), 3000)
        self.assertEqual(dpi.dpi_at(UNIVERSAL, 95), 21000)

    def test_ends(self):
        self.assertEqual(dpi.position(UNIVERSAL, 100), 0.0)
        self.assertEqual(dpi.position(UNIVERSAL, 99999), 100.0)
        self.assertEqual(dpi.dpi_at(UNIVERSAL, 0), 200)
        self.assertEqual(dpi.dpi_at(UNIVERSAL, 100), 26000)

    def test_round_trip_on_the_haste_wireless(self):
        c = HasteWireless.controls[[x.id for x in HasteWireless.controls].index("dpi_stages")]
        self.assertEqual((c.step, c.stops[0], c.stops[-1]), (100, 100, 16000))
        for d in range(100, 16001, 100):
            self.assertEqual(dpi.dpi_at(c, dpi.position(c, d)), d)

    def test_normalize(self):
        self.assertEqual(dpi.normalize(UNIVERSAL, 1626), 1650)
        self.assertEqual(dpi.normalize(UNIVERSAL, 1624), 1600)
        self.assertEqual(dpi.normalize(UNIVERSAL, 50), 200)
        self.assertEqual(dpi.normalize(UNIVERSAL, 30000), 26000)

    def test_text(self):
        self.assertEqual(dpi.parse_text(UNIVERSAL, " 1630 ", 800), 1650)
        self.assertEqual(dpi.parse_text(UNIVERSAL, "fast", 800), 800, "not NGENUITY's 800: the old value")
        self.assertEqual(dpi.parse_text(UNIVERSAL, "", 1200), 1200)
        self.assertEqual(dpi.parse_text(UNIVERSAL, "99999", 1200), 26000)


class Rules(unittest.TestCase):
    def test_the_last_enabled_stage_stays(self):
        t = table(active=0, enabled=(True, False, False, False, False))
        self.assertFalse(dpi.can_disable(t, 0))
        self.assertIs(dpi.toggle_enabled(t, 0), t)

    def test_disabling_the_active_stage_moves_it_first(self):
        t = dpi.toggle_enabled(table(active=2, enabled=(False, True, True, True, True)), 2)
        self.assertEqual(t["active"], 1)
        self.assertFalse(t["stages"][2]["enabled"])

    def test_enable(self):
        t = dpi.toggle_enabled(table(enabled=(True, True, True, False, True)), 3)
        self.assertEqual(dpi.mask(t), 0x1F)

    def test_only_enabled_stages_become_active(self):
        t = table(enabled=(True, False, True, True, True))
        self.assertIs(dpi.set_active(t, 1), t)
        self.assertEqual(dpi.set_active(t, 4)["active"], 4)

    def test_reset_enabled_only(self):
        t = table(enabled=(True, False, True, True, True), dpis=(1000,) * 5)
        self.assertEqual(dpi.reset(UNIVERSAL, t, 0)["stages"][0]["dpi"], 400)
        self.assertIs(dpi.reset(UNIVERSAL, t, 1), t)

    def test_edits_never_change_the_given_table(self):
        t = table()
        dpi.set_dpi(UNIVERSAL, t, 0, 900)
        dpi.set_color(t, 0, (1, 2, 3))
        dpi.toggle_enabled(t, 2)
        self.assertEqual(t, table())

    def test_checked(self):
        t = dpi.checked(UNIVERSAL, table(active=2, enabled=(True, True, False, True, True),
                                         dpis=(50, 800, 1600, 3200, 99999)), lo=200, hi=16000)
        self.assertEqual(t["active"], 0, "an active stage that is disabled moves to the first enabled one")
        self.assertEqual([s["dpi"] for s in t["stages"]], [200, 800, 1600, 3200, 16000])
        with self.assertRaises(ValueError):
            dpi.checked(UNIVERSAL, table(enabled=(False,) * 5))
        with self.assertRaises(ValueError):
            dpi.checked(UNIVERSAL, {"active": 0, "stages": table()["stages"][:4]})
        with self.assertRaises(ValueError):
            dpi.checked(UNIVERSAL, None)

    def test_describe(self):
        self.assertEqual(dpi.describe(table(enabled=(True, True, True, False, True))),
                         "1:400 #ff0000, 2:800 #0000ff, *3:1600 #ffff00, 4:3200 off #00ff00, 5:6400 #ffffff")


if __name__ == "__main__":
    unittest.main()
