"""The mice's labelled pictures (controls.DeviceArt, drivers/mouse_layouts.py) and how they are drawn
(gui/mouse.py): NGENUITY's fit and leader rules, and layouts that stay inside their canvas."""
import os
import types
import unittest
from unittest import mock

from hyperx_linux import buttons
from hyperx_linux import controls as C
from hyperx_linux.buttons import MOUSE_BUTTONS
from hyperx_linux.drivers import Kind, Support
from hyperx_linux.drivers import mouse_layouts
from hyperx_linux.drivers.mouse_dseries import Dart, DartCable, HasteWireless, HasteWirelessCable

try:
    import cairo

    from hyperx_linux.gui import art, mouse
    HAVE_CAIRO = True
except (ImportError, ValueError):  # pycairo, PyGObject or Pango not installed (the CI unit job)
    HAVE_CAIRO = False
try:
    from hyperx_linux.gui import compat
    from hyperx_linux.gui.page import DevicePage, Gtk
    HAVE_GTK = HAVE_CAIRO and compat.CAIRO and Gtk.init_check()
except (ImportError, ValueError):
    HAVE_GTK = False

LAYOUTS = (mouse_layouts.HASTE_WIRELESS, mouse_layouts.DART)
REMAPPABLE = {button for button, _label in MOUSE_BUTTONS.values()}


def widgets(root):
    """The widgets under root (root first), in tree order."""
    yield root
    child = root.get_first_child()
    while child is not None:
        yield from widgets(child)
        child = child.get_next_sibling()


class Fit(unittest.TestCase):
    def setUp(self):
        self.a = C.DeviceArt(canvas=(800, 400), art="x.png", art_rect=(300, 0, 200, 400), labels=(
            C.ButtonLabel("right", "MOUSE RIGHT", (620, 20, 180, 60), (620, 50), (560, 50), (450, 100)),))

    def test_wide_space_is_limited_by_the_height_and_centred(self):
        scale, x, y = self.a.fit(1092, 250)  # less the margin: 1000 x 200
        self.assertAlmostEqual(scale, 0.5)
        self.assertAlmostEqual(x, (1092 - 400) / 2)
        self.assertAlmostEqual(y, (250 - 200) / 2)

    def test_tall_space_is_limited_by_the_width(self):
        scale, x, y = self.a.fit(492, 1000)  # 400 wide less the margin
        self.assertAlmostEqual(scale, 0.5)
        self.assertAlmostEqual(x, 46)
        self.assertAlmostEqual(y, 400)

    def test_no_room_draws_nothing(self):
        self.assertEqual(self.a.fit(50, 40)[0], 0)
        self.assertIsNone(self.a.label_at(10, 10, 50, 40))

    def test_label_at_finds_the_box_in_widget_coordinates(self):
        scale, ox, oy = self.a.fit(1092, 450)
        inside = (ox + 700 * scale, oy + 40 * scale)
        self.assertEqual(self.a.label_at(*inside, 1092, 450).button, "right")
        self.assertIsNone(self.a.label_at(ox + 100 * scale, oy + 40 * scale, 1092, 450))

    def test_leader_bends_at_95_percent_of_the_way_to_the_corner(self):
        start, a, corner, b, end = C.leader_points(self.a.labels[0])
        self.assertEqual((start, corner, end), ((620, 50), (560, 50), (450, 100)))
        self.assertAlmostEqual(a[0], 620 - 60 * 0.95)
        self.assertAlmostEqual(a[1], 50)
        self.assertAlmostEqual(b[0], 450 + 110 * 0.95)
        self.assertAlmostEqual(b[1], 100 - 50 * 0.95)


