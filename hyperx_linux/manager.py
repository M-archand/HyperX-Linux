"""Finds HyperX devices, opens a session per device and runs all device I/O off the UI thread.

Device and discover() are shared with the command line, so both open a device the same way.

Threads. The scan thread looks for devices and opens their sessions. Each session has a worker that does
all its device I/O (polls, keep-alives and the jobs given to Session.submit()) and a second worker for its
engines (audio graphs, button remaps). Each open node has a reader thread (hid.py) that runs the driver's
handle_input() and hands Node.request() its reply. The button mapper has a reader and an actions thread of
its own. The main loop and the quit thread call pause(), resume(), Session.set() and Session.stop(); a
command the app does for hyperx-linux (cli.remote) and a headset button's action also call Session.set(),
each on a thread of its own. What keeps them apart:

1. Device I/O happens on the session worker only: give it the work with Session.submit().
2. handle_input() does no device I/O and waits for nothing that a job holds across I/O, a sleep or a join:
   the reader is what delivers the reply, so the request would time out.
3. State that two threads share has a lock that covers memory reads and writes only (never a command, a
   sleep, a join, or a set_value() / notify callback), or is replaced whole by one thread and read once by
   the others. The comment at the attribute says which.
4. Callbacks fire on these threads; GUI code hops to its main loop with GLib.idle_add
   (hyperx_linux/gui/app.py).
"""
from __future__ import annotations

import errno
import logging
import os
import queue
import select
import threading
import time
from typing import Callable

from . import audio, buttons, hotplug, ipc
from .config import Config
from .controls import ButtonMap, Control, DeviceArt, Equalizer, KeyColors, KeyRemap, MacroList, Recorder
from .drivers import Driver, Kind, Support, find_driver, is_hyperx
from .hid import HidError, Node, NodeInfo, enumerate_nodes
from .lock import APP, Busy, DeviceLock

log = logging.getLogger(__name__)

SCAN_SECONDS = 2.0  # between scans without hotplug events, while an open fails, or a command has the devices
FALLBACK_SCAN_SECONDS = 60.0  # between scans with hotplug events: in case one was missed
SETTLE_SECONDS = 0.2  # after a hotplug event, for the others of the same plug (several nodes, kernel and udev)
STOP_SCAN_SECONDS = 5.0  # quitting waits this long for a scan in progress (a device being opened)
KEEPALIVE_RETRY_MAX = 2.0  # seconds between keep-alives while the device keeps refusing them
PAUSE_WAIT_SECONDS = 3.0  # how long pause() waits for the workers; logind's delay inhibitors get 5 s
EXPECTED_ERRORS = (HidError, OSError, ValueError, KeyError, IndexError)  # the device or a value said no; else a bug
# how I/O fails while a device is being unplugged (EPROTO: a USB transfer cut off half-way), before its
# reader notices and closes the node; a refusal is EPIPE (stall) or ETIMEDOUT, and is shown
UNPLUG_ERRNOS = (errno.EPROTO, errno.ENODEV, errno.EIO, errno.ESHUTDOWN)
UNPLUG_WAIT_SECONDS = 0.5  # how long a job that failed that way waits to see the node close
# what the user typed or set up (recorded keystrokes, macro text, remaps): kept out of the diag snapshot
PRIVATE_CONTROLS = (Recorder, MacroList, KeyRemap, KeyColors, ButtonMap)


def discover() -> tuple[dict[str, tuple[NodeInfo, type[Driver]]], list[NodeInfo]]:
    """Supported devices by USB path, with the node their driver uses, and HyperX devices without a
    driver (one node each; other HP devices share the vendor id and are left out)."""
    groups: dict[str, list[NodeInfo]] = {}
    for n in enumerate_nodes():
        groups.setdefault(n.usb_path or n.path, []).append(n)
    found, other = {}, []
    for key, group in groups.items():
        match = next(((n, d) for n in group for d in [find_driver(n)] if d), None)
        if match:
            found[key] = match
        elif is_hyperx(group[0]):
            other.append(group[0])
    return found, other


