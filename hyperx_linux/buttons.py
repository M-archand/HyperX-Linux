"""Other actions for device buttons, done on this computer. Nothing is written to the device.

Headsets: the multi-function button (play/pause, next and previous, by number of presses), volume and
mute. NGENUITY only offers this for the Cloud Alpha 2's DAC keys, and there too it happens on the PC
(macros, text, launching programs); the headsets just send media keys.

Mice whose driver sets `host_buttons` (the D-series: Pulsefire Dart, Pulsefire Haste Wireless): right,
middle, back and forward. NGENUITY 3 has no key configuration for them and their own remap and macro
commands (D4, D5/D6) are unconfirmed, so this happens on the computer too. Left click is never offered
(it is how the user gets back out), and the DPI button is the firmware's: it is not an input event.

The app takes the device's input node exclusively (EVIOCGRAB) while a button is remapped: a remapped
button runs its action, the rest is passed on through a virtual device (uinput), so volume keeps
working and the mouse keeps moving. A mouse's events are passed on as they come (motion, wheels, other
buttons and the frame ends), one write per read, so the kernel's frames stay as they were. A read of only
motion, wheels and frame ends (most of them) is passed on whole, without looking at each event in Python.

The input device is found through sysfs, which anyone can read; reading its events needs the udev
rule from `hyperx-linux udev-rules`.
"""
from __future__ import annotations

import fcntl
import glob
import logging
import os
import queue
import select
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable

from . import audio, keymap, uinput
from . import controls as C

log = logging.getLogger(__name__)

EVIOCGRAB = 0x40044590
KEY_BYTES = 96  # (KEY_MAX + 1) / 8
EVIOCGKEY = 0x80004518 | KEY_BYTES << 16  # _IOR('E', 0x18, KEY_BYTES): the keys and buttons held now
EV_KEY = 0x01
FORWARD = (uinput.EV_SYN, EV_KEY, uinput.EV_REL)  # what a mouse's events are passed on as (not EV_MSC)
MOTION_TYPES = bytes((uinput.EV_SYN, uinput.EV_REL))  # a read of only these passes on whole (_motion_only)
# where the low byte of an input_event's type and of its code is: native unsigned shorts after the timeval
TYPE_BYTE = struct.calcsize("ll") + (sys.byteorder == "big")
CODE_BYTE = TYPE_BYTE + 2
SWITCH_SECONDS = 0.001  # the interpreter's thread switch interval while a mouse is taken (Python's: 0.005)
RELEASE_WAIT_SECONDS = 2.0  # before taking a mouse, how long to wait at most for its buttons to be up
REPEAT_GAP_MS = keymap.DEFAULT_GAP_MS  # between two runs of a macro that repeats (toggle, hold)
# Linux key code -> (button id, label); the codes hid-input.c gives the consumer usages headsets send
BUTTONS = {
    164: ("play_pause", "Multi-function button: play/pause"),
    163: ("next", "Multi-function button: next track"),
    165: ("previous", "Multi-function button: previous track"),
    115: ("volume_up", "Volume up"),
    114: ("volume_down", "Volume down"),
    113: ("mute", "Mute"),
}
# Linux key code -> (button id, label) for mice: BTN_RIGHT, BTN_MIDDLE, BTN_SIDE, BTN_EXTRA. Never BTN_LEFT
# (NGENUITY doesn't offer it either). The ids are keymap.MOUSE_BUTTONS names; the labels say where the
# button is and its usual number, since "back" and "forward" don't say which side button is which.
MOUSE_BUTTONS = {
    0x111: ("right", "Right click (mouse 2)"),
    0x112: ("middle", "Wheel click (mouse 3)"),
    0x113: ("back", "Rear side button (mouse 4, back)"),
    0x114: ("forward", "Front side button (mouse 5, forward)"),
}
DEVICE_ACTIONS = (("mic-mute", "Mute or unmute the microphone"), ("sidetone", "Microphone monitoring on/off"),
                  ("spatial", "Spatial audio on/off"))