class Layouts(unittest.TestCase):
    def test_drivers_declare_their_art(self):
        self.assertIs(HasteWireless.art, mouse_layouts.HASTE_WIRELESS)
        self.assertIs(HasteWirelessCable.art, mouse_layouts.HASTE_WIRELESS)
        self.assertIs(Dart.art, mouse_layouts.DART)
        self.assertIs(DartCable.art, mouse_layouts.DART)

    def test_labels_name_the_remappable_buttons_and_dpi_never_left(self):
        for a in LAYOUTS:
            buttons = [lb.button for lb in a.labels]
            self.assertEqual(len(buttons), len(set(buttons)))
            self.assertEqual(set(buttons), REMAPPABLE | {"dpi"})

    def test_everything_is_inside_the_canvas_and_boxes_do_not_overlap(self):
        for a in LAYOUTS:
            cw, ch = a.canvas
            ax, ay, aw, ah = a.art_rect
            self.assertTrue(0 <= ax and ax + aw <= cw and 0 <= ay and ay + ah <= ch)
            for x, y, w, h in a.leds:
                self.assertTrue(ax <= x and x + w <= ax + aw and ay <= y and y + h <= ay + ah)
            boxes = [lb.box for lb in a.labels]
            for i, (x, y, w, h) in enumerate(boxes):
                self.assertTrue(0 <= x and x + w <= cw and 0 <= y and y + h <= ch)
                for x2, y2, w2, h2 in boxes[i + 1:]:
                    self.assertFalse(x < x2 + w2 and x2 < x + w and y < y2 + h2 and y2 < y + h)

    def test_leaders_leave_the_inner_edge_of_their_box_and_end_on_the_mouse(self):
        for a in LAYOUTS:
            ax, ay, aw, ah = a.art_rect
            for lb in a.labels:
                x, y, w, h = lb.box
                left = x + w < ax
                self.assertEqual(lb.start[0], x + w if left else x)
                self.assertTrue(y <= lb.start[1] <= y + h)
                self.assertEqual(lb.corner[1], lb.start[1])  # level from the box
                self.assertTrue(ax <= lb.end[0] <= ax + aw and ay <= lb.end[1] <= ay + ah, lb)

    def test_pictures_are_shipped(self):
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hyperx_linux", "data", "art")
        for a in LAYOUTS:
            if a.art.endswith(".png"):
                self.assertTrue(os.path.isfile(os.path.join(root, a.art)), a.art)


@unittest.skipUnless(HAVE_CAIRO, "needs pycairo and PyGObject with Pango")
class Render(unittest.TestCase):
    W, H = 760, 430

    def draw(self, a, **kw):
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, self.W, self.H)
        mouse.render(cairo.Context(surface), a, self.W, self.H, **kw)
        surface.flush()
        return surface

    def pixel(self, surface, cx, cy, a):
        """(r, g, b, alpha) at canvas point (cx, cy)."""
        scale, ox, oy = a.fit(self.W, self.H)
        x, y = round(ox + cx * scale), round(oy + cy * scale)
        data = surface.get_data()
        o = y * surface.get_stride() + x * 4
        b, g, r, alpha = data[o:o + 4]  # premultiplied BGRA, little-endian
        return r, g, b, alpha

    def test_the_wheel_shows_the_led_colour_through_the_picture(self):
        a = mouse_layouts.HASTE_WIRELESS
        ax, ay = a.art_rect[:2]
        strip = [(ax + x, ay + 100) for x in range(153, 164)]  # across the wheel's right LED strip
        on, off = self.draw(a, led=(0, 1, 0)), self.draw(a, led=None)
        lit = max((self.pixel(on, x, y, a) for x, y in strip), key=lambda p: p[1])
        dark = max((self.pixel(off, x, y, a) for x, y in strip), key=lambda p: p[1])
        self.assertGreater(lit[1], 120)
        self.assertGreater(lit[1], lit[0] + 60)
        self.assertLess(dark[1], 60)

    def test_drawing_with_holes_for_the_leds(self):
        a = mouse_layouts.DART
        lx, ly, lw, lh = a.leds[1]  # the logo
        r, g, b, _alpha = self.pixel(self.draw(a, led=(1, 0, 0)), lx + lw / 2, ly + lh / 2, a)
        self.assertGreater(r, 200)
        self.assertLess(g, 60)
        self.assertIn("dart", art.DRAWINGS)

    def test_every_state_draws(self):
        for state in ("default", "hover", "selected", "inaccessible", "disabled"):
            for dark in (True, False):
                self.draw(mouse_layouts.HASTE_WIRELESS, led=(1, 1, 1), dark=dark,
                          states={"forward": state}, texts={"middle": "Media: Play/pause and a long text"})

    def test_too_small_draws_nothing(self):
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 60, 40)
        mouse.render(cairo.Context(surface), mouse_layouts.DART, 60, 40, led=(1, 0, 0))
        surface.flush()
        self.assertEqual(set(bytes(surface.get_data())), {0})


