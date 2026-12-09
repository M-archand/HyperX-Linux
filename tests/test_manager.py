import os
import queue
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from hyperx_linux import controls as C
from hyperx_linux import manager
from hyperx_linux.config import Config
from hyperx_linux.drivers import DRIVERS
from hyperx_linux.drivers import mouse_dseries as dseries
from hyperx_linux.drivers.base import Driver, Kind, Support
from hyperx_linux.hid import HidError
from hyperx_linux.lock import APP, DeviceLock

from .fakes import FakeNode


class StreamingDriver(Driver):
    """A keyboard that re-sends its lighting frame every 20 ms."""
    name = "Streaming keyboard"
    kind = Kind.KEYBOARD
    support = Support.COMMUNITY
    ids = ((0x0951, 0x0001, ""),)
    keepalive_seconds = 0.02

    def __init__(self, node, notify):
        super().__init__(node, notify)
        self.keepalives = 0

    def keepalive(self) -> None:
        self.keepalives += 1


class BusyDriver(StreamingDriver):
    """Its frames are refused (e.g. another tool holds the keyboard)."""
    keepalive_seconds = 0.01

    def __init__(self, node, notify):
        super().__init__(node, notify)
        self.busy = True

    def keepalive(self) -> None:
        super().keepalive()
        if self.busy:
            raise HidError("device busy")


class OfflineMouse(StreamingDriver):
    """A wireless mouse whose dongle is plugged in but the mouse is off."""
    kind = Kind.MOUSE
    wireless = True

    def __init__(self, node, notify):
        super().__init__(node, notify)
        self.online = False


class UnpickedKeyboard(StreamingDriver):
    """A keyboard that streams once a colour is picked, and none is yet."""
    streaming = False


class IdleDevice(Driver):
    """Nothing to stream: only polled (battery) every minute, like most headsets."""
    name = "Idle device"
    kind = Kind.MOUSE  # a headset would also start the audio engine and button mapper
    support = Support.COMMUNITY
    ids = ((0x0951, 0x0002, ""),)


class CountingQueue(queue.Queue):
    def __init__(self):
        super().__init__()
        self.waits = 0

    def get(self, block=True, timeout=None):
        self.waits += 1
        return super().get(block, timeout)


class HookedSet(set):
    """Runs `hook` once, when resume() looks whether a reason to pause is left."""
    hook = None

    def __bool__(self):
        left = len(self) > 0
        hook, self.hook = self.hook, None
        if hook:
            hook()
        return left


def wait_until(condition, timeout=2.0) -> bool:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


class SessionTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.manager = manager.Manager(Config(os.path.join(tmp.name, "config.json")))
        self.errors: list[object] = []
        self.manager.on_change = lambda s, k, v: self.errors.append(v) if k == "error" else None

    def session(self, driver_cls) -> manager.Session:
        info = types.SimpleNamespace(path="/dev/hidraw99", usb_path="1-1", vid=0x0951, pid=0x0001)
        with mock.patch.object(manager, "Node", lambda info: FakeNode()):
            return manager.Session(self.manager, info, driver_cls)

    def start(self, session: manager.Session) -> threading.Thread:
        # daemon: a worker that never exits fails its test instead of hanging the whole run
        thread = threading.Thread(target=session._run, daemon=True)
        thread.start()
        self.addCleanup(lambda: (session._stop.set(), session._jobs.put(None)))
        return thread

    def run_for(self, session: manager.Session, seconds: float) -> None:
        thread = self.start(session)
        time.sleep(seconds)
        session._stop.set()
        session._jobs.put(None)
        thread.join(2)

    def shown(self) -> list[object]:
        return [e for e in self.errors if e]