# how the error starts when the input device can't be opened: the window then shows how to fix the rules
NO_INPUT_PERMISSION = "no permission to read the device's buttons"
_switch_lock = threading.Lock()  # _quick_switch(): how many mappers hold a mouse, and the interval before
_switch_users = 0
_switch_saved = sys.getswitchinterval()


def _bits(capabilities: str) -> int:
    """A sysfs capabilities bitmap (hex words, most significant first) as one number."""
    bits = 0
    for word in capabilities.split():
        bits = bits << 64 | int(word, 16)
    return bits


def media_keys(capabilities: str) -> set[int]:
    """The BUTTONS among the keys of a sysfs capabilities/key bitmap (hex words, most significant first)."""
    bits = _bits(capabilities)
    return {code for code in BUTTONS if bits >> code & 1}


def mouse_buttons(keys: str, rel: str) -> set[int]:
    """The MOUSE_BUTTONS of an input device, from its capabilities/key and capabilities/rel bitmaps, if
    it is the pointer (left button and X motion); none for a receiver's keyboard and consumer nodes."""
    key_bits, rel_bits = _bits(keys), _bits(rel)
    if not (key_bits >> uinput.BTN_LEFT & 1 and rel_bits >> uinput.REL_X & 1):
        return set()
    return {code for code in MOUSE_BUTTONS if key_bits >> code & 1}


def _capabilities(device: str, name: str) -> str:
    with open(f"{device}/capabilities/{name}") as f:
        return f.read()


def headset_node(device: str) -> set[int]:
    """The BUTTONS an input device (its sysfs directory) has: its media keys."""
    return media_keys(_capabilities(device, "key"))


def mouse_node(device: str) -> set[int]:
    """The MOUSE_BUTTONS an input device (its sysfs directory) has, if it is the mouse's pointer."""
    return mouse_buttons(_capabilities(device, "key"), _capabilities(device, "rel"))


def find_input(hidraw_path: str, buttons_of: Callable[[str], set[int]] = headset_node,
               sysfs: str = "/sys") -> tuple[str | None, set[int]]:
    """The event node of the same USB device with the most buttons (by `buttons_of`), and those buttons."""
    try:
        hid = os.path.realpath(f"{sysfs}/class/hidraw/{os.path.basename(hidraw_path)}/device")
    except OSError:
        return None, set()
    parts = hid.split("/")
    usb = next(("/".join(parts[:i]) for i in range(len(parts) - 1, 0, -1) if ":" in parts[i]
                and "." in parts[i].split(":")[-1] and "-" in parts[i]), None)  # 1-3:1.3 -> its parent 1-3
    if usb is None:
        return None, set()
    best, best_keys = None, set()
    for event in sorted(glob.glob(f"{sysfs}/class/input/event*")):
        device = os.path.realpath(f"{event}/device")
        if not device.startswith(usb + "/"):
            continue
        try:
            keys = buttons_of(device)
        except (OSError, ValueError):
            continue
        if len(keys) > len(best_keys):
            best, best_keys = f"/dev/input/{os.path.basename(event)}", keys
    return best, best_keys


@dataclass(frozen=True)
class Profile:
    """What a mapper takes over on one kind of device."""
    buttons: dict[int, tuple[str, str]]  # Linux key code -> (button id, label), in the order shown
    node: Callable[[str], set[int]]  # an input device's sysfs directory -> its buttons; the most wins
    title: str  # of the ButtonMap control
    last_hint: str  # subtitle of "Last button pressed"
    device_actions: tuple[tuple[str, str], ...] = ()  # done on the device itself (DEVICE_ACTIONS), if any
    raw: bool = False  # pass every event on as it came (a mouse: motion, frames); False: keys only, one by one
    macro_modes: bool = False  # play macros in their MACRO_MODES mode; False: once, whatever the mode