@unittest.skipUnless(HAVE_GTK, "needs PyGObject with GTK 4, cairo support and a display")
class Page(unittest.TestCase):
    """The Haste Wireless's page: the labelled picture as its preview, picked from on the Buttons tab."""

    def setUp(self):
        bmap = buttons.button_control(set(MOUSE_BUTTONS), (), buttons.MOUSE)
        self.sent = []
        self.session = types.SimpleNamespace(
            controls=HasteWireless.controls + (bmap, buttons.MACROS, buttons.last_control(buttons.MOUSE)),
            values={"color": (0, 255, 0), "brightness": 100, "buttons": {"back": "media:play-pause"}},
            name=HasteWireless.name, variant="2.4 GHz dongle", support=Support.VERIFIED, kind=Kind.MOUSE,
            art=HasteWireless.art, can_write=lambda c: True, writable=True, online=True,
            driver_id="HasteWireless",
            # the Settings tab (Save to mouse) shows the device rows too
            info=types.SimpleNamespace(usb_id="03f0:028e", path="/dev/hidraw-test", interface=2, bcd_device=None))
        self.page = DevicePage(self.session, lambda _s, cid, v, live: self.sent.append((cid, v)),
                               lambda: 20, lambda _s, _n: None)
        self.preview = self.page.mouse
        self.panel = self.page.buttons_panel

    def test_preview_shows_the_colour_and_the_remaps(self):
        self.assertIsNotNone(self.preview)
        self.assertEqual(self.preview.led(), (0, 1, 0))
        self.page.apply("brightness", 0)
        self.assertIsNone(self.preview.led())
        self.page.apply("brightness", 50)
        self.assertAlmostEqual(self.preview.led()[1], 0.65)
        texts = self.preview.texts()
        self.assertEqual(texts["back"], "Media: Play/pause")
        self.assertEqual(texts["forward"], "MOUSE 5")
        self.page.apply("buttons", {"forward": "disabled"})
        self.assertEqual(self.preview.texts()["back"], "MOUSE 4")
        self.assertEqual(self.preview.states()["forward"], "disabled")

    def test_boxes_are_picked_only_on_the_buttons_tab(self):
        self.page.panel.select("lights")
        self.assertEqual(self.preview.mode, "view")
        self.assertEqual(self.preview.states().get("dpi", "default"), "default")
        self.page.panel.select("buttons")
        self.assertEqual(self.preview.mode, "select")
        self.assertEqual(self.preview.states()["dpi"], "inaccessible")
        self.assertEqual(self.preview.pickable, {"right", "middle", "back", "forward"})

    def at(self, x, y):
        with mock.patch.object(self.preview, "get_width", return_value=760), \
                mock.patch.object(self.preview, "get_height", return_value=430):
            self.preview._click_at(x, y)

    def click(self, button):
        a = self.preview.art
        lb = next(lb for lb in a.labels if lb.button == button)
        scale, ox, oy = a.fit(760, 430)
        self.at(ox + (lb.box[0] + lb.box[2] / 2) * scale, oy + (lb.box[1] + lb.box[3] / 2) * scale)

    def test_the_buttons_tab_is_the_ngenuity_picker(self):
        self.assertNotIn("buttons", self.page.rows)
        self.assertIsNotNone(self.panel)
        editor = set(widgets(self.panel.macros_row))  # the macro editor keeps its play-mode dropdown
        self.assertFalse([w for w in widgets(self.panel) if isinstance(w, Gtk.DropDown) and w not in editor])
        rows = [w.cid for w in widgets(self.panel.categories) if isinstance(w, Gtk.ListBoxRow)]
        self.assertEqual(rows, ["keys", "macro", "other"])

    def test_nothing_selected_dims_the_picker(self):
        self.page.panel.select("buttons")
        p = self.panel
        for w in (p.picker, p.reset, p.other_caps["disabled"]):
            self.assertFalse(w.is_sensitive(), w)
        self.assertEqual(p.title.get_label(), "Click a button on the mouse to change it")
        self.assertTrue(p.categories.is_sensitive())

    def test_a_click_on_a_box_selects_it_and_empties_its_box(self):
        self.page.panel.select("buttons")
        p = self.panel
        self.click("forward")
        self.assertEqual(self.preview.selected, "forward")
        self.assertEqual(self.preview.states()["forward"], "selected")
        self.assertEqual(self.preview.texts()["forward"], "")
        self.assertEqual(self.sent, [])
        self.assertEqual(p.selected, "forward")
        self.assertTrue(p.picker.is_sensitive())
        self.assertEqual(p.title.get_label(), "Front side button (mouse 5, forward)")
        self.assertEqual(p.now.get_label(), "Now: Original function")
        self.click("dpi")  # the firmware's: nothing happens
        self.assertEqual(self.preview.selected, "forward")
        self.assertEqual(p.selected, "forward")
        self.click("back")
        self.assertEqual(self.preview.texts()["forward"], "MOUSE 5")
        self.assertEqual(self.preview.texts()["back"], "")
        self.assertEqual(p.now.get_label(), "Now: Media: Play/pause")
        self.assertTrue(p.picker.caps["media:play-pause"].has_css_class("hx-current"))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.preview.actions, {"back": "media:play-pause"})

    def test_a_keycap_sends_the_new_action_and_the_box_shows_it(self):
        self.page.panel.select("buttons")
        self.click("back")
        self.panel.picker.caps["a"].emit("clicked")
        self.assertEqual(self.sent[-1], ("buttons", {"back": "a"}))
        self.assertIsNone(self.preview.blank)
        self.page.apply("buttons", {"back": "a"})
        self.assertEqual(self.preview.texts()["back"], "A")
        self.assertEqual(self.preview.selected, "back")
        self.assertEqual(self.panel.selected, "back")
        self.assertEqual(self.panel.now.get_label(), "Now: A")
        self.assertTrue(self.panel.picker.caps["a"].has_css_class("hx-current"))

    def test_releasing_restores_the_old_text(self):
        self.page.panel.select("buttons")
        p = self.panel
        self.click("back")
        self.at(1, 1)  # beside the boxes
        self.assertEqual(self.preview.texts()["back"], "Media: Play/pause")
        self.assertFalse(p.picker.is_sensitive())
        self.click("forward")
        self.page.panel.select("lights")  # another tab lets it go
        self.assertIsNone(self.preview.selected)
        self.assertIsNone(p.selected)
        self.assertIsNone(self.preview.blank)
        self.assertFalse(p.picker.is_sensitive())
        self.assertEqual(self.sent, [])

    def test_reset_and_other_actions_change_only_the_selected_button(self):
        self.page.panel.select("buttons")
        p = self.panel
        self.click("back")
        p.reset.emit("clicked")
        self.assertEqual(self.sent[-1], ("buttons", {}))
        self.click("forward")
        p.show_page("other")
        self.assertEqual(p.pages.get_visible_child_name(), "other")
        p.other_caps["disabled"].emit("clicked")
        self.assertEqual(self.sent[-1], ("buttons", {"back": "media:play-pause", "forward": "disabled"}))
        p.other_caps["default"].emit("clicked")
        self.assertEqual(self.sent[-1], ("buttons", {"back": "media:play-pause"}))
        n = len(self.sent)
        p.command.set_text("   ")
        p.save.emit("clicked")
        self.assertEqual(len(self.sent), n)
        p.command.set_text("playerctl next")
        p.save.emit("clicked")
        self.assertEqual(self.sent[-1], ("buttons", {"back": "media:play-pause", "forward": "run:playerctl next"}))

    def test_macros_can_be_given_to_the_selected_button(self):
        self.page.panel.select("buttons")
        p = self.panel
        self.page.apply("button_macros", {"copy": {"steps": "ctrl+c", "mode": "once"}})
        self.assertIn("copy", p.macro_caps)
        self.assertFalse(p.macro_empty.get_visible())
        self.assertTrue(p.macros_row.is_sensitive())
        self.click("forward")
        p.macro_caps["copy"].emit("clicked")
        self.assertEqual(self.sent[-1], ("buttons", {"back": "media:play-pause", "forward": "macro:copy"}))

    def test_clicks_do_nothing_outside_the_buttons_tab(self):
        self.page.panel.select("lights")
        self.click("forward")
        self.assertIsNone(self.preview.selected)
        self.assertIsNone(self.panel.selected)

    def test_read_only_session_picks_nothing(self):
        self.session.can_write = lambda c: False
        page = DevicePage(self.session, lambda *_a: None, lambda: 20, lambda _s, _n: None)
        page.panel.select("buttons")
        self.assertEqual(page.mouse.pickable, set())
        self.assertEqual(page.mouse.states()["forward"], "inaccessible")
        self.assertFalse(page.buttons_panel.picker.is_sensitive())