class SessionErrorTests(SessionTestCase):
    def setUp(self):
        super().setUp()
        self.s = self.session(BusyDriver)
        self.driver = self.s.driver

    def test_repeated_keepalive_failure_is_reported_once(self):
        for _ in range(20):
            self.assertFalse(self.s._safe(self.driver.keepalive, "keepalive"))
        self.assertEqual(self.shown(), ["device busy"])

    def test_other_tasks_succeeding_do_not_repeat_it(self):
        for _ in range(5):
            self.s._safe(self.driver.keepalive, "keepalive")
            self.s._safe(self.driver.poll, "poll")
        self.assertEqual(self.shown(), ["device busy"])

    def test_reported_again_after_the_task_recovers(self):
        self.s._safe(self.driver.keepalive, "keepalive")
        self.driver.busy = False
        self.assertTrue(self.s._safe(self.driver.keepalive, "keepalive"))
        self.driver.busy = True
        self.s._safe(self.driver.keepalive, "keepalive")
        self.assertEqual(self.shown(), ["device busy", "device busy"])

    def test_user_actions_always_report(self):
        for _ in range(2):
            self.s._safe(self.driver.keepalive)
        self.assertEqual(self.shown(), ["device busy", "device busy"])

    def test_failing_keepalive_backs_off(self):
        self.run_for(self.s, 0.6)
        # every 10 ms would be ~60 attempts; doubling the wait gives ~6
        self.assertLess(self.driver.keepalives, 15)
        self.assertEqual(self.shown(), ["device busy"])


    def test_a_bug_is_reported_once_with_its_type(self):
        with self.assertLogs(manager.log) as logs:
            for _ in range(3):
                self.assertFalse(self.s._safe(lambda: tuple(int(c) for c in 5), "poll"))
        self.assertEqual(self.shown(), ["TypeError: 'int' object is not iterable"])
        self.assertEqual([(r.levelname, r.getMessage(), r.exc_info is not None) for r in logs.records],
                         [("ERROR", "Streaming keyboard: poll failed", True)])

    def test_a_device_error_is_logged_without_traceback(self):
        with self.assertLogs(manager.log) as logs:
            self.s._safe(self.driver.keepalive, "keepalive")
        self.assertEqual([(r.levelname, r.getMessage(), r.exc_info) for r in logs.records],
                         [("WARNING", "Streaming keyboard: device busy", None)])


class BrokenDriver(StreamingDriver):
    def __init__(self, node, notify):
        super().__init__(node, notify)
        raise TypeError("bad descriptor")


class HeadsetDriver(StreamingDriver):
    kind = Kind.HEADSET
    closed = 0

    def close(self) -> None:
        HeadsetDriver.closed += 1


class PickyDevice(StreamingDriver):
    """Takes a level up to 10; wireless, so it can be off."""
    wireless = True
    controls = (C.Range("level", "Level", C.Group.AUDIO, readable=False, persist=True, min=0, max=20, step=1),)

    def apply(self, control_id, value):
        if self.online is False:
            raise HidError("the headset is off")
        if value > 10:
            raise ValueError("refused")
        self.set_value(control_id, value)


class SavedOnceWrittenTests(SessionTestCase):
    """A value is saved once the device or engine took it: a refused one isn't re-applied (and refused
    again) at every reconnect."""

    def set(self, s, control_id, value, live=False):
        s.set(control_id, value, live)
        jobs = s._engine_jobs if s.engine_for(control_id) else s._jobs
        s._safe(jobs.get_nowait())  # as the worker runs it
        return s.manager.config.device(s.driver_id).get(control_id)

    def test_a_refused_value_is_not_saved(self):
        s = self.session(PickyDevice)
        s.driver.online = True
        self.assertIsNone(self.set(s, "level", 15))
        self.assertEqual(self.shown(), ["refused"])
        self.assertEqual(self.set(s, "level", 5), 5)
        self.assertEqual(self.set(s, "level", 15), 5)  # the last one it took

    def test_a_device_that_is_off_gets_it_when_back(self):
        s = self.session(PickyDevice)
        s.driver.online = False
        self.assertEqual(self.set(s, "level", 7), 7)  # _connect applies it on reconnect
        self.assertEqual(self.shown(), ["the headset is off"])

    def test_engine_values_too(self):
        with mock.patch.object(manager.audio, "available", lambda: False), \
                mock.patch.object(manager.buttons.ButtonMapper, "for_node", return_value=None):
            s = self.session(HeadsetDriver)

        def apply(cid, value, live):
            if value == "rnnoise":
                raise ValueError("the RNNoise plugin isn't installed (noise-suppression-for-voice)")
        noise = manager.audio.noise_control((("off", "Off"), ("rnnoise", "RNNoise")))
        s.audio = types.SimpleNamespace(controls=(noise,), apply=apply, stop=lambda: None,
                                        handles=lambda cid: cid == "mic_noise")
        self.assertIsNone(self.set(s, "mic_noise", "rnnoise"))
        self.assertEqual(self.set(s, "mic_noise", "off"), "off")


