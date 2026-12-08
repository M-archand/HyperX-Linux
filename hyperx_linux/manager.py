"""Finds HyperX devices, opens a session per device and runs all device I/O off the UI thread.

Callbacks fire from worker threads; GUI code must hop to its main loop.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Callable

from . import audio, buttons
from .config import Config
from .controls import Control, Equalizer
from .drivers import Driver, Kind, Support, find_driver
from .hid import HidError, Node, NodeInfo, enumerate_nodes

log = logging.getLogger(__name__)

SCAN_SECONDS = 2.0
KEEPALIVE_RETRY_MAX = 2.0  # seconds between keep-alives while the device keeps refusing them
EXPECTED_ERRORS = (HidError, OSError, ValueError, KeyError, IndexError)  # the device or a value said no; else a bug


class Session:
    """One connected device: its driver, its node and a worker thread."""

    def __init__(self, manager: "Manager", info: NodeInfo, driver_cls: type[Driver]):
        self.manager = manager
        self.info = info
        self.key = info.usb_path or info.path
        self.error: str | None = None
        self._failing: dict[str, str] = {}  # repeating task (poll, keepalive) -> its error, reported once
        self._jobs: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"session-{info.path}", daemon=True)
        self._audio_restored = False
        self.audio: audio.AudioEngine | None = None  # spatial audio, software EQ, voice processing
        self.buttons: buttons.ButtonMapper | None = None  # other actions for the headset's buttons
        self.node = Node(info)
        driver = None
        try:
            self.driver = driver = driver_cls(self.node, self._on_driver_change)
            self.node.listeners.append(self.driver.handle_input)
            self.node.on_close = self._on_close
            self._online_seen = self.driver.online
            if self.driver.kind == Kind.HEADSET and audio.available():
                hardware_eq = any(isinstance(c, Equalizer) for c in self.driver.controls)
                self.audio = audio.AudioEngine(info.vid, info.pid, self.driver.name, self._on_driver_change,
                                               hardware_eq)
            if self.driver.kind == Kind.HEADSET:
                toggles = {"mic-mute": "mic_mute", "sidetone": "sidetone"}
                actions = tuple((v, label) for v, label in buttons.DEVICE_ACTIONS
                                if (v == "spatial" and self.audio) or (v in toggles and self.driver.has(toggles[v])
                                                                       and self.driver.control(toggles[v]).writable))
                self.buttons = buttons.ButtonMapper.for_node(info.path, self._on_driver_change, self._device_action,
                                                             actions)
        except BaseException:
            self._discard(driver)
            raise

    def _discard(self, driver: Driver | None) -> None:
        """Release what a constructor that failed half-way opened: the scan retries every SCAN_SECONDS,
        and each try would leak the nodes (a keyboard's driver opens a second one) and engines again."""
        for close in [e.stop for e in self._engines] + ([driver.close] if driver else []) + [self.node.close]:
            try:
                close()
            except Exception:
                log.exception("%s: cleanup after a failed start", self.info.path)

    # --------------------------------------------------------------- helpers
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

    @property
    def _engines(self) -> list:
        """What the app does on the computer for this device, besides talking to it."""
        return [e for e in (self.audio, self.buttons) if e is not None]

    @property
    def controls(self) -> tuple[Control, ...]:
        return self.driver.controls + tuple(c for e in self._engines for c in e.controls)

    @property
    def values(self) -> dict[str, object]:
        out = dict(self.driver.values)
        for e in self._engines:
            out.update(e.values)
        return out

    def _engine_for(self, control_id: str):
        return next((e for e in self._engines if e.handles(control_id)), None)

    def can_write(self, c: Control) -> bool:
        if self._engine_for(c.id):
            return c.writable  # made on this computer, the headset's protocol doesn't matter
        return self.writable and c.writable and (not c.experimental or bool(self.manager.config["allow_experimental"]))

    @property
    def closed(self) -> bool:
        return self.node.closed

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._jobs.put(None)
        self.node.close()
        self.driver.close()
        self._stop_audio()

    def submit(self, fn: Callable[[], None]) -> None:
        self._jobs.put(fn)

    # ----------------------------------------------------------------- worker
    def _run(self) -> None:
        self._safe(self._connect)
        last_ka = time.monotonic()
        next_poll = last_ka + self.driver.poll_seconds
        retry = None  # after a failed keep-alive (device busy, another tool on it): doubles each time, up to the max
        while not self._stop.is_set() and not self.node.closed:
            now = time.monotonic()
            if now >= next_poll:
                self._safe(self.driver.poll, "poll")
                next_poll = now + self.driver.poll_seconds
            # read each time: a driver can change it (a keyboard needs fewer frames for a still picture)
            ka = self.driver.keepalive_seconds
            if ka and now >= last_ka + (retry or ka):
                if not self.manager.paused and self.driver.online is not False:  # not while a wireless one is off
                    ok = self._safe(self.driver.keepalive, "keepalive")
                    retry = None if ok else min((retry or ka) * 2, max(ka, KEEPALIVE_RETRY_MAX))
                last_ka = now
                ka = self.driver.keepalive_seconds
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

    def _safe(self, fn: Callable[[], None], task: str | None = None) -> bool:
        """Run fn and report a failure as an "error" event. A repeating task (poll, keepalive) reports
        each error once, until that task succeeds or fails differently: no toast per keep-alive frame.
        A bug (any other exception) is reported too, with its type, so the worker keeps going."""
        try:
            fn()
        except Exception as e:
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

    def _connect(self) -> None:
        self.driver.refresh()
        if self.driver.online:
            self._reapply()
        if not self._audio_restored:  # the dongle's audio and buttons work with the headset off too
            self._audio_restored = True
            for engine in self._engines:
                self._safe(lambda e=engine: e.restore(self.manager.config.device(self.driver_id)))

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
        self.driver.close()
        self._stop_audio()
        self.manager._remove(self)

    def _stop_audio(self) -> None:
        for engine in self._engines:
            try:
                engine.stop()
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
        """Write a control. live=True: intermediate value while dragging (EQ)."""
        engine = self._engine_for(control_id)
        if engine:
            if self.control(control_id).persist:
                self.manager.config.set_device_value(self.driver_id, control_id, value)
            self.submit(lambda: engine.apply(control_id, value, live))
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
        if c.persist:
            self.manager.config.set_device_value(self.driver_id, control_id, value)
        live_fn = getattr(self.driver, "write_eq_live", None) if live else None
        self.submit(lambda: live_fn(value) if live_fn else self.driver.apply(control_id, value))

    def refresh(self) -> None:
        self.submit(self.driver.refresh)


class Manager:
    def __init__(self, config: Config | None = None):
        self.config = config or Config()
        self.sessions: dict[str, Session] = {}
        # changed by the scan thread under _lock; others read copies through the properties below
        self._unsupported: list[NodeInfo] = []  # HyperX devices without a driver
        self._errors: dict[str, str] = {}  # usb path -> open error (e.g. permissions)
        self._failed: dict[str, NodeInfo] = {}  # usb path -> the node that couldn't be opened
        self.scan_error: str | None = None  # why looking for devices failed (a bug, not a device problem)
        self.paused = False  # stop lighting keep-alives (system going to sleep)
        self.on_change: Callable[[Session | None, str, object], None] = lambda s, k, v: None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._scan_loop, name="hyperx-scan", daemon=True)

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

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            sessions = list(self.sessions.values())
        for s in sessions:
            s.stop()

    def scan_once(self) -> None:
        nodes = enumerate_nodes()
        groups: dict[str, list[NodeInfo]] = {}
        for n in nodes:
            groups.setdefault(n.usb_path or n.path, []).append(n)
        changed = False
        unsupported = []
        for key, group in groups.items():
            with self._lock:
                if key in self.sessions:
                    continue
            match = next(((n, d) for n in group for d in [find_driver(n)] if d), None)
            if match is None:
                unsupported.append(group[0])
                continue
            info, driver_cls = match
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
                self._errors.pop(key, None)
                self._failed.pop(key, None)
                self.sessions[key] = session
            log.info("connected %s (%s, %s) with %s [%s]", session.name, info.usb_id, info.path,
                     session.driver_id, session.support.value)
            session.start()
            changed = True
        with self._lock:
            gone = [k for k in self._errors if k not in groups]
            for k in gone:
                del self._errors[k]
                self._failed.pop(k, None)
            new_unsupported = [n.usb_id for n in unsupported] != [n.usb_id for n in self._unsupported]
            if new_unsupported:
                self._unsupported = unsupported
        changed = changed or bool(gone) or new_unsupported
        if changed:
            self.on_change(None, "devices", None)

    def _scan_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.scan_once()
                error = None
            except Exception as e:  # never let discovery die
                error = f"{type(e).__name__}: {e}"
                if error != self.scan_error:
                    log.exception("device scan failed")
            if error != self.scan_error:  # once per new error, and once when it's gone
                self.scan_error = error
                self.on_change(None, "scan_error", error)
            self._stop.wait(SCAN_SECONDS)

    def _remove(self, session: Session) -> None:
        with self._lock:
            if self.sessions.get(session.key) is session:
                del self.sessions[session.key]
                log.info("disconnected %s (%s)", session.name, session.info.path)
        self.on_change(None, "devices", None)

    def _emit(self, session: Session, key: str, value: object) -> None:
        self.on_change(session, key, value)

    def list(self) -> list[Session]:
        with self._lock:
            return sorted(self.sessions.values(), key=lambda s: (s.kind.value, s.name))