@unittest.skipUnless(HAVE_GTK, "needs PyGObject with GTK 4, cairo support and a display")
class HeadsetPage(unittest.TestCase):
    """A headset has no picture to pick buttons on: its Buttons tab keeps a row with a dropdown per button."""

    def setUp(self):
        self.sent = []
        self.session = types.SimpleNamespace(
            controls=(buttons.button_control({164, 163}, buttons.DEVICE_ACTIONS, buttons.HEADSET), buttons.MACROS,
                      buttons.LAST),
            values={}, name="Cloud", variant="", support=Support.VERIFIED, kind=Kind.HEADSET, art=None,
            can_write=lambda c: True, writable=True, online=True, driver_id="Cloud")
        self.page = DevicePage(self.session, lambda _s, cid, v, live: self.sent.append((cid, v)),
                               lambda: 20, lambda _s, _n: None)

    def test_the_buttons_tab_keeps_the_dropdown_rows(self):
        self.assertIsNone(self.page.mouse)
        self.assertIsNone(self.page.buttons_panel)
        row = self.page.rows["buttons"]
        self.assertTrue(hasattr(row, "set_macros"))
        self.assertNotIn("pick", vars(row))  # only Gtk.Widget.pick(x, y, flags) is left
        dropdowns = [w for w in widgets(row) if isinstance(w, Gtk.DropDown)]
        self.assertEqual(len(dropdowns), 2)
        dropdowns[0].set_selected(1)  # play/pause comes first; 1: "Disabled"
        self.assertEqual(self.sent, [("buttons", {"play_pause": "disabled"})])

if __name__ == "__main__":
    unittest.main()
