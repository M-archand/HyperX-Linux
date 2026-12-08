import io
import os
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

from hyperx_linux import cli, lock
from hyperx_linux import manager
from hyperx_linux.config import Config
from hyperx_linux.drivers import ngenuity_kb as O
from hyperx_linux.lock import APP, Busy, DeviceLock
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

    def test_host_also_claims_the_flatpak_runtime_folder(self):
        runtime = os.path.join(self.dir, "run")
        os.makedirs(os.path.join(runtime, "app", lock.APP_ID))
        with mock.patch.object(lock, "RUNTIME_DIR", os.path.join(runtime, "hyperx-linux")), \
                mock.patch.object(lock, "FLATPAK_ID", None):
            self.assertEqual(lock.lock_paths(), [os.path.join(runtime, "hyperx-linux", "devices.lock"),
                                                 os.path.join(runtime, "app", lock.APP_ID, "hyperx-linux",
                                                              "devices.lock")])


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

    def keyboard(self) -> FakeKeyboard:
        node = FakeKeyboard()
        info = types.SimpleNamespace(path="/dev/hidraw7", usb_path="1-4", usb_id="0951:16e6", vid=0x0951, pid=0x16E6)
        for patcher in (mock.patch.object(manager, "Node", lambda i: node),
                        mock.patch.object(cli, "discover", lambda: ({"1-4": (info, O.AlloyOrigins65)}, []))):
            patcher.start()
            self.addCleanup(patcher.stop)
        return node

    def test_device_commands_refuse_while_the_app_runs(self):
        node = self.keyboard()
        with DeviceLock(APP, [self.lock_path]):
            for argv in (["status"], ["get", "brightness"], ["set", "game-mode", "on"], ["listen"]):
                with self.assertRaises(SystemExit) as caught:
                    cli.main(argv)
                self.assertIn("app is running", str(caught.exception.code))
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

    def test_set_reads_the_profile_before_writing_it(self):
        node = self.keyboard()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["set", "game-mode", "on"]), 0)
        self.assertEqual(node.commands()[:2], [0x05, 0x56])  # info and profile read first
        write = next(i for i, f in enumerate(node.features) if f[1] == 0x04 and f[2] == 0x57)
        stored = node.features[write + 1]
        self.assertEqual((stored[5], stored[13]), (1, 0xFF))  # game mode on, brightness kept
        DeviceLock("probe", [self.lock_path]).acquire()  # the command let the devices go


if __name__ == "__main__":
    unittest.main()