class UnplugTests(SessionTestCase):
    """A write cut off by unplugging the device is no error to show: the device is leaving."""

    def failing_write(self, err, unplug_after=None):
        s = self.session(StreamingDriver)

        def write():
            try:
                raise OSError(err, os.strerror(err))
            except OSError as e:
                raise HidError(f"write failed: {e}") from e
        if unplug_after is not None:
            threading.Timer(unplug_after, s.node.close).start()  # the reader notices a moment later
        with mock.patch.object(manager, "UNPLUG_WAIT_SECONDS", 0.3):
            start = time.monotonic()
            ok = s._safe(write, "keepalive")
        return ok, time.monotonic() - start

    def test_a_write_cut_off_by_unplugging_shows_nothing(self):
        with self.assertLogs(manager.log, "INFO") as logs:
            ok, _took = self.failing_write(manager.errno.EPROTO, unplug_after=0.1)
        self.assertFalse(ok)
        self.assertEqual(self.shown(), [])
        self.assertIn("unplugged", logs.output[0])

    def test_the_same_error_on_a_device_that_stays_is_shown(self):
        with self.assertLogs(manager.log, "WARNING"):
            ok, took = self.failing_write(manager.errno.EPROTO)
        self.assertFalse(ok)
        self.assertEqual(self.shown(), ["write failed: [Errno 71] Protocol error"])
        self.assertGreaterEqual(took, 0.3)

    def test_a_refusal_is_shown_at_once(self):
        with self.assertLogs(manager.log, "WARNING"):
            _ok, took = self.failing_write(manager.errno.EPIPE)
        self.assertEqual(self.shown(), ["write failed: [Errno 32] Broken pipe"])
        self.assertLess(took, 0.1)

    def test_a_job_on_a_closed_node_shows_nothing(self):
        s = self.session(StreamingDriver)
        s.node.close()

        def write():
            raise HidError("write failed: device closed")
        with self.assertLogs(manager.log, "INFO"):
            self.assertFalse(s._safe(write))
        self.assertEqual(self.shown(), [])


class EngineStopTests(SessionTestCase):
    """Engine work that starts processes and _stop_audio() take turns: nothing outlives the session."""

    def session_with_engine(self):
        with mock.patch.object(manager.audio, "available", lambda: False), \
                mock.patch.object(manager.buttons.ButtonMapper, "for_node", return_value=None):
            session = self.session(HeadsetDriver)
        calls = []
        session.audio = types.SimpleNamespace(controls=(manager.audio.SPATIAL,), stop=lambda: calls.append("stop"),
                                              restore=lambda saved: calls.append("restore"),
                                              apply=lambda cid, value, live: calls.append("apply"),
                                              handles=lambda cid: cid == "spatial")
        return session, calls

    def test_stopping_waits_for_a_restore_in_progress_and_stops_what_it_started(self):
        session, calls = self.session_with_engine()
        restoring, release = threading.Event(), threading.Event()

        def slow_restore(saved):
            restoring.set()
            release.wait(2)
            calls.append("restore")
        session.audio.restore = slow_restore
        worker = session._engine_thread
        worker.start()
        session._connect()  # queues the restore for the engines' worker
        self.assertTrue(restoring.wait(2))
        stopping = threading.Thread(target=session._stop_audio, daemon=True)
        stopping.start()
        time.sleep(0.1)
        self.assertTrue(stopping.is_alive(), "waits for the restore")
        release.set()
        session._engine_jobs.put(None)
        worker.join(2)
        stopping.join(2)
        self.assertEqual(calls, ["restore", "stop"])

    def test_no_engine_work_after_stopping(self):
        session, calls = self.session_with_engine()
        session._stop_audio()
        session._connect()  # a worker that only now gets to connect
        session.set("spatial", True)
        while not session._engine_jobs.empty():  # the restore and the apply, as the engines' worker runs them
            session._engine_jobs.get_nowait()()
        session._stop_audio()  # again (unplug after quit): once is enough
        self.assertEqual(calls, ["stop"])

    def test_slow_engine_work_does_not_hold_up_the_device(self):
        session, calls = self.session_with_engine()
        release = threading.Event()
        session.audio.apply = lambda cid, value, live: (release.wait(2), calls.append("apply"))
        session._engine_thread.start()
        self.addCleanup(session._engine_jobs.put, None)
        self.addCleanup(release.set)
        session.set("spatial", True)  # e.g. PipeWire taking seconds to start a graph
        device_job = threading.Event()
        session.submit(device_job.set)
        self.start(session)
        self.assertTrue(device_job.wait(1), "the device's worker waited for the engine")
        self.assertEqual(calls, [])
        release.set()
        self.assertTrue(wait_until(lambda: calls == ["apply", "restore"]))  # the connect queued a restore after it