class Device:
    """An opened device: its node, its driver and what this computer does for it (audio engine,
    button mapper). Opening one doesn't read it: the caller does, with driver.refresh(). The button
    mapper only takes the device's buttons once restore() or apply() gives it a remapped one."""

    def __init__(self, info: NodeInfo, driver_cls: type[Driver],
                 notify: Callable[[str, object], None] = lambda key, value: None,
                 device_action: Callable[[str], None] = lambda name: None):
        self.info = info
        self.key = info.usb_path or info.path
        self.audio: audio.AudioEngine | None = None  # spatial audio, software EQ, voice processing
        self.buttons: buttons.ButtonMapper | None = None  # other actions for the headset's or mouse's buttons
        self.node = Node(info)
        driver = None
        try:
            self.driver = driver = driver_cls(self.node, notify)
            self.node.listeners.append(driver.handle_input)
            if driver.kind == Kind.HEADSET and audio.available():
                hardware_eq = any(isinstance(c, Equalizer) for c in driver.controls)
                self.audio = audio.AudioEngine(info.vid, info.pid, driver.name, notify, hardware_eq)
            if driver.kind == Kind.HEADSET:
                toggles = {"mic-mute": "mic_mute", "sidetone": "sidetone"}
                actions = tuple((v, label) for v, label in buttons.DEVICE_ACTIONS
                                if (v == "spatial" and self.audio) or (v in toggles and driver.has(toggles[v])
                                                                       and driver.control(toggles[v]).writable))
                self.buttons = buttons.ButtonMapper.for_node(info.path, notify, device_action, actions)
            elif driver.kind == Kind.MOUSE and driver.host_buttons:  # no device actions: those are headsets'
                self.buttons = buttons.ButtonMapper.for_node(info.path, notify, device_action, (), buttons.MOUSE)
        except BaseException:
            self._discard(driver)
            raise

    def _discard(self, driver: Driver | None) -> None:
        """Release what a constructor that failed half-way opened: the scan retries every SCAN_SECONDS,
        and each try would leak the nodes (a keyboard's driver opens a second one) and engines again."""
        for close in self._engine_closers() + ([driver.close] if driver else []) + [self.node.close]:
            try:
                close()
            except Exception:
                log.exception("%s: cleanup after a failed start", self.info.path)

    def close(self) -> None:
        """Close the node and the driver. The audio engine's graphs are separate processes and keep
        running: the app restores them when it starts, and stops them when the device goes."""
        self.node.close()
        self.driver.close()

    @property
    def name(self) -> str:
        return self.driver.name

    @property
    def driver_id(self) -> str:
        return self.driver.driver_id()

    @property
    def kind(self) -> Kind:
        return self.driver.kind

    @property
    def support(self) -> Support:
        return self.driver.support

    @property
    def art(self) -> DeviceArt | None:
        return self.driver.art

    @property
    def _engines(self) -> list:
        """What the app does on the computer for this device, besides talking to it."""
        return [e for e in (self.audio, self.buttons) if e is not None]

    def _engine_closers(self) -> list:
        """What ends each engine for good. The button mapper's close() also ends its worker thread and
        pipe: each reconnect makes a new mapper, so stop() alone would leak them."""
        return ([self.audio.stop] if self.audio else []) + ([self.buttons.close] if self.buttons else [])

    @property
    def controls(self) -> tuple[Control, ...]:
        return self.driver.controls + tuple(c for e in self._engines for c in e.controls)

    @property
    def values(self) -> dict[str, object]:
        out = dict(self.driver.values)
        for e in self._engines:
            out.update(e.values)
        return out

    def engine_for(self, control_id: str):
        """The audio engine or button mapper that does this control, if it isn't the driver's."""
        return next((e for e in self._engines if e.handles(control_id)), None)

    def load_engines(self, saved: dict) -> None:
        """Show what is saved for the engines, without starting them (the app does that)."""
        for e in self._engines:
            e.load_state(saved)


