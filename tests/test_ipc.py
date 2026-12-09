import io
import os
import socket
import stat
import tempfile
import threading
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from hyperx_linux import cli, ipc, lock, manager
from hyperx_linux import controls as C
from hyperx_linux.config import Config
from hyperx_linux.drivers.base import Driver, Kind, Support
from hyperx_linux.hid import HidError
from hyperx_linux.lock import APP, DeviceLock
from tests.fakes import FakeNode
from tests.test_manager import wait_until


class ServerTests(unittest.TestCase):
    """The socket alone: a handler in place of the app, ask() in place of a command."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(tmp.name, ipc.SOCKET_NAME)
        self.requests: list[dict] = []
        self.out: list[str] = []
        self.err: list[str] = []

    def serve(self, handler=None) -> ipc.Server:
        def answer(request, connection):
            self.requests.append(request)
            connection.out("to stdout")
            connection.err("to stderr")
            return 3
        server = ipc.Server([self.dir], handler or answer)
        self.addCleanup(server.close)
        return server

    def ask(self, request=None):
        return ipc.ask(self.dir, request or {"cmd": "status"}, self.out.append, self.err.append)

    def raw(self, data: bytes) -> bytes:
        """What a program that isn't a hyperx-linux command gets back."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2)
            sock.connect(self.path)
            try:
                sock.sendall(data)
                return sock.recv(4096)
            except ConnectionError:  # hung up on before all of it was read
                return b""

    def test_a_command_gets_its_lines_and_exit_status(self):
        self.serve()
        self.assertEqual(self.ask({"cmd": "get", "control": "battery"}), 3)
        self.assertEqual(self.requests, [{"cmd": "get", "control": "battery"}])
        self.assertEqual((self.out, self.err), (["to stdout"], ["to stderr"]))

    def test_nobody_answers_without_an_app(self):
        self.assertIsNone(self.ask())  # no socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(self.path)  # left by an app that crashed
        self.assertIsNone(self.ask())
        self.serve()  # the next app takes its place
        self.assertEqual(self.ask(), 3)

    def test_a_folder_too_deep_for_a_socket_address_works_too(self):
        self.dir = os.path.join(self.dir, "x" * 120)
        os.mkdir(self.dir)
        self.serve()
        self.assertEqual(self.ask(), 3)
        self.assertTrue(stat.S_ISSOCK(os.stat(os.path.join(self.dir, ipc.SOCKET_NAME)).st_mode))

    def test_only_the_user_reaches_the_socket(self):
        self.serve()
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        with mock.patch.object(ipc, "_same_user", lambda sock: False):
            self.assertEqual(self.raw(b'{"cmd": "status"}\n'), b"")  # the app hangs up on another user
            self.assertIsNone(self.ask())  # and a command doesn't talk to another user's socket
        self.assertEqual(self.requests, [])

    def test_what_is_not_a_command_is_hung_up_on(self):
        self.serve()
        for data in (b"hello\n", b"[1]\n", b"x" * (ipc.REQUEST_BYTES + 1)):
            self.assertEqual(self.raw(data), b"")
        self.assertEqual(self.requests, [])

    def test_a_bug_in_the_app_ends_the_command_not_the_app(self):
        self.serve(lambda request, connection: 1 / 0)
        with self.assertLogs(ipc.log):
            self.assertEqual(self.ask(), 1)
            self.assertEqual(self.ask(), 1)  # still answering
        self.assertIn("a bug", self.err[0])

    def test_closing_cuts_commands_off_and_removes_the_socket(self):
        started = threading.Event()

        def listen(request, connection):
            started.set()
            return 0 if wait_until(lambda: connection.gone) else 9
        server = self.serve(listen)
        threading.Timer(0.05, lambda: started.wait(2) and server.close()).start()
        with self.assertRaises(ipc.Gone):
            self.ask()
        self.assertTrue(wait_until(lambda: not os.path.exists(self.path)))
        self.assertIsNone(self.ask())

    def test_the_app_sees_a_command_that_ended(self):
        seen = threading.Event()

        def listen(request, connection):
            if wait_until(lambda: connection.gone):
                seen.set()
            return 0
        self.serve(listen)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:  # Ctrl+C in a listen
            sock.connect(self.path)
            sock.sendall(b'{"cmd": "listen"}\n')
        self.assertTrue(seen.wait(2))