class SessionStartFailureTests(SessionTestCase):
    def make(self, driver_cls):
        nodes = []
        info = types.SimpleNamespace(path="/dev/hidraw99", usb_path="1-1", vid=0x0951, pid=0x0001)
        with mock.patch.object(manager, "Node", lambda info: nodes.append(FakeNode()) or nodes[-1]):
            with self.assertRaises(Exception) as caught:
                manager.Session(self.manager, info, driver_cls)
        return nodes[0], caught.exception

    def test_node_is_closed_when_the_driver_fails(self):
        node, error = self.make(BrokenDriver)
        self.assertIsInstance(error, TypeError)
        self.assertTrue(node.closed)

    def test_engines_driver_and_node_are_closed_when_an_engine_fails(self):
        engine = mock.Mock(controls=())
        HeadsetDriver.closed = 0
        with mock.patch.object(manager.audio, "available", lambda: True), \
                mock.patch.object(manager.audio, "AudioEngine", lambda *a: engine), \
                mock.patch.object(manager.buttons.ButtonMapper, "for_node", side_effect=OSError("no evdev")):
            node, error = self.make(HeadsetDriver)
        self.assertIsInstance(error, OSError)
        engine.stop.assert_called_once()
        self.assertEqual(HeadsetDriver.closed, 1)
        self.assertTrue(node.closed)

    def test_a_failing_cleanup_does_not_hide_the_error(self):
        engine = mock.Mock(controls=())
        engine.stop.side_effect = RuntimeError("stuck")
        with mock.patch.object(manager.audio, "available", lambda: True), \
                mock.patch.object(manager.audio, "AudioEngine", lambda *a: engine), \
                mock.patch.object(manager.buttons.ButtonMapper, "for_node", side_effect=OSError("no evdev")), \
                self.assertLogs(manager.log):
            node, error = self.make(HeadsetDriver)
        self.assertIsInstance(error, OSError)
        self.assertTrue(node.closed)



class SessionEndTests(SessionTestCase):
    def test_the_button_mapper_is_closed_for_good(self):
        mapper = mock.Mock(controls=())
        with mock.patch.object(manager.audio, "available", lambda: False), \
                mock.patch.object(manager.buttons.ButtonMapper, "for_node", return_value=mapper):
            session = self.session(HeadsetDriver)
        self.assertIs(session.buttons, mapper)
        session.stop()
        mapper.close.assert_called_once()  # close(), not stop(): it also ends the worker thread and pipe
        mapper.stop.assert_not_called()


class MouseButtonMapperTests(unittest.TestCase):
    """The button mapper is opt-in per driver (host_buttons): the D-series mice, no other mouse."""

    def device(self, driver_cls):
        node = FakeNode()
        vid, pid, _v = driver_cls.ids[0]
        info = types.SimpleNamespace(path="/dev/hidraw99", usb_path="1-1", vid=vid, pid=pid)
        with mock.patch.object(manager, "Node", lambda info: node), \
                mock.patch.object(manager.buttons.ButtonMapper, "for_node", return_value="mapper") as for_node:
            dev = manager.Device(info, driver_cls)
        self.assertEqual(node.written + node.features, [], "no HID command for the buttons")
        return dev, for_node

    def test_dart_and_haste_wireless_get_it(self):
        for cls in (dseries.Dart, dseries.DartCable, dseries.HasteWireless, dseries.HasteWirelessCable):
            with self.subTest(cls.__name__):
                dev, for_node = self.device(cls)
                self.assertEqual(dev.buttons, "mapper")
                # mice get no device actions (mic mute, sidetone, spatial are the headsets')
                for_node.assert_called_once_with("/dev/hidraw99", mock.ANY, mock.ANY, (), manager.buttons.MOUSE)

    def test_other_mice_do_not(self):
        others = [d for d in DRIVERS if d.kind == Kind.MOUSE and d.__module__ != dseries.__name__]
        self.assertTrue(others)
        for cls in others + [dseries.FPSProCD, IdleDevice]:
            with self.subTest(cls.__name__):
                dev, for_node = self.device(cls)
                for_node.assert_not_called()
                self.assertIsNone(dev.buttons)

    def test_only_the_d_series_opts_in(self):
        self.assertEqual({d for d in DRIVERS if d.host_buttons},
                         {dseries.Dart, dseries.DartCable, dseries.HasteWireless, dseries.HasteWirelessCable})


