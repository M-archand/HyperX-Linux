import types
import unittest
from unittest import mock

try:
    from hyperx_linux.gui import window
    from hyperx_linux.gui.window import Gtk, Window
    HAVE_GTK = Gtk.init_check()
except (ImportError, ValueError):  # PyGObject, GTK 4 or libadwaita not installed (the CI unit job)
    HAVE_GTK = False

from hyperx_linux import controls as C
from hyperx_linux.hid import NodeInfo, parse_descriptor


def hid_node(pid, usb_path):
    return NodeInfo(f"/dev/hidraw{pid % 10}", 0x03F0, pid, 3, "HP, Inc HyperX Future Mouse", 0, usb_path, 0x0100,
                    parse_descriptor(b""), b"")


@unittest.skipUnless(HAVE_GTK, "needs PyGObject with GTK 4 and a display")
class ExtraPages(unittest.TestCase):
    """Pages for devices without a session (unsupported, no permission) go when the device does."""

    def setUp(self):
        manager = types.SimpleNamespace(list=lambda: [], unsupported=[], errors={}, failed={})
        self.win = w = types.SimpleNamespace(
            app=types.SimpleNamespace(manager=manager), stack=Gtk.Stack(), pages={}, extra_pages={},
            home=mock.Mock(), _selected="home", _fill_tree=lambda: None,
            _unsupported_page=lambda info: Gtk.Label(label=info.usb_id), _permission_page=Gtk.Box,
            _unsupported_label=lambda info: "Not supported yet")
        for name in ("_add_extra",):  # helpers rebuild() calls on itself
            if hasattr(Window, name):
                setattr(w, name, types.MethodType(getattr(Window, name), w))
        w.stack.add_named(Gtk.Box(), "home")
        self.manager = manager

    def children(self) -> set[str]:
        names, child = set(), self.win.stack.get_first_child()
        while child is not None:
            names.add(self.win.stack.get_page(child).get_name())
            child = child.get_next_sibling()
        return names

    def rebuild(self) -> None:
        with mock.patch.object(window, "display_name", lambda info: info.name):
            Window.rebuild(self.win)

    def test_pages_of_devices_that_are_gone_are_removed(self):
        self.manager.unsupported = [hid_node(0x9998, "1-2")]
        self.manager.errors = {"1-3": "no permission on /dev/hidraw5"}
        self.rebuild()
        self.assertEqual(self.children(), {"home", "unsupported:1-2:03f0:9998", "error:1-3"})
        self.manager.unsupported, self.manager.errors = [], {}
        self.rebuild()
        self.assertEqual(self.children(), {"home"})
        self.assertEqual(self.win.extra_pages, {})

    def test_kept_while_listed(self):
        self.manager.errors = {"1-3": "no permission on /dev/hidraw5"}
        self.rebuild()
        page = self.win.extra_pages["error:1-3"]
        self.rebuild()
        self.assertIs(self.win.extra_pages["error:1-3"], page)

    def test_another_device_on_the_same_port_gets_its_own_page(self):
        self.manager.unsupported = [hid_node(0x9998, "1-2")]
        self.rebuild()
        self.manager.unsupported = [hid_node(0x9997, "1-2")]
        self.rebuild()
        self.assertEqual(self.children(), {"home", "unsupported:1-2:03f0:9997"})

    def test_showing_a_page_that_goes_falls_back_to_home(self):
        self.manager.errors = {"1-3": "no permission on /dev/hidraw5"}
        self.rebuild()
        self.win._selected = "error:1-3"
        self.win.stack.set_visible_child_name("error:1-3")
        self.manager.errors = {}
        self.rebuild()
        self.assertEqual((self.win._selected, self.win.stack.get_visible_child_name()), ("home", "home"))