class Session(Device):
    """One connected device in the app: a Device plus a worker thread that does all its I/O."""

    def __init__(self, manager: "Manager", info: NodeInfo, driver_cls: type[Driver]):
        self.manager = manager
        self.error: str | None = None
        self._failing: dict[str, str] = {}  # repeating task (poll, keepalive) -> its error, reported once
        self._jobs: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"session-{info.path}", daemon=True)
        # the engines' work (audio graphs, button remaps) has its own worker: a PipeWire change can take
        # seconds, and the device's polls, keep-alives and writes don't wait for it (see _run_engines)
        self._engine_jobs: queue.Queue = queue.Queue()
        self._engine_thread = threading.Thread(target=self._run_engines, name=f"engines-{info.path}", daemon=True)
        self._audio_restored = False
        # engine work that may start processes (PipeWire graphs) and _stop_audio(): one at a time, so a
        # graph started while the session stops is stopped too, and none starts after
        self._engine_lock = threading.RLock()
        self._engines_stopped = False
        self.ready = threading.Event()  # the worker read the device for the first time, or failed to
        self._online_seen: bool | None = None
        super().__init__(info, driver_cls, self._on_driver_change, self._device_action)
        self.node.on_close = self._on_close
        self._online_seen = self.driver.online

    # --------------------------------------------------------------- helpers
    @property
    def variant(self) -> str:
        return self.driver.variant(self.info)

    @property
    def online(self) -> bool | None:
        """False while a wireless device is off or out of range, None until known."""
        return self.driver.online

    @property
    def preview(self) -> dict[str, tuple[int, int, int]] | None:
        """The colours a keyboard last sent, for the app to draw."""
        return getattr(self.driver, "preview", None)

    @property
    def writable(self) -> bool:
        return self.support != Support.EXPERIMENTAL or bool(self.manager.config["allow_experimental"])

    def can_write(self, c: Control) -> bool:
        if self.engine_for(c.id):
            return c.writable  # made on this computer, the headset's protocol doesn't matter
        return self.writable and c.writable and (not c.experimental or bool(self.manager.config["allow_experimental"]))

    @property
    def closed(self) -> bool:
        return self.node.closed

    def start(self) -> None:
        self._thread.start()
        if self._engines:
            self._engine_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._jobs.put(None)
        self._engine_jobs.put(None)
        self.close()
        self._stop_audio()

    def submit(self, fn: Callable[[], None]) -> None:
        self._jobs.put(fn)

    # ----------------------------------------------------------------- worker
    def _run(self) -> None:
        self._safe(self._connect)
        self.ready.set()
        last_ka = time.monotonic()
        next_poll = last_ka + self.driver.poll_seconds
        retry = None  # after a failed keep-alive (device busy, another tool on it): doubles each time, up to the max
        while not self._stop.is_set() and not self.node.closed:
            now = time.monotonic()
            if now >= next_poll:
                self._safe(self.driver.poll, "poll")
                next_poll = now + self.driver.poll_seconds
            # read each time: a driver can change it (a keyboard needs fewer frames for a still picture)
            ka = self._keepalive_seconds()
            if ka and now >= last_ka + (retry or ka):
                if self.driver.online is not False:  # not while a wireless one is off
                    ok = self._safe(self.driver.keepalive, "keepalive")
                    retry = None if ok else min((retry or ka) * 2, max(ka, KEEPALIVE_RETRY_MAX))
                last_ka = now
                ka = self._keepalive_seconds()
            next_ka = last_ka + (retry or ka) if ka else next_poll
            # sleep until the next poll or keep-alive; a job, stop() or an unplug (_on_close) wakes it earlier
            wait = min(next_poll, next_ka) - time.monotonic()
            try:
                job = self._jobs.get(timeout=max(wait, 0))
            except queue.Empty:
                continue
            if job is None:
                break
            self._safe(job)

    def _keepalive_seconds(self) -> float | None:
        """How often the driver's keepalive() is due. None while it has nothing to send (no colour picked)
        or the manager is paused (sleep, a locked session): the worker then sleeps until its next poll or
        job. A job is also what ends that: an apply() that picks a colour, or resume()."""
        if self.manager.paused or not self.driver.streaming:
            return None
        return self.driver.keepalive_seconds

    def _safe(self, fn: Callable[[], None], task: str | None = None) -> bool:
        """Run fn and report a failure as an "error" event. A repeating task (poll, keepalive) reports
        each error once, until that task succeeds or fails differently: no toast per keep-alive frame.
        A bug (any other exception) is reported too, with its type, so the worker keeps going."""
        try:
            fn()
        except Exception as e:
            if self._unplugged(e):
                log.info("%s: %s (unplugged)", self.name, e)
                return False
            expected = isinstance(e, EXPECTED_ERRORS)
            self.error = str(e) if expected else f"{type(e).__name__}: {e}"
            if task is None or self._failing.get(task) != self.error:
                if expected:
                    log.warning("%s: %s", self.name, self.error)
                else:
                    log.exception("%s: %s failed", self.name, task or "job")
                self.manager._emit(self, "error", self.error)
            if task is not None:
                self._failing[task] = self.error
            return False
        if task is not None:
            self._failing.pop(task, None)
        if self.error:
            self.error = None
            self.manager._emit(self, "error", None)
        return True

    def _unplugged(self, e: Exception) -> bool:
        """The device went away under this job: no error to show, it is about to leave the window.
        Its I/O failed the way unplugging makes it fail, and the node closes (the reader saw the unplug)
        within UNPLUG_WAIT_SECONDS; a node that stays open was a real error."""
        cause = e.__cause__
        if not isinstance(e, HidError):
            return False
        if not self.node.closed and not (isinstance(cause, OSError) and cause.errno in UNPLUG_ERRNOS):
            return False
        deadline = time.monotonic() + UNPLUG_WAIT_SECONDS
        while not self.node.closed:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        return True

    def _connect(self) -> None:
        self.driver.refresh()
        if self.driver.online:
            self._reapply()
        if not self._audio_restored:  # the dongle's audio and buttons work with the headset off too
            self._audio_restored = True
            saved = self.manager.config.device(self.driver_id)
            for engine in self._engines:
                self._submit_engine(lambda e=engine: e.restore(saved))

    def _reapply(self) -> None:
        """Controls the device can't report (e.g. EQ) are restored from the config."""
        if not self.writable:
            return
        saved = self.manager.config.device(self.driver_id)
        self.driver.restore({c.id: saved[c.id] for c in self.driver.controls if c.persist and c.id in saved})

    def _on_driver_change(self, key: str, value: object) -> None:
        if key == "online":
            if value and self._online_seen is False:
                self.submit(self._connect)  # headset came back: re-read and restore
            self._online_seen = value
        self.manager._emit(self, key, value)

    def _on_close(self) -> None:
        self._jobs.put(None)  # wake the worker so it exits now, not at its next poll
        self._engine_jobs.put(None)
        self.driver.close()
        self._stop_audio()
        self.manager._remove(self)

    def _submit_engine(self, fn: Callable[[], None]) -> None:
        self._engine_jobs.put(lambda: self._engine_job(fn))

    def _run_engines(self) -> None:
        """The engines' worker, in the order submitted: a restore when the device connects, then changes."""
        while True:
            job = self._engine_jobs.get()
            if job is None:
                return
            self._safe(job)

    def _engine_job(self, fn: Callable[[], None]) -> None:
        """Run engine work, unless the engines are stopped: what it would start would outlive the session."""
        with self._engine_lock:
            if not self._engines_stopped:
                fn()

    def _stop_audio(self) -> None:
        """Stop the engines for good. Waits for engine work in progress (_engine_job), whose processes
        it then stops too."""
        with self._engine_lock:
            if self._engines_stopped:
                return
            self._engines_stopped = True
            for close in self._engine_closers():
                try:
                    close()
                except (OSError, ValueError):
                    pass

    def _device_action(self, name: str) -> None:
        """A headset button set to toggle something."""
        if name == "spatial" and self.audio:
            self.set("spatial", not self.audio.values.get("spatial"))
        else:
            cid = {"mic-mute": "mic_mute", "sidetone": "sidetone"}[name]
            self.set(cid, not self.driver.values.get(cid))

    # ------------------------------------------------------------------ API
    def control(self, control_id: str) -> Control:
        return next(c for c in self.controls if c.id == control_id)

    def set(self, control_id: str, value: object, live: bool = False) -> None:
        """Write a control, and save it once written (_write). live=True: a value while dragging (EQ),
        saved too, as the drag's last one is the one that stays."""
        engine = self.engine_for(control_id)
        if engine:
            c = self.control(control_id)
            self._submit_engine(lambda: self._write(c, value, lambda: engine.apply(control_id, value, live)))
            return
        if not self.writable:
            self.manager._emit(self, "error", "experimental driver: enable experimental drivers to change settings")
            return
        c = self.control(control_id)
        if not c.writable:
            return
        if not self.can_write(c):
            self.manager._emit(self, "error", f"{c.title}: not confirmed on this model yet; enable experimental "
                                              "drivers to use it")
            return
        live_fn = getattr(self.driver, "write_eq_live", None) if live else None
        self.submit(lambda: self._write(c, value, (lambda: live_fn(value)) if live_fn
                                        else (lambda: self.driver.apply(control_id, value)), device=True))

    def _write(self, c: Control, value: object, write: Callable[[], None], device: bool = False) -> None:
        """Run a control's write, then save the value if the control persists: only once the device or
        engine took it, so a refused value isn't kept and refused again at every reconnect. A wireless
        device that is off gets the value when it comes back (_connect applies what is saved), so a
        write to it is saved even though it failed; the error is still shown."""
        try:
            write()
        except EXPECTED_ERRORS:
            if c.persist and device and self.driver.online is False:
                self.manager.config.set_device_value(self.driver_id, c.id, value)
            raise
        if c.persist:
            self.manager.config.set_device_value(self.driver_id, c.id, value)

    def set_and_wait(self, control_id: str, value: object) -> None:
        """set() for a hyperx-linux command the app does (cli.remote): returns once the worker wrote
        the value, and raises what the device or engine refused it with, which the window shows too.
        The caller checks that the control may be written (can_write)."""
        c = self.control(control_id)
        engine = self.engine_for(control_id)
        result: queue.Queue = queue.Queue()

        def job() -> None:
            try:
                self._write(c, value, lambda: (engine or self.driver).apply(control_id, value), device=not engine)
            except Exception as e:
                result.put(e)
                raise
            result.put(None)
        (self._submit_engine if engine else self.submit)(job)
        while True:
            try:
                error = result.get(timeout=0.2)
                break
            except queue.Empty:
                if self.closed or self._stop.is_set():  # unplugged, or the app quits: the job may never run
                    raise HidError(f"{self.name} was disconnected") from None
        if error:
            raise error

    def refresh(self) -> None:
        self.submit(self.driver.refresh)