class SessionWorkerTests(SessionTestCase):
    def test_worker_survives_a_bug(self):
        s = self.session(IdleDevice)
        ran = []
        s.submit(lambda: tuple(int(c) for c in 5))  # e.g. a malformed saved colour reaching apply()
        s.submit(lambda: ran.append(True))
        with self.assertLogs(manager.log):
            self.run_for(s, 0.2)
        self.assertEqual(ran, [True])
        self.assertIn("TypeError: 'int' object is not iterable", self.shown())

    def test_keepalive_keeps_its_rate(self):
        s = self.session(StreamingDriver)
        self.run_for(s, 0.4)
        self.assertGreater(s.driver.keepalives, 10)  # ~20 at 20 ms
        self.assertLess(s.driver.keepalives, 30)

    def test_keepalive_rate_follows_the_driver(self):
        s = self.session(StreamingDriver)
        s.driver.keepalive_seconds = 10.0  # e.g. a keyboard showing a still picture
        s.submit(lambda: setattr(s.driver, "keepalive_seconds", 0.02))  # then an animation starts
        self.run_for(s, 0.4)
        self.assertGreater(s.driver.keepalives, 10)

    def test_no_keepalive_while_a_wireless_device_is_off(self):
        s = self.session(OfflineMouse)
        self.run_for(s, 0.2)
        self.assertEqual(s.driver.keepalives, 0)

    def test_no_wakeups_until_a_colour_is_picked(self):
        s = self.session(UnpickedKeyboard)
        s._jobs = CountingQueue()
        self.run_for(s, 0.3)
        self.assertEqual(s.driver.keepalives, 0)
        self.assertLessEqual(s._jobs.waits, 2)  # streaming, it would wake every 20 ms

    def test_picking_a_colour_starts_the_stream(self):
        s = self.session(UnpickedKeyboard)
        s.submit(lambda: setattr(s.driver, "streaming", True))  # e.g. apply("color", ...)
        self.run_for(s, 0.3)
        self.assertGreater(s.driver.keepalives, 5)

    def test_idle_worker_sleeps_until_its_poll(self):
        s = self.session(IdleDevice)
        s._jobs = CountingQueue()
        self.run_for(s, 0.8)
        self.assertLessEqual(s._jobs.waits, 2)  # a fixed 0.25 s tick would wake it 4 times

    def test_unplug_wakes_the_worker(self):
        s = self.session(IdleDevice)
        thread = self.start(s)
        time.sleep(0.05)
        s._on_close()
        thread.join(1)
        self.assertFalse(thread.is_alive())


class SlowKeepalive(StreamingDriver):
    """Each keep-alive takes a while, like a keyboard frame of several feature reports."""
    sending = False

    def keepalive(self) -> None:
        self.sending = True
        time.sleep(0.05)
        self.keepalives += 1
        self.sending = False