HEADSET = Profile(BUTTONS, headset_node, "Headset buttons",
                  "Press the multi-function button once, twice and three times to see what each sends",
                  DEVICE_ACTIONS)
MOUSE = Profile(MOUSE_BUTTONS, mouse_node, "Mouse buttons", "Press a button to see which one it is",
                raw=True, macro_modes=True)


def button_control(keys: set[int], device_actions, profile: Profile = HEADSET) -> C.ButtonMap:
    return C.ButtonMap("buttons", profile.title, C.Group.BUTTONS,
                       "Done by the app while it runs; “Original” keeps what the button does",
                       buttons=tuple(profile.buttons[k] for k in sorted(keys, key=list(profile.buttons).index)),
                       device_actions=device_actions)


def last_control(profile: Profile) -> C.Info:
    return C.Info("last_button", "Last button pressed", C.Group.BUTTONS, profile.last_hint)


MACROS = C.MacroList("button_macros", "Macros for the buttons", C.Group.BUTTONS,
                     "Give one to a button above to play it")
LAST = last_control(HEADSET)


def run_on_host(cmd: str) -> None:
    """A "run:" action: the user's shell command, detached from the app. From the Flatpak it runs on the
    host (flatpak-spawn --host), where the tools people bind to buttons (playerctl, notify-send, their
    own scripts) are."""
    subprocess.Popen(audio.host(["sh", "-c", cmd]), stdin=subprocess.DEVNULL, start_new_session=True)


