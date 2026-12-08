import os
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from hyperx_linux import manager
from hyperx_linux.config import Config
from hyperx_linux.drivers.base import Driver, Kind, Support
from hyperx_linux.hid import HidError

from .fakes import FakeNode


class BusyDriver(Driver):
    """A keyboard whose live-lighting frames are refused (e.g. another tool holds it)."""
    name = "Busy keyboard"
    kind = Kind.KEYBOARD
    support = Support.COMMUNITY
    ids = ((0x0951, 0x0001, ""),)
    keepalive_seconds = 0.01

    def __init__(self, node, notify):
        super().__init__(node, notify)
        self.keepalives = 0
        self.busy = True

    def keepalive(self) -> None:
        self.keepalives += 1
        if self.busy:
            raise HidError("device busy")


class SessionErrorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.manager = manager.Manager(Config(os.path.join(tmp.name, "config.json")))
        self.errors: list[object] = []
        self.manager.on_change = lambda s, k, v: self.errors.append(v) if k == "error" else None
        info = types.SimpleNamespace(path="/dev/hidraw99", usb_path="1-1", vid=0x0951, pid=0x0001)
        with mock.patch.object(manager, "Node", lambda info: FakeNode()):
            self.session = manager.Session(self.manager, info, BusyDriver)
        self.driver = self.session.driver

    def shown(self) -> list[object]:
        return [e for e in self.errors if e]

    def test_repeated_keepalive_failure_is_reported_once(self):
        for _ in range(20):
            self.assertFalse(self.session._safe(self.driver.keepalive, "keepalive"))
        self.assertEqual(self.shown(), ["device busy"])

    def test_other_tasks_succeeding_do_not_repeat_it(self):
        for _ in range(5):
            self.session._safe(self.driver.keepalive, "keepalive")
            self.session._safe(self.driver.poll, "poll")
        self.assertEqual(self.shown(), ["device busy"])

    def test_reported_again_after_the_task_recovers(self):
        self.session._safe(self.driver.keepalive, "keepalive")
        self.driver.busy = False
        self.assertTrue(self.session._safe(self.driver.keepalive, "keepalive"))
        self.driver.busy = True
        self.session._safe(self.driver.keepalive, "keepalive")
        self.assertEqual(self.shown(), ["device busy", "device busy"])

    def test_user_actions_always_report(self):
        for _ in range(2):
            self.session._safe(self.driver.keepalive)
        self.assertEqual(self.shown(), ["device busy", "device busy"])

    def test_failing_keepalive_backs_off(self):
        thread = threading.Thread(target=self.session._run)
        thread.start()
        time.sleep(0.6)
        self.session._stop.set()
        self.session._jobs.put(None)
        thread.join(2)
        # every 10 ms would be ~60 attempts; doubling the wait gives ~6
        self.assertLess(self.driver.keepalives, 15)
        self.assertEqual(self.shown(), ["device busy"])


if __name__ == "__main__":
    unittest.main()