class PauseTests(SessionTestCase):
    def running(self, driver_cls) -> manager.Session:
        s = self.session(driver_cls)
        self.manager.sessions[s.key] = s
        self.start(s)
        return s

    def test_pause_returns_once_no_frame_is_being_sent(self):
        s = self.running(SlowKeepalive)
        time.sleep(0.12)  # mid-stream
        self.assertTrue(self.manager.pause())
        self.assertFalse(s.driver.sending)
        sent = s.driver.keepalives
        time.sleep(0.2)
        self.assertEqual(s.driver.keepalives, sent)  # nothing while the system sleeps
        self.manager.resume()
        time.sleep(0.2)
        self.assertGreater(s.driver.keepalives, sent)

    def test_a_busy_worker_does_not_hold_sleep_forever(self):
        s = self.running(IdleDevice)
        s.submit(lambda: time.sleep(0.5))  # e.g. saving lighting to the keyboard
        time.sleep(0.02)
        start = time.monotonic()
        with self.assertLogs(manager.log, "WARNING") as logs:
            self.assertFalse(self.manager.pause(timeout=0.1))
        self.assertLess(time.monotonic() - start, 0.3)
        self.assertIn("still busy when the system went to sleep", logs.output[0])

    def test_a_locked_session_stops_the_frames_until_unlocked(self):
        s = self.session(StreamingDriver)
        s._jobs = CountingQueue()
        self.manager.sessions[s.key] = s
        self.start(s)
        time.sleep(0.1)
        self.assertTrue(self.manager.pause(timeout=None, reason="lock"))
        time.sleep(0.05)  # a frame in progress ends
        sent, waits = s.driver.keepalives, s._jobs.waits
        self.manager.pause(reason="sleep")  # locked, then suspended
        self.manager.resume("sleep")
        time.sleep(0.2)
        self.assertTrue(self.manager.paused)  # still locked
        self.assertEqual(s.driver.keepalives, sent)
        self.assertLessEqual(s._jobs.waits - waits, 2)  # the sleep barrier: no wake-up every 20 ms
        self.manager.resume("lock")
        time.sleep(0.1)
        self.assertFalse(self.manager.paused)
        self.assertGreater(s.driver.keepalives, sent)  # at once, not at the next poll

    def test_closed_sessions_are_not_waited_for(self):
        s = self.session(IdleDevice)  # worker never started
        self.manager.sessions[s.key] = s
        s.node.closed = True
        self.assertTrue(self.manager.pause(timeout=1.0))

    def test_a_pause_during_resume_is_not_lost(self):
        m = self.manager
        m._pauses = pauses = HookedSet()
        m.pause(timeout=None, reason="sleep")
        locker = threading.Thread(target=m.pause, kwargs={"timeout": None, "reason": "lock"}, daemon=True)

        def lock_now():  # the session locks just as resume() finds no reason left
            locker.start()
            locker.join(0.2)  # until it paused (without the lock), or waits for resume() to be done (with it)
        pauses.hook = lock_now
        m.resume("sleep")
        self.assertIsNone(pauses.hook, "resume() no longer asks the set: this test checks nothing")
        locker.join(2)
        self.assertFalse(locker.is_alive())
        self.assertEqual(set(m._pauses), {"lock"})
        self.assertTrue(m.paused)