class Mouse(Driver):
    """A battery to read, a brightness that is saved, a sidetone the device refuses."""
    name = "Test mouse"
    kind = Kind.MOUSE  # a headset would also start the audio engine and button mapper
    support = Support.COMMUNITY
    ids = ((0x0951, 0x0003, ""),)
    controls = (C.Battery("battery", "Battery", C.Group.BATTERY, writable=False),
                C.Range("brightness", "Brightness", C.Group.LIGHTING, persist=True, unit="%"),
                C.Toggle("sidetone", "Sidetone", C.Group.AUDIO))

    def __init__(self, node, notify):
        super().__init__(node, notify)
        self.applied: list[tuple] = []

    def refresh(self) -> None:
        self.set_value("battery", C.BatteryValue(80))
        self.set_value("brightness", 40)

    def apply(self, control_id: str, value: object) -> None:
        if control_id == "sidetone":
            raise HidError("the device refused it")
        self.applied.append((control_id, value, threading.current_thread().name))
        self.set_value(control_id, value)


class Unconfirmed(Mouse):
    support = Support.EXPERIMENTAL


class Command(threading.Thread):
    """A hyperx-linux command that lasts (listen), on a thread."""

    def __init__(self, *argv: str):
        super().__init__(daemon=True)
        self.argv = list(argv)
        self.code: object = None
        self.start()

    def run(self) -> None:
        try:
            self.code = cli.main(self.argv)
        except SystemExit as e:
            self.code = e.code


class AppTestCase(unittest.TestCase):
    """Commands next to the app's side without a window: a manager that holds the devices."""
    driver: type[Driver] = Mouse

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lock_path = os.path.join(tmp.name, "run", "devices.lock")
        self.config_path = os.path.join(tmp.name, "config.json")
        self.info = types.SimpleNamespace(path="/dev/hidraw7", usb_path="1-4", usb_id="0951:0003", vid=0x0951, pid=3)
        self.nodes: list[FakeNode] = []  # one per program that opened the device
        self.out, self.err = io.StringIO(), io.StringIO()
        for context in (mock.patch.object(lock, "lock_paths", lambda: [self.lock_path]),
                        mock.patch.object(cli, "Config", lambda: Config(self.config_path)),
                        mock.patch.object(cli, "discover", lambda: ({"1-4": (self.info, self.driver)}, [])),
                        mock.patch.object(manager, "Node", self.open_node),
                        redirect_stdout(self.out), redirect_stderr(self.err)):
            context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)
        self.manager = manager.Manager(Config(self.config_path), DeviceLock(APP, [self.lock_path]), cli.remote)
        self.addCleanup(self.manager.stop)

    def open_node(self, _info) -> FakeNode:
        self.nodes.append(FakeNode())
        return self.nodes[-1]

    def connect(self) -> manager.Session:
        """What the app's scan does when it finds the device."""
        session = manager.Session(self.manager, self.info, self.driver)
        self.manager.sessions[session.key] = session
        session.start()
        return session

    def start_app(self) -> manager.Session:
        self.assertTrue(self.manager._claim())
        return self.connect()

    def run_cli(self, *argv: str) -> tuple[object, str, str]:
        for stream in (self.out, self.err):
            stream.seek(0)
            stream.truncate()
        try:
            code = cli.main(list(argv))
        except SystemExit as e:
            code = e.code
        return code, self.out.getvalue(), self.err.getvalue()


