"""The input grab and uinput pass-through (buttons.py, uinput.py) against the real kernel: a mouse made
with uinput stands in for the receiver, the mapper grabs its real event node, and the test grabs the
mapper's virtual device to read what the desktop would get. Both are grabbed before any event is sent,
so nothing reaches the desktop the tests run in.

Needs /dev/uinput and read access to the event nodes it creates: root, or the "input" group. Skipped
otherwise, unless HYPERX_KERNEL_TESTS=required (CI runs them with sudo), where that is a failure.
"""
import errno
import fcntl
import functools
import glob
import os
import select
import struct
import threading
import time
import unittest

from hyperx_linux import buttons as B
from hyperx_linux import uinput as U

UI_SET_MSCBIT = 0x40045568
UI_GET_SYSNAME = 0x80000000 | 64 << 16 | 0x552C  # _IOC(_IOC_READ, 'U', 44, 64)
BUS_USB = 0x03
EV_MSC, MSC_SCAN = 0x04, 0x04
BTN_LEFT, BTN_RIGHT, BTN_SIDE, BTN_TASK = 0x110, 0x111, 0x113, 0x117
SYN = (U.EV_SYN, U.SYN_REPORT, 0)


def event_node(uinput_fd: int, timeout: float = 2.0) -> str | None:
    """The /dev/input/eventN of a uinput device, once udev has made it readable to us; None if it doesn't."""
    sysname = fcntl.ioctl(uinput_fd, UI_GET_SYSNAME, bytes(64)).split(b"\0", 1)[0].decode()
    deadline = time.monotonic() + timeout
    while True:
        nodes = glob.glob(f"/sys/devices/virtual/input/{sysname}/event*")
        if nodes:
            path = f"/dev/input/{os.path.basename(nodes[0])}"
            if os.access(path, os.R_OK):
                return path
        if time.monotonic() > deadline:
            return None
        time.sleep(0.02)


class SourceMouse:
    """A mouse made with uinput, in place of the receiver: what it sends, the mapper reads. Like the Haste
    Wireless it sends EV_MSC scan codes with its buttons."""

    def __init__(self, timeout: float = 2.0):
        self.fd = os.open(U.PATHS[0], os.O_WRONLY | os.O_NONBLOCK)
        try:
            for ev in (U.EV_SYN, U.EV_KEY, U.EV_REL, EV_MSC):
                fcntl.ioctl(self.fd, U.UI_SET_EVBIT, ev)
            for code in range(BTN_LEFT, BTN_TASK + 1):
                fcntl.ioctl(self.fd, U.UI_SET_KEYBIT, code)
            for rel in U.RELS:
                fcntl.ioctl(self.fd, U.UI_SET_RELBIT, rel)
            fcntl.ioctl(self.fd, UI_SET_MSCBIT, MSC_SCAN)
            fcntl.ioctl(self.fd, U.UI_DEV_SETUP, struct.pack("HHHH80sI", BUS_USB, 0x0001, 0x0001, 1,
                                                             b"HyperX Linux test mouse", 0))
            fcntl.ioctl(self.fd, U.UI_DEV_CREATE)
        except OSError:
            os.close(self.fd)
            raise
        self.path = event_node(self.fd, timeout)

    def send(self, *events) -> None:
        os.write(self.fd, b"".join(U.EVENT.pack(0, 0, *e) for e in events))

    def close(self) -> None:
        fcntl.ioctl(self.fd, U.UI_DEV_DESTROY)
        os.close(self.fd)


class Grabbed:
    """An event node opened and grabbed by the test: only the test gets its events."""

    def __init__(self, path: str):
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        fcntl.ioctl(self.fd, B.EVIOCGRAB, 1)

    def read(self) -> bytes:
        """What is queued now."""
        data = b""
        while True:
            try:
                chunk = os.read(self.fd, U.EVENT.size * 64)
            except BlockingIOError:
                return data
            if not chunk:
                return data
            data += chunk

    def events(self, quiet: float = 0.2) -> list[tuple[int, int, int]]:
        """(type, code, value) of everything that arrives until nothing has for `quiet` seconds."""
        out = []
        while select.select([self.fd], [], [], quiet)[0]:
            data = self.read()
            if not data:
                break
            out += [U.EVENT.unpack_from(data, i)[2:] for i in range(0, len(data), U.EVENT.size)]
        return out

    def close(self) -> None:
        os.close(self.fd)


@functools.cache
def kernel_access() -> str | None:
    """Why these tests can't run here, or None."""
    if not U.available():
        return "no write access to /dev/uinput"
    try:
        source = SourceMouse(timeout=0.5)  # created as root: readable at once; else udev gives no access
    except OSError as e:
        return f"can't create a uinput device: {e}"
    try:
        return None if source.path else "the event nodes uinput creates aren't readable (root or the input group)"
    finally:
        source.close()