class ManagerScanTests(unittest.TestCase):
    def manager(self) -> manager.Manager:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return manager.Manager(Config(os.path.join(tmp.name, "config.json")))

    def test_open_errors_are_kept_until_the_device_goes(self):
        m = self.manager()
        node = types.SimpleNamespace(path="/dev/hidraw5", usb_path="1-2", usb_id="0951:0001", vid=0x0951, pid=1)
        nodes = [node]

        def no_permission(info):
            raise HidError("no permission on /dev/hidraw5")
        with mock.patch.object(manager, "enumerate_nodes", lambda: list(nodes)), \
                mock.patch.object(manager, "find_driver", lambda n: StreamingDriver), \
                mock.patch.object(manager, "Node", no_permission), self.assertLogs(manager.log):
            m.scan_once()
            errors, failed = m.errors, m.failed
            self.assertEqual(errors, {"1-2": "no permission on /dev/hidraw5"})
            self.assertIs(failed["1-2"], node)
            nodes.clear()  # unplugged
            m.scan_once()
        self.assertEqual((m.errors, m.failed), ({}, {}))
        self.assertEqual(errors, {"1-2": "no permission on /dev/hidraw5"})  # a copy: the GUI's stays whole

    def test_a_broken_device_does_not_stop_the_others(self):
        m = self.manager()
        broken = types.SimpleNamespace(path="/dev/hidraw5", usb_path="1-1", usb_id="0951:0001", vid=0x0951, pid=1)
        good = types.SimpleNamespace(path="/dev/hidraw6", usb_path="1-2", usb_id="0951:0002", vid=0x0951, pid=2)
        started = []

        def session(mgr, info, driver_cls):
            if info is broken:
                raise TypeError("bad constructor")
            return types.SimpleNamespace(name="Good", driver_id="StreamingDriver", support=Support.VERIFIED,
                                         start=lambda: started.append(info))
        with mock.patch.object(manager, "enumerate_nodes", lambda: [broken, good]), \
                mock.patch.object(manager, "find_driver", lambda n: StreamingDriver), \
                mock.patch.object(manager, "Session", session), self.assertLogs(manager.log) as logs:
            m.scan_once()
            m.scan_once()  # retried, but logged once
        self.assertEqual(started, [good])
        self.assertEqual(list(m.sessions), ["1-2"])
        self.assertEqual(m.errors, {"1-1": "TypeError: bad constructor"})
        self.assertIs(m.failed["1-1"], broken)
        self.assertEqual(sum("starting StreamingDriver failed" in r.getMessage() for r in logs.records), 1)

    def test_readers_get_copies(self):
        m = self.manager()
        m.errors["x"] = "y"
        m.failed["x"] = None
        m.unsupported.append(None)
        self.assertEqual((m.errors, m.failed, m.unsupported), ({}, {}, []))

    def test_scan_error_is_reported_apart_from_devices(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        m = manager.Manager(Config(os.path.join(tmp.name, "config.json")),
                            DeviceLock(APP, [os.path.join(tmp.name, "devices.lock")]))
        events = []
        m.on_change = lambda s, k, v: events.append((k, v))
        results = iter([RuntimeError("boom")] * 3 + [None] * 100)

        def scan_once():
            r = next(results)
            if r:
                raise r

        with mock.patch.object(m, "scan_once", scan_once), mock.patch.object(manager, "SCAN_SECONDS", 0.01), \
                mock.patch("traceback.print_exc"):
            m.start()
            time.sleep(0.2)
            m.stop()
            self.assertFalse(m._thread.is_alive())
        # three failures in a row: one event; then one when it's gone
        self.assertEqual(events, [("scan_error", "RuntimeError: boom"), ("scan_error", None)])
        self.assertEqual(m.errors, {})  # not shown as a device without permission
        self.assertIsNone(m.scan_error)

    def test_a_session_opened_while_quitting_never_runs(self):
        # its worker would restore the audio engine: PipeWire graphs that outlive the app
        m = self.manager()
        node = types.SimpleNamespace(path="/dev/hidraw5", usb_path="1-1", usb_id="0951:0001", vid=0x0951, pid=1)
        opening, release, calls = threading.Event(), threading.Event(), []

        def session(mgr, info, driver_cls):
            opening.set()
            release.wait(2)
            return types.SimpleNamespace(name="Late", driver_id="StreamingDriver", support=Support.VERIFIED,
                                         start=lambda: calls.append("start"), stop=lambda: calls.append("stop"))
        with mock.patch.object(manager, "enumerate_nodes", lambda: [node]), \
                mock.patch.object(manager, "find_driver", lambda n: StreamingDriver), \
                mock.patch.object(manager, "Session", session):
            scan = threading.Thread(target=m.scan_once, daemon=True)
            scan.start()
            self.assertTrue(opening.wait(2))
            m.stop()  # the scan thread isn't m's own here: nothing to join
            release.set()
            scan.join(2)
        self.assertEqual(calls, ["stop"])
        self.assertEqual(m.sessions, {})

    def test_stop_waits_for_the_scan_in_progress(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        m = manager.Manager(Config(os.path.join(tmp.name, "config.json")),
                            DeviceLock(APP, [os.path.join(tmp.name, "devices.lock")]))
        scanning, done = threading.Event(), []

        def scan_once():
            scanning.set()
            time.sleep(0.3)
            done.append(True)
        with mock.patch.object(m, "scan_once", scan_once), mock.patch.object(m, "_publish", lambda: None):
            m.start()
            self.assertTrue(scanning.wait(2))
            m.stop()
            self.assertEqual(done, [True], "returned before the scan ended")
            self.assertFalse(m._thread.is_alive())

    def test_waits_while_a_command_has_the_devices(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "devices.lock")
        m = manager.Manager(Config(os.path.join(tmp.name, "config.json")), DeviceLock(APP, [path]))
        events, scans = [], []
        m.on_change = lambda s, k, v: events.append((k, v and v.holder))
        command = DeviceLock("hyperx-linux listen", [path])
        command.acquire()
        with mock.patch.object(m, "scan_once", lambda: scans.append(1)), \
                mock.patch.object(manager, "SCAN_SECONDS", 0.01), self.assertLogs(manager.log):
            m.start()
            time.sleep(0.1)
            self.assertEqual(scans, [])  # nothing opened while the command runs
            command.release()
            time.sleep(0.1)
            m.stop()
            self.assertFalse(m._thread.is_alive())
        self.assertEqual(events, [("busy", "hyperx-linux listen"), ("busy", None)])  # once each
        self.assertTrue(scans)
        command.acquire()  # stop() let the devices go
        command.release()


class FakeMonitor:
    """hotplug.Monitor over a pipe: send() is a hidraw node coming or going."""

    def __init__(self):
        self.r, self.w = os.pipe2(os.O_NONBLOCK)

    def fileno(self):
        return self.r

    def send(self):
        os.write(self.w, b"x")

    def hidraw_changed(self):
        try:
            return bool(os.read(self.r, 64))
        except BlockingIOError:
            return False

    def close(self):  # by the scan loop as it ends, then again by the test's cleanup
        if self.r is not None:
            os.close(self.r)
            os.close(self.w)
            self.r = self.w = None


class HotplugScanTests(unittest.TestCase):
    """The scan runs when a device comes or goes, not every SCAN_SECONDS."""

    def run_manager(self, monitor, flatpak=None, errors=None, open_monitor=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        m = manager.Manager(Config(os.path.join(tmp.name, "config.json")),
                            DeviceLock(APP, [os.path.join(tmp.name, "devices.lock")]))
        scans, published = [], []

        def scan_once():
            scans.append(time.monotonic())
            if errors:
                m._errors.update(errors)
        patches = [mock.patch.object(m, "scan_once", scan_once),
                   mock.patch.object(m, "_publish", lambda: published.append(len(scans))),
                   mock.patch.object(manager.hotplug, "open_monitor", open_monitor or (lambda: monitor)),
                   mock.patch.object(manager.audio, "FLATPAK_ID", flatpak),
                   mock.patch.object(manager, "SCAN_SECONDS", 0.02),
                   mock.patch.object(manager, "SETTLE_SECONDS", 0.02)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        m.start()
        self.addCleanup(lambda: (m.stop(), self.assertFalse(m._thread.is_alive())))
        return m, scans, published

    def test_scans_once_then_waits_for_a_device(self):
        monitor = FakeMonitor()
        self.addCleanup(monitor.close)
        _m, scans, _p = self.run_manager(monitor)
        time.sleep(0.2)
        self.assertEqual(len(scans), 1)  # at start; polling would have run ten
        plugged = time.monotonic()
        monitor.send()
        self.assertTrue(wait_until(lambda: len(scans) == 2))
        self.assertLess(scans[1] - plugged, 0.15)
        monitor.send()  # the other nodes of the same plug, kernel and udev events: one scan
        monitor.send()
        time.sleep(0.15)
        self.assertEqual(len(scans), 3)

    def test_polls_without_hotplug_events(self):
        _m, scans, _p = self.run_manager(None)
        self.assertTrue(wait_until(lambda: len(scans) >= 5, 1.0))

    def test_polls_in_the_flatpak(self):
        opened = mock.Mock(side_effect=AssertionError("opened"))  # would never get an event there
        _m, scans, _p = self.run_manager(None, flatpak="io.github.m_archand.HyperXLinux", open_monitor=opened)
        opened.assert_not_called()
        self.assertTrue(wait_until(lambda: len(scans) >= 5, 1.0))

    def test_an_open_that_failed_is_retried_soon(self):
        monitor = FakeMonitor()
        self.addCleanup(monitor.close)
        _m, scans, _p = self.run_manager(monitor, errors={"1-2": "no permission on /dev/hidraw5"})
        self.assertTrue(wait_until(lambda: len(scans) >= 3, 1.0))  # udev may still be setting permissions

    def test_changed_values_are_saved_for_diag_without_a_scan(self):
        monitor = FakeMonitor()
        self.addCleanup(monitor.close)
        m, scans, published = self.run_manager(monitor)
        self.assertTrue(wait_until(lambda: published == [1]))  # with the first scan
        m._emit(None, "battery", 80)
        self.assertTrue(wait_until(lambda: published == [1, 1]))
        self.assertEqual(len(scans), 1)

    def test_stop_wakes_a_waiting_scan_thread(self):
        monitor = FakeMonitor()
        self.addCleanup(monitor.close)
        m, _s, _p = self.run_manager(monitor)
        time.sleep(0.05)  # waiting, for up to FALLBACK_SCAN_SECONDS
        start = time.monotonic()
        m.stop()
        self.assertFalse(m._thread.is_alive())
        self.assertLess(time.monotonic() - start, 0.5)


if __name__ == "__main__":
    unittest.main()
