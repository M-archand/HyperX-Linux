import io
import logging
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from hyperx_linux import hid, log


class SetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "state", "hyperx-linux", "log")
        # setup() changes process-wide state: put it back for the other tests
        logger = log.log
        saved = (list(logger.handlers), logger.level, logger.propagate, sys.excepthook, threading.excepthook)
        self.addCleanup(self._restore, saved)

    @staticmethod
    def _restore(saved):
        handlers, level, propagate, sys.excepthook, threading.excepthook = saved
        for h in list(log.log.handlers):
            log.log.removeHandler(h)
            h.close()
        for h in handlers:
            log.log.addHandler(h)
        log.log.setLevel(level)
        log.log.propagate = propagate

    def text(self) -> str:
        with open(self.path, encoding="utf-8") as f:
            return f.read()

    def test_default_path_follows_xdg_state_home(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/x/state"}):
            self.assertEqual(log.log_path(), "/x/state/hyperx-linux/log")

    def test_writes_the_log_file(self):
        self.assertEqual(log.setup(self.path, stderr=False), self.path)
        logging.getLogger("hyperx_linux.manager").warning("Cloud III: device busy")
        text = self.text()
        self.assertIn("INFO [MainThread] hyperx_linux: hyperx-linux ", text)
        self.assertIn("WARNING [MainThread] hyperx_linux.manager: Cloud III: device busy", text)

    def test_setup_twice_does_not_duplicate(self):
        log.setup(self.path, stderr=False)
        log.setup(self.path, stderr=False)
        logging.getLogger("hyperx_linux.hid").warning("once")
        self.assertEqual(self.text().count("once"), 1)

    def test_unwritable_location_keeps_running(self):
        with mock.patch("os.makedirs", side_effect=PermissionError(13, "Permission denied")), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:  # Python's last-resort handler
            self.assertIsNone(log.setup(self.path, stderr=False))
        self.assertIn("no log file: [Errno 13] Permission denied", err.getvalue())

    def test_uncaught_thread_exception_is_logged(self):
        log.setup(self.path, stderr=False)
        t = threading.Thread(target=lambda: 1 / 0, name="session-/dev/hidraw7")
        t.start()
        t.join()
        text = self.text()
        self.assertIn("CRITICAL [session-/dev/hidraw7] hyperx_linux: "
                      "uncaught exception in thread session-/dev/hidraw7", text)
        self.assertIn("ZeroDivisionError", text)

    def test_uncaught_main_thread_exception_is_logged(self):
        log.setup(self.path, stderr=False)
        try:
            raise RuntimeError("from a GTK callback")
        except RuntimeError:
            sys.excepthook(*sys.exc_info())
        self.assertIn("RuntimeError: from a GTK callback", self.text())


class ReaderTests(unittest.TestCase):
    def test_failing_listener_is_logged_once_and_reading_goes_on(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fifo = os.path.join(tmp.name, "hidraw")  # a FIFO stands in for the hidraw node
        os.mkfifo(fifo)
        node = hid.Node(types.SimpleNamespace(path=fifo))
        self.addCleanup(node.close)
        got = []

        def broken(data):
            raise ValueError("bad report")
        node.listeners += [broken, got.append]
        writer = os.open(fifo, os.O_WRONLY)
        self.addCleanup(os.close, writer)
        with self.assertLogs(hid.log) as logs:
            for report in (b"\x01", b"\x02"):
                os.write(writer, report)
                deadline = time.monotonic() + 2
                while report not in got and time.monotonic() < deadline:
                    time.sleep(0.01)
        self.assertEqual(got, [b"\x01", b"\x02"])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("input listener ReaderTests.test_failing_listener_is_logged_once_and_reading_goes_on."
                      "<locals>.broken failed", logs.records[0].getMessage())
        self.assertIn("ValueError: bad report", logs.output[0])


if __name__ == "__main__":
    unittest.main()
