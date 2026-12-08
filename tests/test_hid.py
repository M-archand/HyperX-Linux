import errno
import os
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from hyperx_linux import hid
from hyperx_linux.hid import HidError, parse_descriptor

# Cloud III S Wireless dongle (03f0:02cc), interface 3, read from sysfs
CLOUD3S_DONGLE = bytes.fromhex(
    "050c0901a101850f1500250109e909ea09e209cd09b509b67501950681020900950281"
    "02c00613ff0901a101150026ff0085060900750895 3d91028507090075089 53d8102c0"
    "050b0905a10115002501750185050920950181220 92f95018122092409210997092a09"
    "50950581060907050909017501950181020508850509170909091809200921092a9506"
    "9122950291 01c006c0ff0a0202a1018509951f75081500 26ff0009028100090291 00c0"
    "06c0010901a101150026ff00850c953f7508150026ff0009028100090291 00850d953f"
    "7508150026ff000902810009029100c0060f170a0202a101851f950775081500 26ff00"
    "09028100090291 00c0".replace(" ", ""))


class Descriptor(unittest.TestCase):
    def setUp(self):
        self.d = parse_descriptor(CLOUD3S_DONGLE)

    def test_collections(self):
        pages = [(c.usage_page, sorted(c.report_ids)) for c in self.d.collections]
        self.assertEqual(pages, [(0x000C, [15]), (0xFF13, [6, 7]), (0x000B, [5]), (0xFFC0, [9]),
                                 (0x01C0, [12, 13]), (0x170F, [31])])

    def test_report_sizes(self):
        self.assertEqual(self.d.report_size("out", 0x0C), 63)
        self.assertEqual(self.d.report_size("in", 0x0D), 63)
        self.assertEqual(self.d.report_size("out", 0x06), 61)
        self.assertEqual(self.d.report_size("in", 0x0F), 1)

    def test_has_page(self):
        self.assertTrue(self.d.has_page(0x01C0))
        self.assertTrue(self.d.has_page(0x000C, 0x0001))
        self.assertFalse(self.d.has_page(0xFF00))


class NodeLifecycleTests(unittest.TestCase):
    """A FIFO stands in for the hidraw node."""

    def node(self) -> hid.Node:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "hidraw")
        os.mkfifo(path)
        node = hid.Node(types.SimpleNamespace(path=path))
        self.addCleanup(node._thread.join, 2)  # cleanups run last-first: close, then wait for the reader
        self.addCleanup(node.close)
        return node

    def test_no_io_after_close_even_on_a_reused_fd_number(self):
        node = self.node()
        number = node.fd
        node.close()
        r, w = os.pipe()  # the next file opened gets the lowest free number: the node's old one
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        os.set_blocking(r, False)
        with mock.patch.object(hid.fcntl, "ioctl") as ioctl:
            for call in (lambda: node.write(b"\x00x"), lambda: node.set_feature(b"\x00x"),
                         lambda: node.get_feature(0, 65), lambda: node.get_input(0, 65)):
                with self.assertRaisesRegex(HidError, "device closed"):
                    call()
        ioctl.assert_not_called()
        if w == number:
            with self.assertRaises(BlockingIOError):
                os.read(r, 64)  # nothing reached the other file

    def test_close_waits_for_io_in_flight(self):
        node = self.node()
        events = []

        def slow_ioctl(fd, request, buf):
            events.append("ioctl start")
            time.sleep(0.2)
            events.append("ioctl end")
        with mock.patch.object(hid.fcntl, "ioctl", slow_ioctl):
            job = threading.Thread(target=node.set_feature, args=(b"\x00x",))
            job.start()
            time.sleep(0.05)
            node.close()
            events.append("closed")
            job.join()
        self.assertEqual(events, ["ioctl start", "ioctl end", "closed"])

    def test_unplug_calls_on_close_once(self):
        node = self.node()
        calls = []
        node.on_close = lambda: calls.append(True)
        writer = os.open(node.info.path, os.O_WRONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, writer)
        real_read = os.read

        def unplugged(fd, n):
            if fd == node.fd:
                raise OSError(errno.ENODEV, "No such device")
            return real_read(fd, n)
        with mock.patch.object(hid.os, "read", unplugged):
            os.write(writer, b"\x01")
            node._thread.join(2)
        node.close()
        self.assertTrue(node.closed)
        self.assertEqual(calls, [True])

    def test_closing_it_does_not_call_on_close(self):
        node = self.node()
        calls = []
        node.on_close = lambda: calls.append(True)
        node.close()
        node._thread.join(2)
        self.assertFalse(node._thread.is_alive())
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