class KernelTestCase(unittest.TestCase):
    def setUp(self):
        reason = kernel_access()
        if reason:
            if os.environ.get("HYPERX_KERNEL_TESTS") == "required":
                self.fail(reason)
            self.skipTest(reason)
        self.source = SourceMouse()
        self.addCleanup(self.source.close)
        self.ran = []

    def mapper(self, read: bool = True) -> B.ButtonMapper:
        """A mapper on the source mouse. read=False: no reader thread, the test feeds on_events() itself."""
        m = B.ButtonMapper(self.source.path, set(B.MOUSE_BUTTONS), lambda k, v: None, lambda name: None, (),
                           run_command=self.ran.append, profile=B.MOUSE)
        if not read:
            m._read = lambda: None
        self.addCleanup(m.close)
        return m

    def take(self, m: B.ButtonMapper, remap: dict) -> Grabbed:
        """Give the mapper a remap (it grabs the source), then grab its virtual device before any event."""
        m.apply("buttons", remap)
        self.assertTrue(m._grabbed)
        out = Grabbed(event_node(m._virtual.fd))
        self.addCleanup(out.close)
        return out

    def assert_grabbed(self, path: str, grabbed: bool) -> None:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            if grabbed:
                with self.assertRaises(OSError) as caught:
                    fcntl.ioctl(fd, B.EVIOCGRAB, 1)
                self.assertEqual(caught.exception.errno, errno.EBUSY)
            else:
                fcntl.ioctl(fd, B.EVIOCGRAB, 1)
        finally:
            os.close(fd)


class PassThrough(KernelTestCase):
    def test_frames_pass_unchanged_and_the_remapped_button_is_taken(self):
        m = self.mapper()
        out = self.take(m, {"back": "run:back pressed"})
        self.assert_grabbed(self.source.path, True)  # the desktop no longer reads the mouse
        scan = (EV_MSC, MSC_SCAN, 0x90004)
        self.source.send((U.EV_REL, U.REL_X, 5), (U.EV_REL, U.REL_Y, -3), SYN,
                         (U.EV_REL, U.REL_WHEEL, -1), (U.EV_REL, U.REL_WHEEL_HI_RES, -120), SYN)
        self.source.send(scan, (U.EV_KEY, BTN_SIDE, 1), SYN, scan, (U.EV_KEY, BTN_SIDE, 0), SYN)
        self.source.send(scan, (U.EV_KEY, BTN_RIGHT, 1), SYN, scan, (U.EV_KEY, BTN_RIGHT, 0), SYN)
        self.assertEqual(out.events(), [
            (U.EV_REL, U.REL_X, 5), (U.EV_REL, U.REL_Y, -3), SYN,
            (U.EV_REL, U.REL_WHEEL, -1), (U.EV_REL, U.REL_WHEEL_HI_RES, -120), SYN,
            (U.EV_KEY, BTN_RIGHT, 1), SYN, (U.EV_KEY, BTN_RIGHT, 0), SYN,  # the back button's frames: gone
        ])
        deadline = time.monotonic() + 2
        while not self.ran and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.ran, ["back pressed"])

    def test_a_held_button_is_released_before_the_grab(self):
        hidden = Grabbed(self.source.path)  # the press reaches only the test
        self.source.send((U.EV_KEY, BTN_TASK, 1), SYN)
        hidden.close()  # ungrabbed: the kernel still knows the button is down (EVIOCGKEY)
        release_at = 0.6
        timer = threading.Timer(release_at, self.source.send, ((U.EV_KEY, BTN_TASK, 0), SYN))
        timer.start()
        self.addCleanup(timer.cancel)
        m = self.mapper()
        start = time.monotonic()
        m.apply("buttons", {"back": "disabled"})  # VirtualInput's 0.2 s, then waits for the release
        self.assertGreaterEqual(time.monotonic() - start, release_at - 0.05)
        self.assertTrue(m._grabbed)

    def test_lost_events_release_what_the_device_no_longer_holds(self):
        m = self.mapper(read=False)
        out = self.take(m, {"back": "disabled"})
        reader = Grabbed.__new__(Grabbed)
        reader.fd = m._fd  # the mapper's own grabbed fd, read by the test instead of its thread
        self.source.send((U.EV_KEY, BTN_LEFT, 1), SYN)
        m.on_events(reader.read())
        self.assertEqual(out.events(), [(U.EV_KEY, BTN_LEFT, 1), SYN])
        # far more than evdev's buffer while nobody reads: the release is dropped, and SYN_DROPPED queued
        motion = [(U.EV_REL, U.REL_X, 1), SYN] * 500
        self.source.send(*motion[:20], (U.EV_KEY, BTN_LEFT, 0), SYN, *motion)
        data = reader.read()
        types = {U.EVENT.unpack_from(data, i)[2:4] for i in range(0, len(data), U.EVENT.size)}
        self.assertIn((U.EV_SYN, U.SYN_DROPPED), types)
        self.assertNotIn((U.EV_KEY, BTN_LEFT), types)  # the release itself was lost
        for i in range(0, len(data), U.EVENT.size * 64):  # as the reader thread reads it
            m.on_events(data[i:i + U.EVENT.size * 64])
        self.assertIn((U.EV_KEY, BTN_LEFT, 0), out.events())  # from EVIOCGKEY: the desktop doesn't keep it held
        self.assertEqual(m._held, set())

    def test_stop_gives_the_mouse_back(self):
        m = self.mapper()
        out = self.take(m, {"back": "disabled"})
        virtual = os.path.basename(event_node(m._virtual.fd))
        m.apply("buttons", {})
        self.assert_grabbed(self.source.path, False)
        self.assertFalse(os.path.exists(f"/sys/class/input/{virtual}"))  # destroyed: the kernel released its keys
        with self.assertRaises(OSError) as caught:  # gone under the test's fd too
            os.read(out.fd, U.EVENT.size)
        self.assertEqual(caught.exception.errno, errno.ENODEV)


if __name__ == "__main__":
    unittest.main()
