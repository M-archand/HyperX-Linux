"""Hotplug: the kernel's and udev's device events (uevents), so the app looks for devices when a hidraw
node comes, goes or changes, instead of every few seconds. Standard library only: a netlink socket.

Both event sources are read: the kernel's announce a node as soon as it exists, udev's once its rules
ran, which is when the node has the permissions the app needs. Either only wakes the scan, which then
reads sysfs as before, so an event is never trusted for more than "look again".
"""
from __future__ import annotations

import errno
import socket

NETLINK_KOBJECT_UEVENT = 15
KERNEL_EVENTS, UDEV_EVENTS = 1, 2  # the socket's multicast groups; any user may listen to both
HIDRAW = b"SUBSYSTEM=hidraw\0"  # in both formats: the kernel's and libudev's NUL-separated KEY=value
RECEIVE_BYTES = 1 << 16  # larger than any uevent (the kernel caps one at 2 KiB of environment)


class Monitor:
    def __init__(self):
        self.sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM | socket.SOCK_NONBLOCK | socket.SOCK_CLOEXEC,
                                  NETLINK_KOBJECT_UEVENT)
        try:
            self.sock.bind((0, KERNEL_EVENTS | UDEV_EVENTS))
        except OSError:
            self.sock.close()
            raise

    def fileno(self) -> int:
        return self.sock.fileno()

    def hidraw_changed(self) -> bool:
        """Read every event waiting; True if one is about a hidraw node (added, removed, or changed,
        e.g. new permissions after the udev rules were installed), or if some were lost."""
        changed = False
        while True:
            try:
                event = self.sock.recv(RECEIVE_BYTES)
            except BlockingIOError:
                return changed
            except OSError as e:
                if e.errno != errno.ENOBUFS:  # anything else: look anyway, the scan reads sysfs itself
                    return True
                changed = True  # the queue overflowed during a burst: an event of ours may be gone
                continue
            if HIDRAW in event:
                changed = True

    def close(self) -> None:
        self.sock.close()


def open_monitor() -> Monitor | None:
    """A Monitor, or None where netlink isn't available (then the caller polls)."""
    try:
        return Monitor()
    except OSError:
        return None
