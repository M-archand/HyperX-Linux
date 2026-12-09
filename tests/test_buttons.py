"""Headset and mouse buttons given other actions (buttons.py), without real input devices."""
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from hyperx_linux import buttons as B
from hyperx_linux import keymap, uinput


class FakeVirtual:
    def __init__(self, *_a):
        self.keys, self.actions, self.played, self.forwarded = [], [], [], []

    def key(self, code, down):
        self.keys.append((code, down))

    def action(self, a):
        self.actions.append(a)

    def play(self, events, stop=None):
        self.played.append(events)

    def forward(self, events):
        self.forwarded.append(events)

    def close(self):
        pass


def mapper(**kw):
    done = threading.Event()
    calls = []

    def device_action(name):
        calls.append(("device", name))
        done.set()

    def run(cmd):
        calls.append(("run", cmd))
        done.set()
    m = B.ButtonMapper("/nonexistent", {163, 164, 165, 113, 114, 115}, lambda k, v: None, device_action,
                       run_command=run, **kw)
    return m, calls, done


class RunActions(unittest.TestCase):
    def popen(self, flatpak_id):
        with mock.patch.object(B.audio, "FLATPAK_ID", flatpak_id), mock.patch.object(B.subprocess, "Popen") as popen:
            B.run_on_host("playerctl next")
        args, kwargs = popen.call_args
        self.assertEqual((kwargs["stdin"], kwargs["start_new_session"]), (B.subprocess.DEVNULL, True))
        return args[0]

    def test_installed_app_runs_the_shell_directly(self):
        self.assertEqual(self.popen(None), ["sh", "-c", "playerctl next"])

    def test_flatpak_runs_it_on_the_host(self):
        # the sandbox has no playerctl, notify-send or the user's scripts
        self.assertEqual(self.popen("io.github.m_archand.HyperXLinux"),
                         ["flatpak-spawn", "--host", "sh", "-c", "playerctl next"])

    def test_it_is_the_default(self):
        with mock.patch.object(B.subprocess, "Popen") as popen:
            B.ButtonMapper("/nonexistent", {164}, lambda k, v: None, lambda name: None).perform("run: true")
        self.assertEqual(popen.call_args.args[0][-3:], ["sh", "-c", "true"])