@unittest.skipUnless(HAVE_GTK, "needs PyGObject with GTK 4 and a display")
class RulesBanner(unittest.TestCase):
    """The rules banner also shows when remapped buttons can't be read, Flatpak included."""

    def setUp(self):
        from gi.repository import Adw
        self.clipboard = mock.Mock()
        self.win = types.SimpleNamespace(
            pages={}, rules_banner=Adw.Banner(title="old rules", revealed=False), toasts=Adw.ToastOverlay(),
            toast=lambda text: None, get_clipboard=lambda: self.clipboard, _can_install=False,
            _update_rules=mock.Mock())

    def test_a_buttons_permission_error_reveals_it(self):
        from hyperx_linux.buttons import NO_INPUT_PERMISSION
        Window.on_change(self.win, types.SimpleNamespace(key="mouse"), "error", "some other error")
        self.assertFalse(self.win.rules_banner.get_revealed())
        Window.on_change(self.win, types.SimpleNamespace(key="mouse"), "error", f"{NO_INPUT_PERMISSION}: rules")
        self.assertTrue(self.win.rules_banner.get_revealed())
        self.assertNotEqual(self.win.rules_banner.get_title(), "old rules")

    def test_without_admin_rights_its_button_copies_the_command(self):
        with mock.patch.object(window, "IN_FLATPAK", True), mock.patch.object(window, "system_group", lambda: None):
            Window._on_rules_banner(self.win)
        self.clipboard.set.assert_called_once_with(window.install_command(True))
        self.win._update_rules.assert_not_called()

    def test_the_copied_command_keeps_the_systems_group(self):
        with mock.patch.object(window, "IN_FLATPAK", True), \
                mock.patch.object(window, "system_group", lambda: "hyperx"):
            Window._on_rules_banner(self.win)
        self.assertIn(" udev-rules --group hyperx | sudo tee ", self.clipboard.set.call_args.args[0])

    def test_outdated_rules_show_it_without_admin_rights_too(self):
        # the Flatpak (and a system without pkexec) used to keep it hidden: users only found out when a
        # remap failed
        groups = []
        for can_install, label in ((False, window._("Copy command")), (True, window._("Update"))):
            with mock.patch.object(window, "outdated", lambda group: groups.append(group) or True), \
                    mock.patch.object(window, "system_group", lambda: "hyperx"):
                banner = Window._new_rules_banner(can_install)
            self.assertTrue(banner.get_revealed())
            self.assertEqual(banner.get_button_label(), label)
        self.assertEqual(groups, ["hyperx", "hyperx"])
        with mock.patch.object(window, "outdated", lambda group: False):
            self.assertFalse(Window._new_rules_banner(False).get_revealed())

    def test_with_pkexec_its_button_installs_the_rules(self):
        self.win._can_install = True
        Window._on_rules_banner(self.win)
        self.win._update_rules.assert_called_once()


@unittest.skipUnless(HAVE_GTK, "needs PyGObject with GTK 4 and a display")
class ControlRows(unittest.TestCase):
    """Every control of every driver gets a working row on the installed GTK and libadwaita."""

    def sample(self, c):
        if isinstance(c, C.Toggle):
            return True
        if isinstance(c, C.Range):
            return c.max
        if isinstance(c, C.Choice):
            return c.options[-1][0]
        if isinstance(c, C.Color):
            return (255, 128, 0)
        if isinstance(c, C.Info):
            return "1.0"
        return None

    def test_rows_build_and_show_values(self):
        from hyperx_linux import audio, buttons
        from hyperx_linux.drivers import DRIVERS
        from hyperx_linux.gui import widgets as W
        controls = [c for d in DRIVERS for c in d.controls]
        controls += list(audio.AudioEngine(0x03F0, 1, "Headset", lambda k, v: None).controls)
        controls += [buttons.button_control({164, 115}, buttons.DEVICE_ACTIONS), buttons.MACROS, buttons.LAST]
        built = set()
        for c in controls:
            if type(c) not in W.BUILDERS:
                continue  # battery and equalizer have their own widgets on the device page
            with self.subTest(control=c.id, kind=type(c).__name__):
                row, update = W.BUILDERS[type(c)](c, W.Guard(), lambda *a: None, W.ScrollPassthrough())
                self.assertIsInstance(row, Gtk.Widget)
                update(self.sample(c))
                built.add(type(c))
        self.assertTrue({C.Toggle, C.Range, C.Choice, C.Color, C.Info, C.Action} <= built)

    def test_switch_and_spin_rows_send_changes(self):
        from hyperx_linux.gui import widgets as W
        sent = []
        row, update = W.toggle(C.Toggle("t", "T", C.Group.AUDIO), W.Guard(), lambda *a: sent.append(a), None)
        row.set_active(True)
        dpi = C.Range("dpi", "DPI", C.Group.PERFORMANCE, min=200, max=16000, step=50)
        spin, _update = W.range_(dpi, W.Guard(), lambda *a: sent.append(a), W.ScrollPassthrough())
        self.assertIsInstance(spin, window.Adw.SpinRow)
        self.assertEqual(sent, [("t", True, False)])

    def test_keyboard_colour_picker_and_theme(self):
        from hyperx_linux.gui import keyboard, theme
        picker = keyboard.SwatchPicker(theme.SWATCHES)
        self.assertIsInstance(picker.custom, Gtk.ColorDialogButton)
        theme.apply()  # GTK 4.12+ CSS loading


if __name__ == "__main__":
    unittest.main()
