"""The keycap picker of the mouse's Buttons tab: the catalogue (keymap.KEYCAP_GROUPS, runs without GTK)
and the widget (gui/keypicker.py): categories that open and close, search, picks."""
import unittest

from hyperx_linux import keymap

try:
    from hyperx_linux.gui import keypicker
    from hyperx_linux.gui.keypicker import Gtk
    HAVE_GTK = Gtk.init_check()
except (ImportError, ValueError):  # PyGObject, GTK 4 or libadwaita not installed (the CI unit job)
    HAVE_GTK = False


class KeycapGroups(unittest.TestCase):
    def values(self):
        return [v for _gid, _title, values in keymap.KEYCAP_GROUPS for v in values]

    def test_every_key_media_key_and_mouse_action_is_in_exactly_one_category(self):
        values = self.values()
        self.assertEqual(len(values), len(set(values)))
        expected = (set(keymap.KEYS) | {f"media:{k}" for k in keymap.MEDIA}
                    | {f"mouse:{k}" for k in keymap.MOUSE})
        self.assertEqual(set(values), expected)

    def test_categories_and_titles(self):
        self.assertEqual(tuple(g[0] for g in keymap.KEYCAP_GROUPS), ("alphanumeric", "special", "media", "mouse"))
        self.assertEqual(tuple(g[1] for g in keymap.KEYCAP_GROUPS),
                         ("Alphanumeric Keys", "Special Keys", "Media Keys", "Mouse Buttons"))

    def test_every_value_is_a_valid_action(self):
        for v in self.values():
            self.assertEqual(keymap.format_action(keymap.parse_action(v)), v)

    def test_faces_and_names(self):
        for v in self.values():
            face = keymap.keycap_face(v)
            self.assertTrue(face, v)
            self.assertLessEqual(len(face), 9, v)
            self.assertTrue(keymap.keycap_name(v), v)
        for action, face in (("backspace", "BCK SPCE"), ("a", "A"), ("f13", "F13"), ("lctrl", "L-CTRL"),
                             ("pageup", "PG UP"), ("mouse:left", "MOUSE L"), ("mouse:wheel-down", "SCR DOWN")):
            self.assertEqual(keymap.keycap_face(action), face)
        self.assertEqual(keymap.keycap_name("media:mute"), "Mute")
        self.assertEqual(keymap.keycap_name("lbracket"), "[")
        self.assertEqual(keymap.keycap_name("mouse:wheel-up"), "Scroll up")


@unittest.skipUnless(HAVE_GTK, "needs PyGObject with GTK 4 and a display")
class Picker(unittest.TestCase):
    def setUp(self):
        self.picker = keypicker.KeyPicker()
        self.gids = [g[0] for g in keymap.KEYCAP_GROUPS]

    def test_categories_start_closed(self):
        for gid in self.gids:
            self.assertFalse(self.picker.expanded(gid))
            self.assertEqual(self.picker.groups[gid].chevron.get_icon_name(), "pan-end-symbolic")

    def test_a_click_on_a_header_opens_and_closes_its_category(self):
        g = self.picker.groups["special"]
        g.header.emit("clicked")
        self.assertTrue(self.picker.expanded("special"))
        self.assertEqual(g.chevron.get_icon_name(), "pan-down-symbolic")
        self.assertFalse(self.picker.expanded("media"))
        g.header.emit("clicked")
        self.assertFalse(self.picker.expanded("special"))
        self.assertEqual(g.chevron.get_icon_name(), "pan-end-symbolic")

    def test_search_opens_only_the_categories_with_a_match(self):
        p = self.picker
        p.filter("vol")
        self.assertEqual(p.visible_keys("media"), ["media:volume-up", "media:volume-down"])
        self.assertTrue(p.expanded("media"))
        for gid in ("alphanumeric", "special", "mouse"):
            self.assertFalse(p.groups[gid].box.get_visible(), gid)
            self.assertEqual(p.visible_keys(gid), [])
        self.assertTrue(p.groups["media"].box.get_visible())

    def test_search_matches_the_id_the_full_name_and_any_case(self):
        p = self.picker
        p.filter("bracket")
        self.assertEqual(p.visible_keys("alphanumeric"), ["lbracket", "rbracket"])
        p.filter("scroll")
        self.assertEqual(p.visible_keys("mouse"), ["mouse:wheel-up", "mouse:wheel-down"])
        self.assertEqual(p.visible_keys("special"), ["scrolllock"])
        p.filter("CAPS")
        self.assertEqual(p.visible_keys("special"), ["capslock"])

    def test_clearing_the_search_restores_the_categories(self):
        p = self.picker
        p.set_expanded("mouse", True)
        p.filter("a")
        p.filter("")
        self.assertEqual([gid for gid in self.gids if p.expanded(gid)], ["mouse"])
        for gid, _title, values in keymap.KEYCAP_GROUPS:
            self.assertTrue(p.groups[gid].box.get_visible())
            self.assertEqual(p.visible_keys(gid), list(values))

    def test_no_match_says_so(self):
        p = self.picker
        p.filter("zzzz")
        self.assertTrue(p.empty.get_visible())
        p.filter("")
        self.assertFalse(p.empty.get_visible())

    def test_a_keycap_click_reports_its_action(self):
        picked = []
        self.picker.on_pick.append(picked.append)
        self.picker.caps["a"].emit("clicked")
        self.picker.caps["mouse:back"].emit("clicked")
        self.assertEqual(picked, ["a", "mouse:back"])

    def test_the_current_action_is_marked(self):
        p = self.picker
        p.set_current("a")
        self.assertEqual([v for v, cap in p.caps.items() if cap.has_css_class("hx-current")], ["a"])
        p.set_current(None)
        self.assertEqual([v for v, cap in p.caps.items() if cap.has_css_class("hx-current")], [])

    def test_faces_are_plain_text(self):
        cap = keypicker.keycap("<b>&", "<i>", lambda: None, wide=True)
        label = cap.get_child()
        self.assertEqual(label.get_label(), "<b>&")
        self.assertFalse(label.get_use_markup())
        self.assertEqual(cap.get_tooltip_text(), "<i>")


if __name__ == "__main__":
    unittest.main()
