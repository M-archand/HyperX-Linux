import types
import unittest
from unittest import mock

try:
    from hyperx_linux.gui import window
    from hyperx_linux.gui.window import Gtk, Window
    HAVE_GTK = Gtk.init_check()
except (ImportError, ValueError):  # PyGObject, GTK 4 or libadwaita not installed (the CI unit job)
    HAVE_GTK = False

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


if __name__ == "__main__":
    unittest.main()
