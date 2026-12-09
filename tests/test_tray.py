import unittest
from unittest import mock

try:
    from hyperx_linux.gui import tray
except ImportError:  # PyGObject not installed (the CI unit job)
    tray = None


@unittest.skipIf(tray is None, "PyGObject not installed")
class TrayMenuIds(unittest.TestCase):
    """Menu events carry an item id but no layout revision: a menu left open while a device
    (dis)connects must not run the item that moved into the clicked one's place."""

    def setUp(self):
        patches = [
            mock.patch.object(tray.Gio, "bus_get_sync", return_value=mock.MagicMock()),
            mock.patch.object(tray.Gio, "bus_own_name_on_connection"),
            mock.patch.object(tray.Gio, "bus_watch_name_on_connection"),
            mock.patch.object(tray.GLib, "idle_add", side_effect=lambda fn: fn()),
            mock.patch.object(tray.os.path, "exists", return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.tray = tray.Tray(app_id="test", title="Test", on_activate=lambda: None)
        self.ran: list[str] = []

    def item(self, key: str, **kw) -> "tray.MenuItem":
        return tray.MenuItem(label=kw.pop("label", key.title()), key=key,
                             action=lambda: self.ran.append(key), **kw)

    def menu(self, *devices: str) -> list:
        items = []
        for d in devices:
            items += [self.item(f"status:{d}", label=f"{d}: Connected", enabled=False), self.item(f"mic:{d}")]
        return items + [tray.MenuItem(separator=True), self.item("open"), self.item("quit")]

    def ids(self) -> dict[str, int]:
        _rev, (_root, _props, children) = self.tray._layout().unpack()
        return {self.tray._by_id[i].key or "separator": i for i, _p, _c in children}

    def test_items_keep_their_id_when_others_are_added(self):
        self.tray.set_menu(self.menu("b"))
        before = self.ids()
        self.tray.set_menu(self.menu("a", "b"))
        after = self.ids()
        for key, item_id in before.items():
            self.assertEqual(after[key], item_id, key)

    def test_click_on_a_removed_item_runs_nothing(self):
        self.tray.set_menu(self.menu("a"))
        mic = self.ids()["mic:a"]
        self.tray.set_menu(self.menu())  # headset unplugged while the menu was open
        self.assertFalse(self.tray._fire(mic, "clicked"))
        self.assertEqual(self.ran, [])

    def test_ids_are_never_reused(self):
        self.tray.set_menu(self.menu("a"))
        old = set(self.ids().values())
        self.tray.set_menu(self.menu("b"))
        new = self.ids()
        self.assertFalse(old & {new["status:b"], new["mic:b"]})

    def test_click_runs_the_item(self):
        self.tray.set_menu(self.menu("a", "b"))
        self.assertTrue(self.tray._fire(self.ids()["mic:b"], "clicked"))
        self.assertEqual(self.ran, ["mic:b"])

    def test_same_label_without_key_gets_its_own_id(self):
        self.tray.set_menu([tray.MenuItem(label="Same"), tray.MenuItem(label="Same"),
                            tray.MenuItem(separator=True), tray.MenuItem(separator=True)])
        self.assertEqual(len(self.tray._by_id), 4)

    def test_group_properties_list_the_current_items(self):
        self.tray.set_menu(self.menu("a"))
        invocation = mock.MagicMock()
        self.tray._menu_call(None, None, None, None, "GetGroupProperties",
                             tray.GLib.Variant("(aias)", ([], [])), invocation)
        (props,) = invocation.return_value.call_args[0][0].unpack()
        self.assertEqual([i for i, _p in props], [0, *self.ids().values()])



@unittest.skipIf(tray is None, "PyGObject not installed")
class TrayHost(unittest.TestCase):
    """Whether a StatusNotifierWatcher (the panel side) is there to show the icon."""

    def setUp(self):
        patches = [
            mock.patch.object(tray.Gio, "bus_get_sync", return_value=mock.MagicMock()),
            mock.patch.object(tray.Gio, "bus_own_name_on_connection"),
            mock.patch.object(tray.os.path, "exists", return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.events: list[bool] = []
        with mock.patch.object(tray.Gio, "bus_watch_name_on_connection") as watch:
            self.tray = tray.Tray(app_id="test", title="Test", on_activate=lambda: None,
                                  on_shown=self.events.append)
        self.appeared, self.vanished = watch.call_args.args[3:5]

    def test_unknown_until_the_bus_answers(self):
        self.assertIsNone(self.tray.shown)
        self.assertEqual(self.events, [])

    def test_no_watcher(self):  # vanilla GNOME
        self.vanished(None, tray.WATCHER)
        self.assertFalse(self.tray.shown)
        self.assertEqual(self.events, [False])

    def test_panel_restart(self):
        self.appeared(None, tray.WATCHER, ":1.5")
        self.vanished(None, tray.WATCHER)
        self.appeared(None, tray.WATCHER, ":1.9")
        self.assertEqual(self.events, [True, False, True])
        self.assertEqual(self.tray._bus.call.call_count, 2)  # registered with each new watcher


try:
    from hyperx_linux.gui import app as gui_app
except (ImportError, ValueError):  # no GTK 4 / libadwaita
    gui_app = None


@unittest.skipIf(gui_app is None, "GTK 4 / libadwaita not installed")
class AppWithoutTray(unittest.TestCase):
    """With no tray, a hidden window could only come back by launching the app again."""

    def setUp(self):
        with mock.patch.object(gui_app, "Manager"), mock.patch.object(gui_app, "Notifier"):
            self.app = gui_app.App()
        self.app.manager.config = {"notifications": True}
        self.app._quit = mock.Mock()

    def test_closing_the_window_quits_without_a_tray(self):
        self.app.tray = None
        self.assertFalse(self.app._on_close_request(None))
        self.app._quit.assert_called_once()

    def test_closing_the_window_hides_it_with_a_tray(self):
        self.app.tray = mock.Mock(shown=True)
        self.app._on_close_request(None)
        self.app._quit.assert_not_called()

    def test_background_start_without_a_tray_says_how_to_open_it_once(self):
        self.app._on_tray_shown(False)
        self.app._on_tray_shown(True)
        self.app._on_tray_shown(False)
        self.app.notifier.notify.assert_called_once()
        self.assertEqual(self.app.notifier.notify.call_args.args[0], "background")

    def test_no_notice_when_the_window_is_open(self):
        self.app.window = mock.Mock(get_visible=lambda: True)
        self.app._on_tray_shown(False)
        self.app.notifier.notify.assert_not_called()


@unittest.skipIf(gui_app is None, "GTK 4 / libadwaita not installed")
class ScreenLock(unittest.TestCase):
    """Lighting streams pause while logind says the session is locked."""

    def watch(self, locked_now=False):
        with mock.patch.object(gui_app, "Manager"), mock.patch.object(gui_app, "Notifier"):
            app = gui_app.App()
        GLib = gui_app.GLib
        bus = mock.Mock()
        bus.call_sync.side_effect = [GLib.Variant("(o)", ("/org/freedesktop/login1/session/_3",)),
                                     GLib.Variant("(v)", (GLib.Variant("b", locked_now),))]
        with mock.patch.object(gui_app.Gio, "bus_get_sync", return_value=bus):
            app._watch_lock()
        args = bus.signal_subscribe.call_args.args
        self.assertEqual(args[2:5], ("PropertiesChanged", "/org/freedesktop/login1/session/_3",
                                     "org.freedesktop.login1.Session"))

        def changed(props):
            params = GLib.Variant("(sa{sv}as)", ("org.freedesktop.login1.Session", props, []))
            args[-1](None, None, None, None, None, params)
        return app.manager, changed

    def test_lock_pauses_and_unlock_resumes(self):
        manager, changed = self.watch()
        manager.resume.assert_called_once_with("lock")  # unlocked when the app starts
        changed({"LockedHint": gui_app.GLib.Variant("b", True)})
        manager.pause.assert_called_once_with(timeout=None, reason="lock")
        changed({"IdleHint": gui_app.GLib.Variant("b", True)})  # other properties change nothing
        self.assertEqual((manager.pause.call_count, manager.resume.call_count), (1, 1))
        changed({"LockedHint": gui_app.GLib.Variant("b", False)})
        self.assertEqual(manager.resume.call_count, 2)

    def test_started_while_locked(self):
        manager, _changed = self.watch(locked_now=True)
        manager.pause.assert_called_once_with(timeout=None, reason="lock")

    def test_without_logind_nothing_is_followed(self):
        with mock.patch.object(gui_app, "Manager"), mock.patch.object(gui_app, "Notifier"):
            app = gui_app.App()
        bus = mock.Mock()
        bus.call_sync.side_effect = gui_app.GLib.Error("no logind")
        with mock.patch.object(gui_app.Gio, "bus_get_sync", return_value=bus):
            app._watch_lock()
        bus.signal_subscribe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
