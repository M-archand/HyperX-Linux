"""The Sensor page (hyperx_linux/gui/sensor.py): NGENUITY's stage rules, driven through the panel."""
import types
import unittest

try:
    from hyperx_linux.gui import sensor
    from hyperx_linux.gui import widgets as W
    from hyperx_linux.gui.sensor import Gtk
    HAVE_GTK = Gtk.init_check()
except (ImportError, ValueError):  # PyGObject, GTK 4 or libadwaita not installed (the CI unit job)
    HAVE_GTK = False

from hyperx_linux import controls as C
from hyperx_linux import dpi
from hyperx_linux.drivers.mouse_dseries import HasteWireless


def table(active=2, enabled=(True,) * 5):
    return {"active": active, "stages": [{"enabled": e, "dpi": d, "color": c} for e, d, c in
                                         zip(enabled, (400, 800, 1600, 3200, 6400), dpi.DEFAULT_COLORS, strict=True)]}


@unittest.skipUnless(HAVE_GTK, "needs PyGObject with GTK 4 and a display")
class SensorPanel(unittest.TestCase):
    def setUp(self):
        self.sent, self.built, self.updaters = [], [], {}
        ctx = types.SimpleNamespace(
            guard=W.Guard(), sp=W.ScrollPassthrough(), can_write=lambda c: True,
            set=lambda cid, v, live: self.sent.append((cid, v)),
            register=self.updaters.__setitem__,
            build=lambda c: (self.built.append(c.id), Gtk.Label(label=c.id))[1])
        ctrls = [c for c in HasteWireless.controls if c.group == C.Group.PERFORMANCE]
        self.p = sensor.SensorPanel(ctx, ctrls)
        self.updaters["dpi_stages"](table())

    def last(self):
        self.assertTrue(self.sent, "nothing was sent")
        cid, value = self.sent[-1]
        self.assertEqual(cid, "dpi_stages")
        return value

    def test_layout(self):
        # the cards and the slider replace the dpi / dpi-stage rows; no angle snapping on the Haste Wireless
        self.assertEqual(self.built, ["polling", "lift_off"])
        self.assertEqual(len(self.p.cards), 5)
        self.assertEqual(self.p.selected, 2, "on open the selected stage is the active one")
        self.assertEqual(self.p.entry.get_text(), "1600")
        self.assertAlmostEqual(self.p.scale.get_value(), dpi.position(self.p.c, 1600))
        self.assertTrue(self.p.cards[2].radio.get_active())
        self.assertEqual(self.sent, [], "showing the mouse's table sends nothing")

    def test_select_sends_nothing(self):
        self.p.select(0)
        self.assertEqual((self.p.selected, self.p.entry.get_text(), self.sent), (0, "400", []))

    def test_radio_makes_active_and_selects(self):
        self.p.cards[4].radio.set_active(True)
        self.assertEqual(self.last()["active"], 4)
        self.assertEqual(self.p.selected, 4)

    def test_disabled_stage_is_not_picked(self):
        self.updaters["dpi_stages"](table(enabled=(True, False, True, True, True)))
        self.p.select(1)
        self.p.make_active(1)
        self.assertEqual((self.p.selected, self.sent), (2, []))
        self.assertFalse(self.p.cards[1].radio.get_sensitive())

    def test_disabling_the_active_stage_moves_it_first(self):
        self.p.toggle(2)
        t = self.last()
        self.assertFalse(t["stages"][2]["enabled"])
        self.assertEqual((t["active"], self.p.selected), (0, 0))

    def test_re_enabling_selects(self):
        self.p.toggle(4)
        self.p.toggle(4)
        self.assertTrue(self.last()["stages"][4]["enabled"])
        self.assertEqual(self.p.selected, 4)

    def test_the_last_stage_stays_enabled(self):
        self.updaters["dpi_stages"](table(active=0, enabled=(True, False, False, False, False)))
        self.p.toggle(0)
        self.assertEqual(self.sent, [])
        self.assertFalse(self.p.cards[0].toggle.get_sensitive())

    def test_reset_to_default(self):
        self.p.entry.set_text("5000")
        self.p.commit_text()
        self.p.reset(2)
        self.assertEqual(self.last()["stages"][2]["dpi"], 1600)

    def test_text(self):
        self.p.entry.set_text("1650")
        self.p.commit_text()
        self.assertEqual(self.last()["stages"][2]["dpi"], 1700, "step 100 on the Haste Wireless")
        self.p.entry.set_text("fast")
        self.p.commit_text()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.p.entry.get_text(), "1700", "invalid text puts the old value back")

    def test_slider_is_piecewise_linear_and_waits(self):
        self.p._on_change_value(self.p.scale, Gtk.ScrollType.JUMP, dpi.position(self.p.c, 3000))
        self.assertEqual((self.p.entry.get_text(), self.sent), ("3000", []), "dragging waits before sending")
        self.updaters["dpi_stages"](table())  # an older read arriving meanwhile doesn't move the thumb back
        self.assertEqual(self.p.entry.get_text(), "3000")
        self.p._send()
        self.assertEqual(self.last()["stages"][2]["dpi"], 3000)

    def test_arrow_keys_move_one_step(self):
        v = self.p.scale.get_value()
        self.p._on_change_value(self.p.scale, Gtk.ScrollType.STEP_RIGHT, v + 0.1)
        self.assertEqual(self.p.entry.get_text(), "1700")
        v = self.p.scale.get_value()
        self.p._on_change_value(self.p.scale, Gtk.ScrollType.PAGE_LEFT, v - 1)
        self.assertEqual(self.p.entry.get_text(), "1600", "Page keys go to the previous stop")

    def test_color(self):
        self.p.picker._pick("#0091ff")
        self.assertEqual(self.last()["stages"][2]["color"], (0, 145, 255))
        n = len(self.sent)
        self.p.select(0)  # shows stage 1's red in the picker: not a change
        self.assertEqual(len(self.sent), n)

    def test_dpi_button_moves_the_selection(self):
        self.p.select(0)
        self.updaters["dpi_stages"](table(active=3))
        self.assertEqual(self.p.selected, 3)
        self.assertTrue(self.p.cards[3].radio.get_active())


if __name__ == "__main__":
    unittest.main()