class ButtonMapper:
    def __init__(self, event_path: str, keys: set[int], notify: Callable[[str, object], None],
                 device_action: Callable[[str], None], device_actions=DEVICE_ACTIONS, run_command=None,
                 profile: Profile = HEADSET):
        self.event_path = event_path
        self.keys = keys
        self.profile = profile
        self._notify = notify
        self._device_action = device_action
        self._run_command = run_command or run_on_host
        self.controls = (button_control(keys, device_actions, profile), MACROS,
                         LAST if profile is HEADSET else last_control(profile))
        self.values: dict[str, object] = {}
        self.remap: dict[str, str] = {}
        self.macros: dict[str, dict] = {}
        self._fd: int | None = None
        self._grabbed = False
        self._virtual: uinput.VirtualInput | None = None
        self._stop_r, self._stop_w = os.pipe()
        self._thread: threading.Thread | None = None
        self._jobs: queue.Queue = queue.Queue()
        self._repeats: dict[int, threading.Event] = {}  # button code -> set to end its toggle/hold macro
        self._repeaters: list[threading.Thread] = []
        self._abort = threading.Event()  # set by stop(): macros that repeat end at once
        self._held: set[int] = set()  # raw: keys passed on as pressed
        self._dropped = False  # raw: the kernel dropped events, skip to the end of the frame
        self._quick = False  # raw: this mapper has the thread switch interval lowered (_quick_switch)
        self._closed = False
        # one at a time: _update() (the session worker), stop() and close() (that worker, the quit thread,
        # the hidraw reader on unplug) and the reader's _give_back(); reentrant, as close() stops
        self._lock = threading.RLock()
        self._worker = threading.Thread(target=self._run_jobs, name="button-actions", daemon=True)
        self._worker.start()

    @classmethod
    def for_node(cls, hidraw_path: str, notify, device_action, device_actions=DEVICE_ACTIONS,
                 profile: Profile = HEADSET):
        path, keys = find_input(hidraw_path, profile.node)
        return cls(path, keys, notify, device_action, device_actions, profile=profile) if path else None

    def handles(self, control_id: str) -> bool:
        return control_id in ("buttons", "button_macros", "last_button")

    def _set_value(self, control_id, value) -> None:
        if self.values.get(control_id, object()) != value:
            self.values[control_id] = value
            self._notify(control_id, value)

    # ------------------------------------------------------------- settings
    def load_state(self, saved: dict) -> None:
        self.remap = {k: v for k, v in dict(saved.get("buttons") or {}).items() if v not in ("", "default")}
        self.macros = {n: dict(m) for n, m in dict(saved.get("button_macros") or {}).items()}
        self._set_value("buttons", dict(self.remap))
        self._set_value("button_macros", {n: dict(m) for n, m in self.macros.items()})

    def restore(self, saved: dict) -> None:
        self.load_state(saved)
        self._update()

    def apply(self, control_id: str, value, live: bool = False) -> None:
        if control_id == "buttons":
            remap = {k: v for k, v in dict(value or {}).items() if v not in ("", "default")}
            self.check_actions(remap.values())
            self.remap = remap
            self._set_value("buttons", dict(remap))
        elif control_id == "button_macros":
            macros = {n: dict(m) for n, m in dict(value or {}).items()}
            for name, m in macros.items():
                keymap.parse_macro(m["steps"])
                if m.get("mode", "once") not in dict(C.MACRO_MODES):
                    raise ValueError(f"{name}: unknown mode {m['mode']!r}")
            self.macros = macros  # only once all are valid
            self._set_value("button_macros", {n: dict(m) for n, m in self.macros.items()})
        else:
            raise KeyError(control_id)
        self._end_repeats()  # a macro repeating under the old settings
        self._update()

    @staticmethod
    def check(action: str, device_actions=DEVICE_ACTIONS) -> None:
        """Raise ValueError for an action text that can't be performed. `device_actions`: the actions on
        the device itself that the buttons may have (all of DEVICE_ACTIONS on headsets, none on mice)."""
        if action.startswith("run:"):
            if not action[4:].strip():
                raise ValueError("give the command to run")
            return
        if action in dict(device_actions):
            return
        if action in dict(DEVICE_ACTIONS):
            raise ValueError(f"{action} is only for headsets")
        a = keymap.parse_action(action)
        if a.kind in ("fn", "fn-lock"):
            raise ValueError("Fn only exists on keyboards")

    def check_actions(self, actions) -> None:
        """check() each action for this mapper's device."""
        for action in actions:
            self.check(action, self.profile.device_actions)

    # -------------------------------------------------------------- reading
    def _update(self) -> None:
        """Hold the input device while a button is remapped; let it go otherwise."""
        with self._lock:
            want = bool(self.remap) and not self._closed
            if want and self._fd is None:
                self._open()
            elif not want and self._fd is not None:
                self.stop()

    def _open(self) -> None:
        try:
            self._fd = os.open(self.event_path, os.O_RDONLY | os.O_NONBLOCK)
        except PermissionError:
            raise ValueError(f"{NO_INPUT_PERMISSION}: the app's udev rules are missing or outdated") from None
        self._abort.clear()
        self._repeats.clear()
        self._held.clear()
        self._dropped = False
        if uinput.available():  # without a way to pass the other buttons on, don't take them away
            try:
                self._virtual = uinput.VirtualInput()
                if self.profile.raw:
                    self._wait_for_release()
                fcntl.ioctl(self._fd, EVIOCGRAB, 1)
                self._grabbed = True
                if self.profile.raw:
                    self._drain()
            except OSError:
                self._grabbed = False
        if self._grabbed and self.profile.raw:
            self._quick_switch(True)
        if not self._grabbed:
            self._notify("error", "the buttons' own function still happens too: /dev/uinput isn't available "
                                  "(update the permissions)")
        self._thread = threading.Thread(target=self._read, name="button-input", daemon=True)
        self._thread.start()

    def _keys_down(self) -> int:
        """The keys and buttons the device holds pressed now, as a bitmap (bit n = key code n)."""
        state = fcntl.ioctl(self._fd, EVIOCGKEY, bytes(KEY_BYTES))
        size = struct.calcsize("L")  # the kernel's unsigned long words, in native byte order
        bits = 0
        for i, word in enumerate(struct.unpack(f"{KEY_BYTES // size}L", state)):
            bits |= word << i * size * 8
        return bits

    def _wait_for_release(self) -> None:
        """Taking a mouse while a button is held (the click that picked the remap) would leave the button
        held for the desktop, as its release would only reach the app: wait for the buttons, briefly."""
        deadline = time.monotonic() + RELEASE_WAIT_SECONDS
        try:
            while self._keys_down() and time.monotonic() < deadline:
                time.sleep(0.02)
        except OSError:
            pass

    def _drain(self) -> None:
        """Drop the events read before the grab (VirtualInput waits a moment): the desktop had them too."""
        try:
            while os.read(self._fd, uinput.EVENT.size * 64):
                pass
        except OSError:  # BlockingIOError: nothing left
            pass

    def stop(self) -> None:
        with self._lock:
            if self._fd is None:
                return
            # taken first: a reader that ends meanwhile sees it isn't its to clean up (_give_back)
            thread, self._thread = self._thread, None
            self._end_repeats(abort=True)
            os.write(self._stop_w, b"x")
            if thread:
                thread.join(timeout=2)
            os.read(self._stop_r, 64)
            if self._grabbed:
                self._ungrab()
            os.close(self._fd)
            self._fd, self._grabbed = None, False
            if self._virtual:
                self._virtual.close()
                self._virtual = None

    def close(self) -> None:
        """stop() for good, when the session ends: also end the actions worker and close the stop pipe.
        stop() alone keeps them, because a remap later takes the buttons again."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.stop()
            self._jobs.put(None)  # the worker ends once the action in progress (if any) is done
            os.close(self._stop_r)
            os.close(self._stop_w)

    def _read(self) -> None:
        """The reader thread. If it ends for any reason but stop(), it gives the device back to the desktop:
        a grab with no one passing the input on leaves the mouse, or the volume keys, dead."""
        stopped = False
        try:
            stopped = self._read_events()
        except Exception as e:
            log.exception("%s: the button reader failed", self.event_path)
            self._notify("error", f"the buttons' own function happens too again and remaps stop: "
                                  f"the button reader failed ({e})")
        finally:
            if not stopped:
                self._give_back()

    def _read_events(self) -> bool:
        """Read and handle the events until stop() (True) or the device goes (False)."""
        size = uinput.EVENT.size
        while True:
            ready, _w, _x = select.select([self._fd, self._stop_r], [], [])
            if self._stop_r in ready:
                return True
            try:
                data = os.read(self._fd, size * 64)
            except BlockingIOError:
                continue
            except OSError:
                return False  # unplugged
            if not data:
                return False
            if self.profile.raw:
                self.on_events(data)
                continue
            for i in range(0, len(data) - size + 1, size):
                _s, _us, type_, code, value = uinput.EVENT.unpack_from(data, i)
                if type_ == EV_KEY:
                    self.on_key(code, value)

    def on_key(self, code: int, value: int) -> None:
        """value 1 press, 0 release, 2 repeat."""
        if not self._take(code, value) and self._grabbed and self._virtual:  # not remapped: pass it on unchanged
            self._virtual.key(code, value != 0)

    def on_events(self, data: bytes) -> None:
        """Raw (mice): the input_event structs of one read, in order. A remapped button's events run its
        action instead; the rest is passed on unchanged in one write, SYN_REPORTs included and none added."""
        out = data if self._motion_only(data) else self._filter(data)
        if out and self._grabbed and self._virtual:
            try:
                self._virtual.forward(out)
            except OSError as e:
                self._let_go(e)

    def _motion_only(self, data: bytes) -> bool:
        """True for a read of only motion, wheels and frame ends: most of what a mouse sends, up to thousands
        of events a second, which then passes on whole without unpacking each event. Checked with slices,
        which run in C, on the low byte of every event's type and code: any other type (a button, EV_MSC)
        or a code 3 (SYN_DROPPED, or a rare REL_RX) goes through _filter()."""
        size = uinput.EVENT.size
        if self._dropped or len(data) % size:
            return False
        return (not data[TYPE_BYTE::size].translate(None, MOTION_TYPES)
                and uinput.SYN_DROPPED not in data[CODE_BYTE::size])

    def _filter(self, data: bytes) -> bytes:
        """on_events(), one event at a time: what of `data` is passed on, after the remapped buttons and
        the lost frames are taken out and the releases lost with them are added."""
        size = uinput.EVENT.size
        out = []
        for i in range(0, len(data) - size + 1, size):
            _s, _us, type_, code, value = uinput.EVENT.unpack_from(data, i)
            if self._dropped:  # the kernel lost events: skip to the end of that frame, then catch up
                if type_ == uinput.EV_SYN and code == uinput.SYN_REPORT:
                    self._dropped = False
                    out += self._resync()
                continue
            if type_ == uinput.EV_SYN and code == uinput.SYN_DROPPED:
                self._dropped = True
                continue
            if type_ == EV_KEY:
                if self._take(code, value):
                    continue
                if value:
                    self._held.add(code)
                else:
                    self._held.discard(code)
            elif type_ not in FORWARD:
                continue
            out.append(data[i:i + size])
        return b"".join(out)

    def _resync(self) -> list[bytes]:
        """After SYN_DROPPED a release may be lost: release what the device no longer holds, among the
        buttons passed on (or the desktop keeps them held) and the remapped ones (hold macros)."""
        try:
            down = self._keys_down()
        except OSError:
            return []
        for code in self.profile.buttons:
            if not down >> code & 1:
                self._take(code, 0)
        up = sorted(code for code in self._held if not down >> code & 1)
        self._held.difference_update(up)
        out = [uinput.EVENT.pack(0, 0, EV_KEY, code, 0) for code in up]
        return out + [uinput.EVENT.pack(0, 0, uinput.EV_SYN, uinput.SYN_REPORT, 0)] if out else []

    def _ungrab(self) -> None:
        try:
            fcntl.ioctl(self._fd, EVIOCGRAB, 0)
        except OSError:
            pass
        self._grabbed = False
        self._quick_switch(False)

    def _quick_switch(self, on: bool) -> None:
        """While a mouse is taken, all its motion goes through the reader thread. The lighting renderers,
        pw-dump parsing and the GTK loop compete with it for the GIL, which Python hands over every 5 ms by
        default: ask for 1 ms meanwhile, so the pointer gets less lag and jitter. Counted over the mappers;
        the interval goes back once none holds a mouse. Calling it twice the same way changes nothing."""
        global _switch_users, _switch_saved
        with _switch_lock:
            if self._quick == on:
                return
            self._quick = on
            if on:
                if not _switch_users:
                    _switch_saved = sys.getswitchinterval()
                    sys.setswitchinterval(min(_switch_saved, SWITCH_SECONDS))
                _switch_users += 1
            else:
                _switch_users -= 1
                if not _switch_users:
                    sys.setswitchinterval(_switch_saved)

    def _give_back(self) -> None:
        """The reader ended without stop(): let go of the grab, end the repeating macros (no release will
        come to end a hold) and destroy the virtual device, so the kernel releases what it held pressed.
        If stop() runs meanwhile, it does all that itself, and it waits for this thread with the lock held."""
        me = threading.current_thread()
        while not self._lock.acquire(timeout=0.05):
            if self._thread is not me:
                return
        try:
            if self._thread is not me:
                return
            if self._grabbed:
                self._ungrab()
            self._end_repeats(abort=True)
            if self._virtual:
                self._virtual.close()
                self._virtual = None
        finally:
            self._lock.release()

    def _let_go(self, error: OSError) -> None:
        """Passing the events on failed: give the device back to the desktop rather than leave it dead."""
        self._ungrab()
        self._notify("error", f"the buttons' own function happens too again: passing the input on failed ({error})")

    def _take(self, code: int, value: int) -> bool:
        """A key event from the device: True if its button is remapped, so its action runs (on the job
        worker) and the event isn't passed on; False otherwise. value 1 press, 0 release, 2 repeat."""
        button, label = self.profile.buttons.get(code, (None, ""))
        action = self.remap.get(button) if button else None
        if value == 1 and button:
            self._set_value("last_button", label)
        if action is None:
            return False
        mode = self._macro_mode(action) if self.profile.macro_modes else "once"
        if mode != "once":
            self._repeat_button(code, value, action, mode)
        elif value == 1 and action != "disabled":
            self._jobs.put(action)
        return True

    def _macro_mode(self, action: str) -> str:
        kind, _, name = action.strip().partition(":")
        if kind.lower() != "macro":
            return "once"
        return str((self.macros.get(name.strip()) or {}).get("mode", "once"))

    def _repeat_button(self, code: int, value: int, action: str, mode: str) -> None:
        """toggle: a press starts the macro repeating and the next press ends it; hold: it repeats from
        press to release (at least once). Here only flags change; the job worker starts the repeat."""
        running = self._repeats.get(code)
        if running is not None and running.is_set():
            running = None
        if value == 1:
            if running is not None:
                running.set()
                if mode == "toggle":
                    return
            done = threading.Event()
            self._repeats[code] = done
            self._jobs.put((action, lambda: self._start_repeat(action, done)))
        elif value == 0 and mode == "hold" and running is not None:
            running.set()

    def _end_repeats(self, abort: bool = False) -> None:
        """End the toggle and hold macros: after their current run, or at once (abort: the virtual device
        is about to go)."""
        if abort:
            self._abort.set()
        for done in self._repeats.copy().values():
            done.set()
        if abort:
            for thread in self._repeaters:
                thread.join(timeout=2)
            self._repeaters = []

    # -------------------------------------------------------------- actions
    def _run_jobs(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:  # close()
                return
            action, run = job if isinstance(job, tuple) else (job, None)
            try:
                if run:
                    run()
                else:
                    self.perform(action)
            except (OSError, ValueError, KeyError) as e:
                self._notify("error", f"{action}: {e}")

    def _macro_events(self, name: str) -> list[keymap.MacroEvent]:
        macro = self.macros.get(name)
        if macro is None:
            raise ValueError(f"no macro called {name!r}")
        return keymap.parse_macro(macro["steps"])

    def perform(self, action: str) -> None:
        if action.startswith("run:"):
            self._run_command(action[4:].strip())
        elif action in dict(self.profile.device_actions):
            self._device_action(action)
        else:
            a = keymap.parse_action(action)
            virtual = self._virtual or uinput.VirtualInput()
            try:
                if a.kind == "macro":
                    virtual.play(self._macro_events(a.name))
                else:
                    virtual.action(a)
            finally:
                if virtual is not self._virtual:
                    virtual.close()

    def _start_repeat(self, action: str, done: threading.Event) -> None:
        """On the job worker: a macro in toggle or hold mode gets its own thread, so other buttons' actions
        don't wait for it to end."""
        events = self._macro_events(keymap.parse_action(action).name)
        self._repeaters = [t for t in self._repeaters if t.is_alive()]
        thread = threading.Thread(target=self._repeat, args=(action, events, done), name="button-macro", daemon=True)
        self._repeaters.append(thread)
        thread.start()

    def _repeat(self, action: str, events: list[keymap.MacroEvent], done: threading.Event) -> None:
        if self._abort.is_set():  # stop() came first
            return
        own = None
        try:
            virtual = self._virtual or uinput.VirtualInput()
            own = virtual if virtual is not self._virtual else None
            while not self._abort.is_set():
                virtual.play(events, self._abort)
                if done.wait(REPEAT_GAP_MS / 1000):
                    break
        except (OSError, ValueError) as e:
            self._notify("error", f"{action}: {e}")
        finally:
            if own is not None:
                own.close()
