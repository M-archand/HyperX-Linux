"""Hotplug events (hotplug.py), without a netlink socket."""
import errno
import struct
import unittest

from hyperx_linux import hotplug


def kernel_event(action, subsystem, devpath="/devices/pci0000:00/usb1/1-3/1-3:1.0/0003:03F0:028E.0001/hidraw/hidraw4"):
    return (f"{action}@{devpath}\0ACTION={action}\0DEVPATH={devpath}\0SUBSYSTEM={subsystem}\0"
            f"MAJOR=241\0MINOR=4\0DEVNAME=hidraw4\0SEQNUM=5012\0").encode()


def udev_event(action, subsystem):
    """libudev's format: a binary header, then the same KEY=value list."""
    props = f"ACTION={action}\0DEVPATH=/devices/x/hidraw/hidraw4\0SUBSYSTEM={subsystem}\0DEVNAME=/dev/hidraw4\0"
    header = b"libudev\0" + struct.pack("!I", 0xFEEDCAFE) + struct.pack("IIIIIIII", 40, 40, len(props), 0, 0, 0, 0, 0)
    return header + props.encode()


class FakeSocket:
    def __init__(self, *received):
        self.received = list(received)

    def recv(self, size):
        if not self.received:
            raise BlockingIOError
        item = self.received.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def monitor(*received):
    m = hotplug.Monitor.__new__(hotplug.Monitor)
    m.sock = FakeSocket(*received)
    return m


class Events(unittest.TestCase):
    def test_hidraw_events_of_both_sources(self):
        for event in (kernel_event("add", "hidraw"), kernel_event("remove", "hidraw"),
                      kernel_event("change", "hidraw"), udev_event("add", "hidraw")):
            with self.subTest(event=event[:20]):
                self.assertTrue(monitor(event).hidraw_changed())

    def test_other_devices_are_ignored(self):
        m = monitor(kernel_event("add", "usb"), udev_event("add", "input"), kernel_event("change", "power_supply"))
        self.assertFalse(m.hidraw_changed())
        self.assertEqual(m.sock.received, [])  # all read

    def test_a_burst_is_read_whole(self):
        m = monitor(kernel_event("add", "usb"), kernel_event("add", "hidraw"), udev_event("add", "hidraw"))
        self.assertTrue(m.hidraw_changed())
        self.assertEqual(m.sock.received, [])
        self.assertFalse(m.hidraw_changed())  # nothing new

    def test_lost_events_count_as_a_change(self):
        m = monitor(OSError(errno.ENOBUFS, "No buffer space available"), kernel_event("add", "usb"))
        self.assertTrue(m.hidraw_changed())
        self.assertEqual(m.sock.received, [])

    def test_the_real_socket_opens_for_any_user(self):
        m = hotplug.open_monitor()
        if m is None:
            self.skipTest("no netlink here")
        try:
            self.assertFalse(m.hidraw_changed())  # nothing waiting, and not blocking
        finally:
            m.close()


if __name__ == "__main__":
    unittest.main()