class Manager:
    def __init__(self, config: Config | None = None, device_lock: DeviceLock | None = None,
                 commands: Callable[["Manager", dict, ipc.Connection], int] | None = None):
        self.config = config or Config()
        # held while the app runs: a hyperx-linux command started meanwhile opens nothing, and one
        # already running makes the scan wait (busy says which) instead of sharing the devices with it
        self.device_lock = device_lock or DeviceLock(APP)
        self.busy: Busy | None = None
        # what does a hyperx-linux status, get, set or listen started meanwhile (cli.remote, which the
        # app passes: cli imports this module); without it such a command says to quit the app
        self.commands = commands
        self._server: ipc.Server | None = None  # takes those commands while the devices are held
        self._watchers: tuple[Callable[[Session, str, object], None], ...] = ()  # see watch()
        self._published: dict | None = None  # the last snapshot written for diag
        self.sessions: dict[str, Session] = {}
        # changed by the scan thread under _lock; others read copies through the properties below
        self._unsupported: list[NodeInfo] = []  # HyperX devices without a driver
        self._errors: dict[str, str] = {}  # usb path -> open error (e.g. permissions)
        self._failed: dict[str, NodeInfo] = {}  # usb path -> the node that couldn't be opened
        self.scan_error: str | None = None  # why looking for devices failed (a bug, not a device problem)
        # why the lighting keep-alives are stopped: "sleep", "lock" (see pause()). Read and changed under
        # _pause_lock: the session workers read paused while pause() and resume() run on other threads
        self._pauses: set[str] = set()
        self._pause_lock = threading.Lock()
        self.on_change: Callable[[Session | None, str, object], None] = lambda s, k, v: None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._scan_loop, name="hyperx-scan", daemon=True)
        # wakes the scan thread (see _wake); written and closed under _wake_lock, so a write never goes to
        # an fd number that was closed and handed to something else
        self._wake_lock = threading.Lock()
        self._wake_w: int | None = None
        self._publish_due = False  # a session's values changed: the scan thread saves them for diag

    @property
    def unsupported(self) -> list[NodeInfo]:
        with self._lock:
            return list(self._unsupported)

    @property
    def errors(self) -> dict[str, str]:
        with self._lock:
            return dict(self._errors)

    @property
    def failed(self) -> dict[str, NodeInfo]:
        with self._lock:
            return dict(self._failed)

    @property
    def paused(self) -> bool:
        """The lighting keep-alives are stopped: the system is going to sleep, or the session is locked.
        True while a reason to pause is left."""
        with self._pause_lock:
            return bool(self._pauses)

    def start(self) -> None:
        self._thread.start()

    def pause(self, timeout: float | None = PAUSE_WAIT_SECONDS, reason: str = "sleep") -> bool:
        """Stop the keep-alives (lighting frames): "sleep" before the system sleeps, "lock" while the
        session is locked (the devices show their own lighting meanwhile). With a timeout, then
        wait_idle(timeout). Safe from any thread; on the main loop give it no timeout, as wait_idle()
        blocks."""
        with self._pause_lock:
            self._pauses.add(reason)
        return True if timeout is None else self.wait_idle(timeout)

    def wait_idle(self, timeout: float = PAUSE_WAIT_SECONDS) -> bool:
        """After pause(): returns once no worker is in the middle of a keep-alive, or False after timeout
        (a long job, e.g. saving lighting, holds one). Blocks: not on the main loop."""
        deadline = time.monotonic() + timeout
        barriers = []
        for s in self.list():
            if not s.closed:
                done = threading.Event()
                s.submit(done.set)  # runs after the job or keep-alive in progress; the next one sees paused
                barriers.append((s, done))
        busy = [s.name for s, done in barriers if not done.wait(max(0.0, deadline - time.monotonic()))]
        if busy:
            log.warning("still busy when the system went to sleep: %s", ", ".join(busy))
        return not busy

    def resume(self, reason: str = "sleep") -> None:
        """End a pause(reason). Once no reason is left, the workers send their lighting again at once.
        Safe from any thread."""
        with self._pause_lock:
            self._pauses.discard(reason)
            still = bool(self._pauses)
        if still:
            return
        for s in self.list():
            if not s.closed:
                s.submit(lambda: None)  # wakes a worker that sleeps until its next poll (see _keepalive_seconds)

    def stop(self) -> None:
        self._stop.set()
        self._wake()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(STOP_SCAN_SECONDS)  # a scan in progress adds no session now (scan_once)
        if self._server:
            self._server.close()  # commands in progress end there; one waiting for a write, as its session stops
        with self._lock:
            sessions = list(self.sessions.values())
        for s in sessions:
            s.stop()
        self.device_lock.release()

    def scan_once(self) -> None:
        found, unsupported = discover()
        changed = False
        for key, (info, driver_cls) in found.items():
            if self._stop.is_set():
                return  # quitting: open nothing more
            with self._lock:
                if key in self.sessions:
                    continue
            try:
                session = Session(self, info, driver_cls)
            except Exception as e:  # one broken device must not keep the others from connecting
                error = str(e) if isinstance(e, HidError) else f"{type(e).__name__}: {e}"
                with self._lock:
                    self._failed[key] = info
                    new = self._errors.get(key) != error
                    self._errors[key] = error
                if new:  # once per new error: the scan retries every SCAN_SECONDS
                    if isinstance(e, HidError):
                        log.warning("%s: %s", info.usb_id, e)
                    else:
                        log.exception("%s: starting %s failed", info.usb_id, driver_cls.__name__)
                    changed = True
                continue
            with self._lock:
                # checked and started under the lock stop() takes for its list of sessions: a session
                # is either on that list, or never runs (its worker would start PipeWire graphs)
                stopping = self._stop.is_set()
                if not stopping:
                    self._errors.pop(key, None)
                    self._failed.pop(key, None)
                    self.sessions[key] = session
                    session.start()
            if stopping:
                session.stop()
                return
            log.info("connected %s (%s, %s) with %s [%s]", session.name, info.usb_id, info.path,
                     session.driver_id, session.support.value)
            changed = True
        with self._lock:
            gone = [k for k in self._errors if k not in found]
            for k in gone:
                del self._errors[k]
                self._failed.pop(k, None)
            new_unsupported = [n.usb_id for n in unsupported] != [n.usb_id for n in self._unsupported]
            if new_unsupported:
                self._unsupported = unsupported
        changed = changed or bool(gone) or new_unsupported
        if changed:
            self.on_change(None, "devices", None)

    def _claim(self) -> bool:
        """Hold the devices, and from then on do the hyperx-linux commands that find them held. While
        a command has them, say so once and wait; a listen gives them up when it sees that (want())."""
        try:
            self.device_lock.acquire()
            busy = None
        except Busy as e:
            busy = e
            self.device_lock.want(e)
        if busy is None and self.commands and self._server is None and not self._stop.is_set():
            self._server = ipc.Server(self.device_lock.folders,
                                      lambda request, connection: self.commands(self, request, connection))
        if str(busy or "") != str(self.busy or ""):  # once when it starts, once when it's over
            self.busy = busy
            if busy:
                log.info("devices in use by %s: waiting for it to end", busy)
            self.on_change(None, "busy", busy)
        return busy is None

    def _scan_loop(self) -> None:
        """Look for devices when a hidraw node comes, goes or changes (hotplug), and every
        FALLBACK_SCAN_SECONDS in case an event was missed. Every SCAN_SECONDS instead without hotplug
        events (the Flatpak has its own network namespace, which the kernel and udev don't send them to),
        while an open fails (udev may still be setting the permissions), after a failed scan, or while a
        command has the devices. Between scans the thread sleeps, also saving the snapshot for diag
        when a session's values change."""
        monitor = None if audio.FLATPAK_ID else hotplug.open_monitor()
        wake_r, wake_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        with self._wake_lock:
            self._wake_w = wake_w
        watched = [wake_r] + ([monitor] if monitor else [])
        due = time.monotonic()
        try:
            while not self._stop.is_set():
                if time.monotonic() >= due:
                    due = time.monotonic() + self._scan_step(polling=monitor is None)
                elif self._publish_due:
                    self._publish_due = False
                    self._publish()
                ready, _w, _x = select.select(watched, [], [], max(0.0, due - time.monotonic()))
                if wake_r in ready:
                    try:
                        while os.read(wake_r, 64):
                            pass
                    except BlockingIOError:  # emptied
                        pass
                if monitor in ready and monitor.hidraw_changed():
                    due = min(due, time.monotonic() + SETTLE_SECONDS)
        finally:
            with self._wake_lock:
                self._wake_w = None
                os.close(wake_w)
            os.close(wake_r)
            if monitor:
                monitor.close()

    def _scan_step(self, polling: bool) -> float:
        """One scan, unless a command has the devices; returns the seconds until the next."""
        if not self._claim():
            return SCAN_SECONDS
        try:
            self._publish_due = False  # saved below with the new devices
            self.scan_once()
            self._publish()
            error = None
        except Exception as e:  # never let discovery die
            error = f"{type(e).__name__}: {e}"
            if error != self.scan_error:
                log.exception("device scan failed")
        if error != self.scan_error:  # once per new error, and once when it's gone
            self.scan_error = error
            self.on_change(None, "scan_error", error)
        with self._lock:
            failed = bool(self._errors)
        return SCAN_SECONDS if polling or failed or error else FALLBACK_SCAN_SECONDS

    def _wake(self) -> None:
        """Make the scan thread look at _stop and _publish_due now."""
        with self._wake_lock:
            if self._wake_w is not None:
                try:
                    os.write(self._wake_w, b"x")
                except BlockingIOError:  # full: it will wake anyway
                    pass

    def _changed(self) -> None:
        """A session's values changed or it went: the scan thread saves the snapshot for diag."""
        self._publish_due = True
        self._wake()

    def _publish(self) -> None:
        """Save what the sessions read from their devices for `hyperx-linux diag`, which can't open
        them while the app runs. Only the driver's values, as diag would read them itself."""
        devices = {}
        for s in self.list():
            private = {c.id for c in s.driver.controls if isinstance(c, PRIVATE_CONTROLS)}
            devices[s.info.path] = {"online": s.online, "error": s.error,
                                    "values": {k: str(v) for k, v in dict(s.driver.values).items()
                                               if k not in private}}
        if devices == self._published:
            return
        try:
            self.device_lock.write_snapshot({"time": time.time(), "devices": devices})
        except OSError as e:
            log.warning("can't save the device snapshot for diag: %s", e)
        self._published = devices  # tried: not again every scan, only when something changes

    def _remove(self, session: Session) -> None:
        with self._lock:
            if self.sessions.get(session.key) is session:
                del self.sessions[session.key]
                log.info("disconnected %s (%s)", session.name, session.info.path)
        self._changed()
        self.on_change(None, "devices", None)

    def _emit(self, session: Session, key: str, value: object) -> None:
        self._changed()
        self.on_change(session, key, value)
        for fn in self._watchers:
            fn(session, key, value)

    def watch(self, fn: Callable[[Session, str, object], None]) -> Callable[[], None]:
        """Also tell fn what on_change is told about the sessions, on their threads, until the function
        returned is called: a `hyperx-linux listen` through the app."""
        def unwatch() -> None:
            with self._lock:
                self._watchers = tuple(w for w in self._watchers if w is not fn)
        with self._lock:
            self._watchers += (fn,)
        return unwatch

    def list(self) -> list[Session]:
        with self._lock:
            return sorted(self.sessions.values(), key=lambda s: (s.kind.value, s.name))
