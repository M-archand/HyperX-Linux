import io
import os
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from hyperx_linux import cli, diag, lock
from hyperx_linux import controls as C
from hyperx_linux import manager
from hyperx_linux.config import Config
from hyperx_linux.drivers import ngenuity_kb as O
from hyperx_linux.hid import NodeInfo, parse_descriptor
from hyperx_linux.lock import APP, Busy, DeviceLock, read_snapshot
from tests.test_manager import StreamingDriver
from tests.test_origins65 import FakeKeyboard


class LockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(tmp.name, "run", "devices.lock")

    def test_second_holder_is_told_who_has_the_devices(self):
        with DeviceLock(APP, [self.path]):
            with self.assertRaises(Busy) as caught:
                DeviceLock("hyperx-linux set", [self.path]).acquire()
        self.assertEqual((caught.exception.holder, caught.exception.pid), (APP, os.getpid()))
        self.assertIn("the HyperX Linux app", str(caught.exception))

    def test_released_on_exit_and_acquire_is_idempotent(self):
        first = DeviceLock("hyperx-linux listen", [self.path])
        first.acquire()
        first.acquire()
        first.release()
        with DeviceLock(APP, [self.path]) as second:
            self.assertTrue(second.held)
        self.assertFalse(second.held)

    def test_all_or_nothing_over_several_paths(self):
        other = os.path.join(self.dir, "flatpak", "devices.lock")
        with DeviceLock(APP, [other]):  # e.g. the Flatpak app
            host = DeviceLock("hyperx-linux get", [self.path, other])
            with self.assertRaises(Busy):
                host.acquire()
            self.assertFalse(host.held)
            DeviceLock("probe", [self.path]).acquire()  # the first one was let go

    def test_an_unusable_folder_does_not_block_everything(self):
        blocker = os.path.join(self.dir, "file")
        open(blocker, "w").close()
        with self.assertLogs(lock.log):
            DeviceLock(APP, [os.path.join(blocker, "devices.lock")]).acquire()

    def test_snapshot_is_read_through_the_holder_and_goes_with_it(self):
        app = DeviceLock(APP, [self.path])
        app.acquire()
        app.write_snapshot({"time": 1.0, "devices": {"/dev/hidraw7": {"online": True}}})
        with self.assertRaises(Busy) as caught:
            DeviceLock("hyperx-linux diag", [self.path]).acquire()
        self.assertEqual(read_snapshot(caught.exception)["devices"], {"/dev/hidraw7": {"online": True}})
        self.assertEqual(oct(os.stat(os.path.join(os.path.dirname(self.path), "devices.json")).st_mode & 0o777),
                         "0o600")
        app.release()
        self.assertIsNone(read_snapshot(caught.exception))  # no stale copy after the app quits

    def test_a_waiting_app_is_seen_until_it_has_the_devices(self):
        command, app = DeviceLock("hyperx-linux listen", [self.path]), DeviceLock(APP, [self.path])
        command.acquire()
        self.assertFalse(command.wanted())
        for _scan in range(2):  # the app says so at every scan while it waits
            with self.assertRaises(Busy) as caught:
                app.acquire()
            app.want(caught.exception)
            self.assertTrue(command.wanted())
        command.release()
        self.assertTrue(command.wanted())  # the command waits for the app to take them before it asks it
        app.acquire()
        self.assertFalse(command.wanted())
        app.release()

    def test_an_app_that_stops_waiting_is_not_waited_for(self):
        command, app = DeviceLock("hyperx-linux listen", [self.path]), DeviceLock(APP, [self.path])
        with command:
            with self.assertRaises(Busy) as caught:
                app.acquire()
            app.want(caught.exception)
            app.release()  # it quit
            self.assertFalse(command.wanted())

    def test_host_also_claims_the_flatpak_runtime_folder(self):
        runtime = os.path.join(self.dir, "run")
        os.makedirs(os.path.join(runtime, "app", lock.APP_ID))
        with mock.patch.object(lock, "RUNTIME_DIR", os.path.join(runtime, "hyperx-linux")), \
                mock.patch.object(lock, "FLATPAK_ID", None):
            self.assertEqual(lock.lock_paths(), [os.path.join(runtime, "hyperx-linux", "devices.lock"),
                                                 os.path.join(runtime, "app", lock.APP_ID, "hyperx-linux",
                                                              "devices.lock")])


    def test_host_also_claims_the_original_projects_flatpak(self):
        runtime = os.path.join(self.dir, "run")
        legacy = os.path.join(runtime, "app", "io.github.gabrielroncari.HyperXLinux")
        os.makedirs(legacy)  # its Flatpak ran in this session: both apps mustn't open the devices
        with mock.patch.object(lock, "RUNTIME_DIR", os.path.join(runtime, "hyperx-linux")), \
                mock.patch.object(lock, "FLATPAK_ID", None):
            self.assertEqual(lock.lock_paths(), [os.path.join(runtime, "hyperx-linux", "devices.lock"),
                                                 os.path.join(legacy, "hyperx-linux", "devices.lock")])


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lock_path = os.path.join(tmp.name, "devices.lock")
        self.config_path = os.path.join(tmp.name, "config.json")
        for patcher in (mock.patch.object(lock, "lock_paths", lambda: [self.lock_path]),
                        mock.patch.object(cli, "Config", lambda: Config(self.config_path))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def keyboard(self, driver=O.AlloyOrigins65, node=None) -> FakeKeyboard:
        node = node or FakeKeyboard()
        info = types.SimpleNamespace(path="/dev/hidraw7", usb_path="1-4", usb_id="0951:16e6", vid=0x0951, pid=0x16E6)
        for patcher in (mock.patch.object(manager, "Node", lambda i: node),
                        mock.patch.object(cli, "discover", lambda: ({"1-4": (info, driver)}, []))):
            patcher.start()
            self.addCleanup(patcher.stop)
        return node

    def test_device_commands_refuse_while_an_app_that_takes_none_runs(self):
        node = self.keyboard()
        with DeviceLock(APP, [self.lock_path]):  # no socket next to it: an older app (see tests/test_ipc.py)
            for argv in (["status"], ["get", "brightness"], ["set", "game-mode", "on"], ["listen"]):
                with self.assertRaises(SystemExit) as caught:
                    cli.main(argv)
                self.assertIn("app is running and doesn't take commands", str(caught.exception.code))
        self.assertEqual(node.features, [])  # nothing sent

    def test_another_command_is_named(self):
        self.keyboard()
        with DeviceLock("hyperx-linux listen", [self.lock_path]):
            with self.assertRaises(SystemExit) as caught:
                cli.main(["status"])
        self.assertIn("'hyperx-linux listen'", str(caught.exception.code))

    def test_diag_skips_device_reads_while_the_app_runs(self):
        with DeviceLock(APP, [self.lock_path]), mock.patch("hyperx_linux.diag.report") as report, \
                redirect_stdout(io.StringIO()):
            cli.main(["diag"])
        self.assertIn("the HyperX Linux app", report.call_args.kwargs["skip_reads"])

    def test_diag_uses_what_the_app_read(self):
        app = DeviceLock(APP, [self.lock_path])
        app.acquire()
        self.addCleanup(app.release)
        snapshot = {"time": 1.0, "devices": {"/dev/hidraw7": {"online": True, "values": {"dpi": "800"}}}}
        app.write_snapshot(snapshot)
        with mock.patch("hyperx_linux.diag.report") as report, redirect_stdout(io.StringIO()):
            cli.main(["diag"])
        self.assertEqual(report.call_args.kwargs["app"], snapshot)

    def test_set_reads_the_profile_before_writing_it(self):
        node = self.keyboard()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["set", "game-mode", "on"]), 0)
        self.assertEqual(err.getvalue(), "")  # stored in the keyboard's profile: no note
        self.assertEqual(node.commands()[:2], [0x05, 0x56])  # info and profile read first
        write = next(i for i, f in enumerate(node.features) if f[1] == 0x04 and f[2] == 0x57)
        stored = node.features[write + 1]
        self.assertEqual((stored[5], stored[13]), (1, 0xFF))  # game mode on, brightness kept
        DeviceLock("probe", [self.lock_path]).acquire()  # the command let the devices go

    def set(self, *argv) -> str:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["set", *argv]), 0)
        return err.getvalue()

    def test_note_when_the_device_keeps_it_only_while_it_is_resent(self):
        from hyperx_linux.drivers.keyboards import AlloyEliteRGB
        from tests.fakes import FakeNode
        self.keyboard(AlloyEliteRGB, FakeNode())
        note = self.set("color", "#ff0000")
        self.assertTrue(note.startswith("note: the HyperX Alloy Elite RGB shows this only while it is re-sent"), note)
        self.assertIn("the app keeps it while it runs", note)
        self.assertNotIn("save-lighting", note)
        self.assertEqual(Config(self.config_path).device("AlloyEliteRGB")["color"], [255, 0, 0])  # saved for the app

    def test_streamed_keyboard_lighting_points_to_save_lighting(self):
        self.keyboard()
        self.assertIn("hyperx-linux set save-lighting", self.set("effect", "static"))


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lock = DeviceLock(APP, [os.path.join(tmp.name, "devices.lock")])
        self.lock.acquire()
        self.addCleanup(self.lock.release)
        self.manager = manager.Manager(Config(os.path.join(tmp.name, "config.json")), self.lock)

    def add(self, path, controls, values, online=True, error=None):
        driver = types.SimpleNamespace(controls=controls, values=values)
        self.manager.sessions[path] = types.SimpleNamespace(
            info=types.SimpleNamespace(path=path), driver=driver, online=online, error=error,
            kind=StreamingDriver.kind, name="Keyboard")

    def published(self) -> dict:
        return read_snapshot(Busy(APP, None, self.lock.paths[0]))["devices"]

    def test_values_without_what_the_user_typed(self):
        game = C.Toggle("game_mode", "Game mode", C.Group.KEYS)
        self.add("/dev/hidraw7", (game, O.MACRO_RECORD, O.MACROS),
                 {"game_mode": True, "macro_record": "my password", "macros": {"m": {"steps": "secret"}},
                  "layout": "ANSI"})
        self.manager._publish()
        self.assertEqual(self.published(), {"/dev/hidraw7": {"online": True, "error": None,
                                                             "values": {"game_mode": "True", "layout": "ANSI"}}})

    def test_written_again_only_when_something_changed(self):
        self.add("/dev/hidraw7", (), {"battery": 50})
        with mock.patch.object(self.lock, "write_snapshot", wraps=self.lock.write_snapshot) as write:
            for _ in range(3):
                self.manager._publish()
            self.manager.sessions["/dev/hidraw7"].driver.values["battery"] = 45
            self.manager._publish()
        self.assertEqual(write.call_count, 2)
        self.assertEqual(self.published()["/dev/hidraw7"]["values"], {"battery": "45"})

    def test_report_shows_the_app_values_instead_of_reading(self):
        node = NodeInfo("/dev/hidraw7", 0x0951, 0x0001, 3, "Keyboard", 2, "1-4", 0x0100, parse_descriptor(b""), b"")
        snapshot = {"time": 0, "devices": {"/dev/hidraw7": {"online": True, "error": "device busy",
                                                            "values": {"brightness": "80"}}}}
        with mock.patch.object(diag, "enumerate_nodes", lambda: [node]), \
                mock.patch.object(diag, "find_driver", lambda n: StreamingDriver), \
                mock.patch.object(diag, "Node", side_effect=AssertionError("opened the device")):
            text = diag.report(skip_reads="the HyperX Linux app is using the devices", app=snapshot)
        self.assertIn("- read: by the running app, last change", text)
        self.assertIn("- online: True\n- app error: device busy\n- brightness: 80\n", text)
        self.assertNotIn("skipped", text)


if __name__ == "__main__":
    unittest.main()