class Buttons(unittest.TestCase):
    def test_capability_bitmap(self):
        # the Cloud III S's consumer control: mute, volume, next, play/pause, previous
        self.assertEqual(B.media_keys("3800000000 e000000000000 0"), {113, 114, 115, 163, 164, 165})
        self.assertEqual(B.media_keys("0"), set())

    def test_controls_list_the_buttons_it_has(self):
        m, _c, _d = mapper()
        ids = [b for b, _l in m.controls[0].buttons]
        self.assertEqual(ids, ["play_pause", "next", "previous", "volume_up", "volume_down", "mute"])

    def test_checks(self):
        for bad in ("fn", "fn-lock", "run:  "):
            with self.assertRaises(ValueError):
                B.ButtonMapper.check(bad)
        for good in ("media:next", "ctrl+shift+m", "macro:x", "run:playerctl next", "mic-mute", "disabled"):
            B.ButtonMapper.check(good)

    def test_remapped_runs_the_action_others_pass_through(self):
        m, calls, done = mapper()
        virtual = FakeVirtual()
        m._virtual, m._grabbed = virtual, True
        m.remap = {"play_pause": "mic-mute", "next": "run:playerctl next", "mute": "disabled"}
        m.on_key(115, 1)  # volume up: not remapped, passed on
        m.on_key(115, 0)
        self.assertEqual(virtual.keys, [(115, True), (115, False)])
        m.on_key(164, 1)
        self.assertTrue(done.wait(2))
        m.on_key(164, 0)  # the release does nothing
        done.clear()
        m.on_key(163, 1)
        self.assertTrue(done.wait(2))
        m.on_key(113, 1)  # disabled: swallowed
        self.assertEqual(calls, [("device", "mic-mute"), ("run", "playerctl next")])
        self.assertEqual(virtual.keys, [(115, True), (115, False)])
        self.assertEqual(m.values["last_button"], "Mute")

    def test_keys_and_macros_go_through_the_virtual_device(self):
        m, _c, _d = mapper()
        virtual = FakeVirtual()
        m._virtual = virtual
        m.macros = {"hi": {"steps": '"hi"', "mode": "once"}}
        m.perform("ctrl+shift+m")
        m.perform("macro:hi")
        self.assertEqual(virtual.actions, [keymap.parse_action("ctrl+shift+m")])
        self.assertEqual(virtual.played, [keymap.parse_macro('"hi"')])
        with self.assertRaises(ValueError):
            m.perform("macro:nope")

    def test_holds_the_device_only_while_something_is_remapped(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = os.path.join(tmp, "event")
            os.mkfifo(fifo)
            m, calls, done = mapper()
            m.event_path = fifo
            with mock.patch.object(uinput, "available", lambda: False):
                m.apply("buttons", {"previous": "sidetone"})
                self.assertIsNotNone(m._fd)
                writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                os.write(writer, uinput.EVENT.pack(0, 0, B.EV_KEY, 165, 1) + uinput.EVENT.pack(0, 0, 0, 0, 0))
                self.assertTrue(done.wait(2))
                self.assertEqual(calls, [("device", "sidetone")])
                m.apply("buttons", {})
                self.assertIsNone(m._fd)
                os.close(writer)

    def test_no_permission_names_the_rules_and_keeps_the_remap(self):
        m, _calls, _done = mapper()
        with mock.patch.object(os, "open", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(ValueError) as e:
                m.apply("buttons", {"previous": "sidetone"})
        self.assertTrue(str(e.exception).startswith(B.NO_INPUT_PERMISSION))  # the window shows the rules banner
        self.assertIsNone(m._fd)
        self.assertEqual(m.remap, {"previous": "sidetone"})  # kept: the next change or start opens it again



class Lifecycle(unittest.TestCase):
    """Every reconnect makes a new mapper: close() must give back its worker thread and pipe."""

    def test_close_leaks_no_fd_or_thread(self):
        fds, threads = len(os.listdir("/proc/self/fd")), threading.active_count()
        for _ in range(20):
            m, _calls, _done = mapper()
            m.close()
            m._worker.join(timeout=2)
            self.assertFalse(m._worker.is_alive())
        self.assertLessEqual(len(os.listdir("/proc/self/fd")), fds)
        self.assertLessEqual(threading.active_count(), threads)

    def test_close_twice_is_harmless(self):
        m, _calls, _done = mapper()
        m.close()
        m.close()

    def test_close_lets_the_buttons_go(self):
        m, _calls, _done = mapper()
        with tempfile.TemporaryDirectory() as tmp:
            fifo = os.path.join(tmp, "event")
            os.mkfifo(fifo)
            m.event_path = fifo
            with mock.patch.object(uinput, "available", lambda: False):
                m.apply("buttons", {"previous": "sidetone"})
                self.assertIsNotNone(m._fd)
                m.close()
                self.assertIsNone(m._fd)
                m.apply("buttons", {"next": "sidetone"})  # a job that was already queued: no reopen
                self.assertIsNone(m._fd)


# ------------------------------------------------------------------ mice
BTN_LEFT, BTN_RIGHT, BTN_MIDDLE, BTN_SIDE, BTN_EXTRA = 0x110, 0x111, 0x112, 0x113, 0x114
EV_MSC, MSC_SCAN = 0x04, 0x04
MOUSE_KEYS = "ff0000 0 0 0 0"  # BTN_LEFT … BTN_TASK, as a mouse's capabilities/key reads
MOUSE_REL = "1943"  # X, Y, HWHEEL, WHEEL, WHEEL_HI_RES, HWHEEL_HI_RES
KEYBOARD_KEYS = "1000000000007 ff9f207ac14057ff febeffdfffefffff fffffffffffffffe"
CONSUMER_KEYS = "1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 3800000000 e000000000000 0"


def ev(type_, code, value):
    return uinput.EVENT.pack(0, 0, type_, code, value)


SYN = ev(uinput.EV_SYN, uinput.SYN_REPORT, 0)


def mouse_mapper():
    done = threading.Event()
    calls = []

    def run(cmd):
        calls.append(("run", cmd))
        done.set()
    m = B.ButtonMapper("/nonexistent", set(B.MOUSE_BUTTONS), lambda k, v: None, lambda name: None, (),
                       run_command=run, profile=B.MOUSE)
    virtual = FakeVirtual()
    m._virtual, m._grabbed = virtual, True
    return m, virtual, calls, done


def wait_for(condition, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


class MouseNode(unittest.TestCase):
    def test_capability_bitmaps(self):
        self.assertEqual(B.mouse_buttons(MOUSE_KEYS, MOUSE_REL), {BTN_RIGHT, BTN_MIDDLE, BTN_SIDE, BTN_EXTRA})
        self.assertEqual(B.mouse_buttons("30000 0 0 0 0", "3"), {BTN_RIGHT})  # two buttons only
        # the Dart receiver's other nodes: a keyboard, and consumer control with a horizontal wheel (AC Pan)
        self.assertEqual(B.mouse_buttons(KEYBOARD_KEYS, "0"), set())
        self.assertEqual(B.mouse_buttons(CONSUMER_KEYS, "40"), set())
        self.assertEqual(B.mouse_buttons(MOUSE_KEYS, "0"), set())  # buttons without motion: not a pointer
        self.assertEqual(B.mouse_buttons("ff0000 0 0 0 0 0", MOUSE_REL), set())  # BTN_LEFT shifted out of place

    def test_left_click_is_never_offered(self):
        self.assertNotIn(BTN_LEFT, B.mouse_buttons(MOUSE_KEYS, MOUSE_REL))
        self.assertNotIn(BTN_LEFT, B.MOUSE_BUTTONS)
        m, _v, _c, _d = mouse_mapper()
        control = m.controls[0]
        self.assertEqual([b for b, _l in control.buttons], ["right", "middle", "back", "forward"])
        self.assertEqual((control.title, control.device_actions), ("Mouse buttons", ()))
        self.assertTrue(all("headset" not in c.title.lower() + c.subtitle.lower() for c in m.controls))

    def test_finds_the_pointer_among_the_receivers_nodes(self):
        with tempfile.TemporaryDirectory() as root:
            usb = f"{root}/devices/pci0000:00/0000:00:14.0/usb1/1-3"

            def node(path, keys, rel, event):
                os.makedirs(f"{path}/capabilities")
                for name, bits in (("key", keys), ("rel", rel)):
                    with open(f"{path}/capabilities/{name}", "w") as f:
                        f.write(bits + "\n")
                os.makedirs(f"{root}/class/input/{event}")
                os.symlink(path, f"{root}/class/input/{event}/device")
            hid = f"{usb}/1-3:1.2/0003:03F0:028E.0003"
            os.makedirs(hid)
            os.makedirs(f"{root}/class/hidraw/hidraw4")
            os.symlink(hid, f"{root}/class/hidraw/hidraw4/device")
            node(f"{root}/devices/pci0000:00/0000:00:14.0/usb1/1-4/1-4:1.0/0003:046D:C077.0004/input/input9",
                 MOUSE_KEYS, MOUSE_REL, "event2")  # another mouse, on another USB device
            node(f"{usb}/1-3:1.0/0003:03F0:028E.0001/input/input10", MOUSE_KEYS, MOUSE_REL, "event3")
            node(f"{usb}/1-3:1.1/0003:03F0:028E.0002/input/input11", KEYBOARD_KEYS, "0", "event4")
            node(f"{usb}/1-3:1.1/0003:03F0:028E.0002/input/input12", CONSUMER_KEYS, "40", "event5")
            self.assertEqual(B.find_input("/dev/hidraw4", B.mouse_node, sysfs=root),
                             ("/dev/input/event3", {BTN_RIGHT, BTN_MIDDLE, BTN_SIDE, BTN_EXTRA}))
            self.assertEqual(B.find_input("/dev/hidraw9", B.mouse_node, sysfs=root), (None, set()))


class MouseButtons(unittest.TestCase):
    def test_remapped_runs_its_action_the_rest_passes_unchanged(self):
        m, virtual, calls, done = mouse_mapper()
        m.remap = {"back": "run:playerctl previous"}
        motion = ev(uinput.EV_REL, uinput.REL_X, 5) + ev(uinput.EV_REL, uinput.REL_Y, -3) + SYN
        scan = ev(EV_MSC, MSC_SCAN, 0x90004)
        left = (scan + ev(uinput.EV_KEY, BTN_LEFT, 1) + ev(uinput.EV_REL, uinput.REL_X, 1) + SYN
                + scan + ev(uinput.EV_KEY, BTN_LEFT, 0) + SYN)
        wheels = (ev(uinput.EV_REL, uinput.REL_WHEEL, -1) + ev(uinput.EV_REL, uinput.REL_WHEEL_HI_RES, -120)
                  + ev(uinput.EV_REL, uinput.REL_HWHEEL, 1) + ev(uinput.EV_REL, uinput.REL_HWHEEL_HI_RES, 120) + SYN)
        m.on_events(motion + scan + ev(uinput.EV_KEY, BTN_SIDE, 1) + SYN + left)
        m.on_events(scan + ev(uinput.EV_KEY, BTN_SIDE, 0) + SYN + wheels)
        self.assertTrue(done.wait(2))
        self.assertEqual(calls, [("run", "playerctl previous")])
        no_scan = left.replace(scan, b"")
        # in order, one write per read, the SYN_REPORTs where the kernel put them and none added
        self.assertEqual(virtual.forwarded, [motion + SYN + no_scan, SYN + wheels])
        self.assertEqual(virtual.keys, [])
        self.assertEqual(m.values["last_button"], "Rear side button (mouse 4, back)")

    def test_left_click_always_passes(self):
        m, virtual, _c, _d = mouse_mapper()
        m.remap = {"left": "disabled", "right": "disabled"}
        click = ev(uinput.EV_KEY, BTN_LEFT, 1) + SYN + ev(uinput.EV_KEY, BTN_LEFT, 0) + SYN
        m.on_events(click + ev(uinput.EV_KEY, BTN_RIGHT, 1) + SYN)
        self.assertEqual(virtual.forwarded, [click + SYN])

    def test_nothing_is_passed_on_without_the_grab(self):
        m, virtual, calls, done = mouse_mapper()
        m._grabbed = False  # no uinput: the mouse still reaches the desktop by itself
        m.remap = {"forward": "run:true"}
        m.on_events(ev(uinput.EV_REL, uinput.REL_X, 5) + SYN + ev(uinput.EV_KEY, BTN_EXTRA, 1) + SYN)
        self.assertTrue(done.wait(2))
        self.assertEqual(virtual.forwarded, [])

    def test_lost_events_release_what_is_no_longer_held(self):
        m, virtual, _c, _d = mouse_mapper()
        m.remap = {"right": "disabled"}
        m.on_events(ev(uinput.EV_KEY, BTN_LEFT, 1) + SYN)
        with mock.patch.object(m, "_keys_down", return_value=0):
            m.on_events(ev(uinput.EV_SYN, uinput.SYN_DROPPED, 0) + ev(uinput.EV_REL, uinput.REL_X, 3) + SYN
                        + ev(uinput.EV_REL, uinput.REL_Y, 1) + SYN)
        self.assertEqual(virtual.forwarded[1:],
                         [ev(uinput.EV_KEY, BTN_LEFT, 0) + SYN + ev(uinput.EV_REL, uinput.REL_Y, 1) + SYN])

    def test_motion_passes_whole_without_looking_at_each_event(self):
        m, virtual, _c, _d = mouse_mapper()
        m.remap = {"back": "disabled"}
        motion = (ev(uinput.EV_REL, uinput.REL_X, 5) + ev(uinput.EV_REL, uinput.REL_Y, -3) + SYN
                  + ev(uinput.EV_REL, uinput.REL_WHEEL, -1) + ev(uinput.EV_REL, uinput.REL_WHEEL_HI_RES, -120) + SYN)
        with mock.patch.object(m, "_filter", wraps=m._filter) as filter_, \
                mock.patch.object(m, "_keys_down", return_value=0):
            m.on_events(motion)
            filter_.assert_not_called()
            self.assertEqual(virtual.forwarded, [motion])
            # a button, EV_MSC, SYN_DROPPED, a frame still being skipped or a torn read: one event at a time
            for data in (ev(uinput.EV_KEY, BTN_LEFT, 1) + SYN, ev(EV_MSC, MSC_SCAN, 0x90004) + motion,
                         ev(uinput.EV_SYN, uinput.SYN_DROPPED, 0) + motion, motion[:-1]):
                filter_.reset_mock()
                m._dropped = False
                m.on_events(data)
                filter_.assert_called_once_with(data)
            m._dropped = True
            filter_.reset_mock()
            m.on_events(motion)
            filter_.assert_called_once_with(motion)

    def test_the_type_and_code_bytes(self):
        event = ev(0x0102, 0x0304, -1)
        self.assertEqual((event[B.TYPE_BYTE], event[B.CODE_BYTE]), (0x02, 0x04))  # the low bytes

    def test_a_failing_virtual_device_gives_the_mouse_back(self):
        m, virtual, _c, _d = mouse_mapper()
        errors = []
        m._notify = lambda k, v: errors.append(v) if k == "error" else None
        m._fd = os.open(os.devnull, os.O_RDONLY)  # EVIOCGRAB 0 fails there, quietly
        self.addCleanup(os.close, m._fd)
        virtual.forward = mock.Mock(side_effect=OSError(9, "Bad file descriptor"))
        m.on_events(ev(uinput.EV_REL, uinput.REL_X, 5) + SYN)
        self.assertFalse(m._grabbed)
        self.assertEqual(len(errors), 1)
        m.on_events(ev(uinput.EV_REL, uinput.REL_X, 5) + SYN)  # the desktop has it again: nothing more to pass on
        self.assertEqual(virtual.forward.call_count, 1)

    def test_device_actions_are_for_headsets(self):
        m, _v, _c, _d = mouse_mapper()
        with self.assertRaises(ValueError):
            m.check_actions(["mic-mute"])
        with self.assertRaises(ValueError):
            m.apply("buttons", {"back": "spatial"})
        m.check_actions(["ctrl+c", "media:next", "mouse:double-click", "macro:x", "run:true", "disabled"])
        mapper()[0].check_actions(["mic-mute"])  # headsets keep them

    def test_a_macro_with_an_unknown_mode_is_refused_whole(self):
        m, _virtual, _c, _d = mouse_mapper()
        m.apply("button_macros", {"copy": {"steps": "ctrl+c", "mode": "once"}})
        with self.assertRaises(ValueError):
            m.apply("button_macros", {"copy": {"steps": "ctrl+c", "mode": "once"},
                                      "paste": {"steps": "ctrl+v", "mode": "hlod"}})
        self.assertEqual(list(m.macros), ["copy"])  # unchanged: the window can't show an unknown mode

    def test_settings_are_replaced_whole_not_changed_in_place(self):
        """The reader and the actions worker read remap and macros once per event, with no lock, and work
        on the dict they got: a change must put a new dict there. That already holds; this keeps it so."""
        m, _virtual, _c, _d = mouse_mapper()
        m.apply("button_macros", {"copy": {"steps": "ctrl+c", "mode": "once"}})
        held = m.macros
        m.apply("button_macros", {"copy": {"steps": "ctrl+c", "mode": "once"},
                                  "paste": {"steps": "ctrl+v", "mode": "once"}})
        self.assertEqual(list(held), ["copy"])
        self.assertIsNot(m.macros, held)
        m.load_state({"buttons": {"back": "disabled"}})
        held = m.remap
        m.apply("buttons", {})
        self.assertEqual(held, {"back": "disabled"})
        self.assertEqual(m.remap, {})
        self.assertIsNot(m.remap, held)

    def test_macro_modes(self):
        m, virtual, _c, _d = mouse_mapper()
        m.macros = {"spam": {"steps": "a", "mode": "hold"}, "auto": {"steps": "b", "mode": "toggle"},
                    "one": {"steps": "c", "mode": "once"}}
        m.remap = {"forward": "macro:spam", "back": "macro:auto", "middle": "macro:one"}

        def plays(text):
            return sum(1 for events in virtual.played if events == keymap.parse_macro(text))

        def settled(text):
            for t in list(m._repeaters):
                t.join(2)
            n = plays(text)
            time.sleep(0.1)
            return n == plays(text)
        m.on_events(ev(uinput.EV_KEY, BTN_MIDDLE, 1) + SYN + ev(uinput.EV_KEY, BTN_MIDDLE, 0) + SYN)
        self.assertTrue(wait_for(lambda: plays("c") == 1))
        # hold: repeats from press to release
        m.on_events(ev(uinput.EV_KEY, BTN_EXTRA, 1) + SYN)
        self.assertTrue(wait_for(lambda: plays("a") >= 3))
        m.on_events(ev(uinput.EV_KEY, BTN_EXTRA, 0) + SYN)
        self.assertTrue(settled("a"))
        # toggle: the release changes nothing, the next press ends it
        m.on_events(ev(uinput.EV_KEY, BTN_SIDE, 1) + SYN + ev(uinput.EV_KEY, BTN_SIDE, 0) + SYN)
        self.assertTrue(wait_for(lambda: plays("b") >= 3))
        self.assertTrue(m._repeaters[-1].is_alive())
        m.on_events(ev(uinput.EV_KEY, BTN_SIDE, 1) + SYN + ev(uinput.EV_KEY, BTN_SIDE, 0) + SYN)
        self.assertTrue(settled("b"))
        # stop() (unplug, nothing remapped any more) ends a running one at once
        m.on_events(ev(uinput.EV_KEY, BTN_SIDE, 1) + SYN)
        self.assertTrue(wait_for(lambda: m._repeaters and m._repeaters[-1].is_alive()))
        m._end_repeats(abort=True)
        self.assertEqual(m._repeaters, [])
        self.assertEqual(plays("c"), 1)
        passed = b"".join(virtual.forwarded)
        self.assertEqual(passed, SYN * (len(passed) // len(SYN)))  # the frame ends only, not the buttons

    def test_holds_the_mouse_only_while_something_is_remapped(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = os.path.join(tmp, "event")
            os.mkfifo(fifo)
            m, _v, calls, done = mouse_mapper()
            m._virtual, m._grabbed = None, False
            m.event_path = fifo
            with mock.patch.object(uinput, "available", lambda: False):
                m.apply("buttons", {"forward": "run:true"})
                self.assertIsNotNone(m._fd)
                writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                os.write(writer, ev(uinput.EV_REL, uinput.REL_X, 1) + SYN + ev(uinput.EV_KEY, BTN_EXTRA, 1) + SYN)
                self.assertTrue(done.wait(2))
                self.assertEqual(calls, [("run", "true")])
                m.apply("buttons", {})
                self.assertIsNone(m._fd)
                os.close(writer)



class ReaderEnds(unittest.TestCase):
    """However the reader thread ends, short of stop(), the mouse goes back to the desktop."""

    def run_reader(self, m, data, close_writer=False):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        m._fd = r
        os.write(w, data)
        if close_writer:
            os.close(w)
        else:
            self.addCleanup(os.close, w)
        closed = []
        m._virtual.close = lambda: closed.append(True)
        with mock.patch.object(B.fcntl, "ioctl") as ioctl:
            m._thread = threading.Thread(target=m._read, daemon=True)
            m._thread.start()
            m._thread.join(timeout=2)
        self.assertFalse(m._thread.is_alive())
        return ioctl, closed

    def test_a_crash_lets_go_of_the_mouse(self):
        m, _virtual, _c, _d = mouse_mapper()
        errors = []
        m._notify = lambda k, v: errors.append(v) if k == "error" else None
        m.on_events = mock.Mock(side_effect=KeyError("bug"))
        with self.assertLogs(B.log, "ERROR"):
            ioctl, closed = self.run_reader(m, ev(uinput.EV_REL, uinput.REL_X, 5) + SYN)
        ioctl.assert_called_once_with(m._fd, B.EVIOCGRAB, 0)
        self.assertFalse(m._grabbed)
        self.assertEqual(closed, [True])  # the kernel releases what the virtual device held
        self.assertIsNone(m._virtual)
        self.assertTrue(m._abort.is_set())  # repeating macros end
        self.assertEqual(len(errors), 1)
        self.assertIn("bug", errors[0])

    def test_unplugging_lets_go_quietly(self):
        m, _virtual, _c, _d = mouse_mapper()
        errors = []
        m._notify = lambda k, v: errors.append(v) if k == "error" else None
        ioctl, closed = self.run_reader(m, b"", close_writer=True)
        ioctl.assert_called_once_with(m._fd, B.EVIOCGRAB, 0)
        self.assertFalse(m._grabbed)
        self.assertEqual(closed, [True])
        self.assertEqual(errors, [])

    def test_stop_lets_go_itself(self):
        m, _virtual, _c, _d = mouse_mapper()
        m._give_back = mock.Mock()
        r, w = os.pipe()
        self.addCleanup(os.close, w)
        m._fd = r  # stop() closes it
        m._thread = threading.Thread(target=m._read, daemon=True)
        m._thread.start()
        with mock.patch.object(B.fcntl, "ioctl") as ioctl:
            m.stop()
        m._give_back.assert_not_called()
        ioctl.assert_called_once_with(r, B.EVIOCGRAB, 0)
        self.assertIsNone(m._fd)



class SwitchInterval(unittest.TestCase):
    """While a mouse is taken, the reader thread gets the GIL sooner."""

    def setUp(self):
        self.before = sys.getswitchinterval()
        self.addCleanup(sys.setswitchinterval, self.before)

    def test_taking_the_mouse_lowers_it_until_it_is_let_go(self):
        m, _virtual, _c, _d = mouse_mapper()
        m._virtual, m._grabbed = None, False
        m.event_path = os.devnull
        m._read = lambda: None  # no reader: only the grab is looked at
        m._wait_for_release = lambda: None
        with mock.patch.object(B.uinput, "available", return_value=True), \
                mock.patch.object(B.uinput, "VirtualInput", FakeVirtual), mock.patch.object(B.fcntl, "ioctl"):
            m._open()
            self.assertTrue(m._grabbed)
            self.assertEqual(sys.getswitchinterval(), min(self.before, B.SWITCH_SECONDS))
            m.stop()
        self.assertEqual(sys.getswitchinterval(), self.before)

    def test_counted_over_the_mice(self):
        a, b = mouse_mapper()[0], mouse_mapper()[0]
        a._quick_switch(True)
        b._quick_switch(True)
        a._quick_switch(True)  # twice the same way: still one
        with mock.patch.object(B.fcntl, "ioctl"):
            a._ungrab()
            self.assertEqual(sys.getswitchinterval(), min(self.before, B.SWITCH_SECONDS))
            a._ungrab()
            self.assertEqual(sys.getswitchinterval(), min(self.before, B.SWITCH_SECONDS))
            b._ungrab()
        self.assertEqual(sys.getswitchinterval(), self.before)

    def test_headsets_leave_it(self):
        m, _calls, _done = mapper()
        m.event_path = os.devnull
        m._read = lambda: None
        with mock.patch.object(B.uinput, "available", return_value=True), \
                mock.patch.object(B.uinput, "VirtualInput", FakeVirtual), mock.patch.object(B.fcntl, "ioctl"):
            m._open()
            self.assertTrue(m._grabbed)
            self.assertEqual(sys.getswitchinterval(), self.before)
            m.stop()


class StopRaces(unittest.TestCase):
    """stop() runs on the session worker, the quit thread and the hidraw reader: one of them lets go."""

    def grabbed_mouse(self):
        m, virtual, _c, _d = mouse_mapper()
        r, w = os.pipe()
        self.addCleanup(os.close, w)
        m._fd = r
        m._thread = threading.Thread(target=m._read, daemon=True)
        m._thread.start()
        virtual.closes = 0

        def close():
            virtual.closes += 1
        virtual.close = close
        return m, virtual, r

    def test_concurrent_stops_close_once(self):
        m, virtual, fd = self.grabbed_mouse()
        closed, real_close = [], os.close

        def counting_close(n):
            closed.append(n)
            real_close(n)
        start = threading.Barrier(4)
        errors = []

        def stop():
            start.wait()
            try:
                m.stop()
            except OSError as e:
                errors.append(e)
        threads = [threading.Thread(target=stop, daemon=True) for _ in range(4)]
        with mock.patch.object(B.fcntl, "ioctl") as ioctl, mock.patch.object(B.os, "close", counting_close):
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
        self.assertFalse([t for t in threads if t.is_alive()], "a stop() is stuck reading the stop pipe")
        self.assertEqual(errors, [])
        self.assertEqual(closed.count(fd), 1)
        self.assertEqual(virtual.closes, 1)
        ioctl.assert_called_once_with(fd, B.EVIOCGRAB, 0)
        self.assertIsNone(m._fd)

    def test_a_reader_ending_during_stop_leaves_the_cleanup_to_it(self):
        m, virtual, _fd = self.grabbed_mouse()
        reader = m._thread
        with mock.patch.object(B.fcntl, "ioctl") as ioctl:
            with m._lock:  # as stop() holds it while it waits for the reader
                giving_back = threading.Thread(target=m._give_back, daemon=True)
                m._thread = giving_back
                giving_back.start()
                time.sleep(0.1)
                self.assertTrue(giving_back.is_alive(), "waits for the lock while it is still the reader")
                m._thread = None  # stop() took it
                giving_back.join(timeout=1)
                self.assertFalse(giving_back.is_alive(), "gave up instead of stalling stop()")
            ioctl.assert_not_called()
        self.assertTrue(m._grabbed)
        self.assertEqual(virtual.closes, 0)
        m._thread = reader
        with mock.patch.object(B.fcntl, "ioctl"):
            m.stop()

    def test_close_during_update_waits_for_it(self):
        m, _calls, _done = mapper()
        opened = threading.Event()
        release = threading.Event()

        def slow_open():
            opened.set()
            release.wait(2)
            m._fd = os.open(os.devnull, os.O_RDONLY)
        m._open = slow_open
        m.remap = {"previous": "sidetone"}
        update = threading.Thread(target=m._update)
        update.start()
        self.assertTrue(opened.wait(2))
        closing = threading.Thread(target=m.close, daemon=True)
        closing.start()
        time.sleep(0.1)
        self.assertTrue(closing.is_alive(), "close() waits for the open in progress")
        release.set()
        update.join(timeout=2)
        closing.join(timeout=2)
        self.assertFalse(closing.is_alive())
        self.assertIsNone(m._fd, "close() stopped what the update opened")


if __name__ == "__main__":
    unittest.main()