class AppTests(AppTestCase):
    def test_get_shows_what_the_app_read(self):
        self.start_app()
        self.assertEqual(self.run_cli("get", "battery"), (0, "80%\n", ""))
        self.assertEqual(len(self.nodes), 1)  # the command opened nothing

    def test_a_command_waits_for_an_app_that_is_still_opening_the_device(self):
        self.assertTrue(self.manager._claim())
        threading.Timer(0.2, self.connect).start()
        self.assertEqual(self.run_cli("get", "brightness"), (0, "40 %\n", ""))

    def test_a_device_the_app_cannot_open_is_said(self):
        self.assertTrue(self.manager._claim())
        self.manager._errors["1-4"] = "no permission on /dev/hidraw7"
        self.assertEqual(self.run_cli("status"),
                         (1, "", "Test mouse: the app can't open it: no permission on /dev/hidraw7\n"))

    def test_status_lists_every_setting(self):
        self.start_app()
        self.assertEqual(self.run_cli("status"), (0, "Test mouse [community]  0951:0003  /dev/hidraw7\n"
                                                     "  battery    80%\n  brightness 40 %\n  sidetone   —\n", ""))

    def test_set_is_written_by_the_session_and_saved(self):
        session = self.start_app()
        self.assertEqual(self.run_cli("set", "brightness", "70"), (0, "brightness: 70 %\n", ""))
        self.assertEqual(session.driver.applied, [("brightness", 70, "session-/dev/hidraw7")])
        self.assertEqual(Config(self.config_path).device("Mouse"), {"brightness": 70})
        self.assertEqual(self.run_cli("get", "brightness"), (0, "70 %\n", ""))

    def test_a_refused_write_is_the_commands_error(self):
        self.start_app()
        with self.assertLogs(manager.log):  # the window shows it too
            self.assertEqual(self.run_cli("set", "sidetone", "on"), (1, "", "error: the device refused it\n"))
        self.assertEqual(Config(self.config_path).device("Mouse"), {})

    def test_wrong_names_and_values_are_told_as_without_the_app(self):
        session = self.start_app()
        for argv, text in ((("set", "brightness", "900"), "range is 0..100\n"),
                           (("set", "battery", "5"), "battery is read-only on this device\n"),
                           (("get", "volume"), "unknown control 'volume'; controls: battery, brightness, sidetone\n"),
                           (("status", "-d", "keyboard"), "no device matching 'keyboard'\n")):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv), (1, "", text))
        self.assertEqual(session.driver.applied, [])

    def test_a_request_from_another_version_is_refused(self):
        self.start_app()
        err: list[str] = []
        for request in ({"cmd": "reset"}, {"cmd": "get"}, {"cmd": "set", "control": "brightness", "value": [70]}):
            with self.subTest(request=request):
                self.assertEqual(ipc.ask(os.path.dirname(self.lock_path), request, err.append, err.append), 1)
                self.assertIn("different versions", err.pop())

    def test_listen_prints_the_sessions_events_until_the_device_goes(self):
        session = self.start_app()
        command = Command("listen")
        self.assertTrue(wait_until(lambda: self.manager._watchers))
        session.driver.set_value("brightness", 55)
        self.assertTrue(wait_until(lambda: "brightness: 55 %" in self.out.getvalue()))
        self.manager._emit(session, "error", "device busy")  # for the window, not the command
        self.nodes[0].closed = True  # unplugged
        command.join(3)
        self.assertEqual(command.code, 0)
        lines = self.out.getvalue().splitlines()
        self.assertEqual(lines[0], "listening to Test mouse (Ctrl+C to stop)…")
        self.assertEqual(len(lines), 2, lines)
        self.assertEqual(self.manager._watchers, ())

    def test_an_app_that_quits_ends_the_listen(self):
        self.start_app()
        command = Command("listen")
        self.assertTrue(wait_until(lambda: self.manager._watchers))
        self.manager.stop()
        command.join(3)
        self.assertEqual(command.code, "the HyperX Linux app quit before this was done")
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.lock_path), ipc.SOCKET_NAME)))
        DeviceLock("probe", [self.lock_path]).acquire()  # the devices are free again

    def test_a_listen_gives_the_devices_to_an_app_that_starts(self):
        events: list[tuple] = []
        self.manager.on_change = lambda s, k, v: events.append((k, v and v.holder)) if k == "busy" else None
        command = Command("listen")
        self.assertTrue(wait_until(lambda: self.nodes))  # it has the devices and opened the mouse itself
        with self.assertLogs(manager.log):
            self.assertFalse(self.manager._claim())  # the app starts, and waits
            self.assertTrue(wait_until(self.manager._claim, 3))  # its next scans: the listen let go
        self.assertTrue(self.nodes[0].closed)
        self.assertEqual(events, [("busy", "hyperx-linux listen"), ("busy", None)])
        session = self.connect()
        self.assertTrue(wait_until(lambda: self.manager._watchers, 3))  # the listen goes on through the app
        session.driver.set_value("brightness", 55)
        self.assertTrue(wait_until(lambda: "brightness: 55 %" in self.out.getvalue()))
        self.nodes[1].closed = True
        command.join(3)
        self.assertEqual(command.code, 0)
        self.assertEqual(self.out.getvalue().count("listening to"), 1)

    def test_a_write_ends_when_the_device_goes(self):
        session = manager.Session(self.manager, self.info, self.driver)  # its worker never gets to the write
        threading.Timer(0.05, session.stop).start()
        with self.assertRaisesRegex(HidError, "was disconnected"):
            session.set_and_wait("brightness", 70)


class ExperimentalTests(AppTestCase):
    driver = Unconfirmed

    def test_the_apps_preference_decides_about_experimental_writes(self):
        session = self.start_app()
        code, out, err = self.run_cli("set", "brightness", "70", "--experimental")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Allow experimental drivers", err)
        self.assertEqual(session.driver.applied, [])
        self.manager.config["allow_experimental"] = True
        self.assertEqual(self.run_cli("set", "brightness", "70"), (0, "brightness: 70 %\n", ""))


if __name__ == "__main__":
    unittest.main()
