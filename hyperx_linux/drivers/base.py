"""Driver contract. One subclass per device family; see CONTRIBUTING.md."""
from __future__ import annotations

import threading
from enum import Enum
from typing import Callable, ClassVar

from ..controls import Control, DeviceArt
from ..hid import Node, NodeInfo

_MISSING = object()  # no value yet: unequal to any value, None included


class Kind(str, Enum):
    HEADSET = "headset"
    MOUSE = "mouse"
    KEYBOARD = "keyboard"
    MICROPHONE = "microphone"
    OTHER = "other"


class Support(str, Enum):
    VERIFIED = "verified"  # tested on real hardware by a maintainer
    COMMUNITY = "community"  # protocol confirmed on hardware by another project/user
    EXPERIMENTAL = "experimental"  # derived from vendor software or unconfirmed; writes need opt-in


class Driver:
    name: ClassVar[str]
    kind: ClassVar[Kind]
    support: ClassVar[Support]
    ids: ClassVar[tuple[tuple[int, int, str], ...]]  # (vid, pid, variant)
    interfaces: ClassVar[tuple[int, ...] | None] = None  # USB interfaces to open; None = any (udev too)
    extra_interfaces: ClassVar[tuple[int, ...]] = ()  # also granted by udev; the driver opens them itself
    controls: ClassVar[tuple[Control, ...]] = ()
    sources: ClassVar[tuple[str, ...]] = ()  # where the protocol comes from
    poll_seconds: ClassVar[float] = 60.0  # light refresh (battery) when nothing else happens
    wireless: ClassVar[bool] = False  # has a separate "device online" state (dongle without headset)
    # mice: the app may take the mouse's input node to give its buttons other actions (buttons.MOUSE),
    # all on the computer; the udev rules then grant its input nodes too
    host_buttons: ClassVar[bool] = False
    # its granted hidraw node also carries the key presses (a keyboard's boot interface): udev-rules
    # --no-keyboard-interface leaves its rules out
    grants_keystrokes: ClassVar[bool] = False
    art: ClassVar[DeviceArt | None] = None  # the device on its page, with its buttons labelled (mice)

    def __init__(self, node: Node, notify: Callable[[str, object], None]):
        self.node = node
        self._notify = notify
        # values and online are changed by the session worker and by the node's reader thread (handle_input):
        # under _values_lock, which covers the change only. _changes counts the changes of each key ("online"
        # too), so a thread that told the app about a value can see whether another changed it meanwhile
        self._values_lock = threading.Lock()
        self._changes: dict[str, int] = {}
        self.values: dict[str, object] = {}
        self.online: bool | None = None if self.wireless else True

    # -------------------------------------------------------------- matching
    @classmethod
    def driver_id(cls) -> str:
        return cls.__name__

    @classmethod
    def match_ids(cls, info: NodeInfo) -> bool:
        return any(info.vid == vid and info.pid == pid for vid, pid, _ in cls.ids)

    @classmethod
    def match(cls, info: NodeInfo) -> bool:
        """Right device and right interface. Override match_interface for the latter."""
        return cls.match_ids(info) and cls.match_interface(info)

    @classmethod
    def match_interface(cls, info: NodeInfo) -> bool:
        return cls.interfaces is None or info.interface in cls.interfaces

    @classmethod
    def variant(cls, info: NodeInfo) -> str:
        return next((v for vid, pid, v in cls.ids if (vid, pid) == (info.vid, info.pid)), "")

    def control(self, control_id: str) -> Control:
        return next(c for c in self.controls if c.id == control_id)

    # ------------------------------------------------------------ lifecycle
    def set_value(self, control_id: str, value: object) -> None:
        """Record a value and tell the app (from any thread)."""
        with self._values_lock:
            if self.values.get(control_id, _MISSING) == value:
                return
            self.values[control_id] = value
            seq = self._changes[control_id] = self._changes.get(control_id, 0) + 1
        self._tell(control_id, value, seq, lambda: self.values.get(control_id))

    def set_notifier(self, notify: Callable[[str, object], None]) -> None:
        """Send later value changes to notify instead."""
        self._notify = notify

    def set_online(self, online: bool) -> None:
        with self._values_lock:
            if self.online == online:
                return
            self.online = online
            seq = self._changes["online"] = self._changes.get("online", 0) + 1
        self._tell("online", online, seq, lambda: self.online)

    def _tell(self, key: str, value: object, seq: int, current: Callable[[], object]) -> None:
        """Tell the app about change number seq of key. The notifier runs without the lock: it reaches the app,
        a socket of `hyperx-linux listen` and their locks, and the reader thread must not wait for those. So
        two threads changing one key can tell the app in either order; the one whose value was overtaken
        meanwhile tells it the value held now, and what the app is told last is the value."""
        while True:
            self._notify(key, value)
            with self._values_lock:
                if self._changes.get(key) == seq:
                    return
                seq, value = self._changes[key], current()

    def refresh(self) -> None:
        """Read every readable control. Called on connect and when asked."""

    def poll(self) -> None:
        """Cheap periodic refresh; default: full refresh."""
        self.refresh()

    def apply(self, control_id: str, value: object) -> None:
        """Write one control to the device."""
        raise NotImplementedError(control_id)

    def has(self, control_id: str) -> bool:
        return any(c.id == control_id for c in self.controls)

    def handle_input(self, report: bytes) -> None:
        """Unsolicited input reports (events, buttons)."""

    def keepalive(self) -> None:
        """Called every keepalive_seconds when set (devices that forget state), while streaming."""

    @property
    def streaming(self) -> bool:
        """True while keepalive() has something to re-send (a colour was picked). While False, the
        session worker doesn't wake every keepalive_seconds for it."""
        return True

    def held(self, control_id: str) -> bool:
        """The device keeps this setting only while it is re-sent (keepalive() sends it) and goes back
        to its own a moment after: a command that sets it and exits shows it only briefly."""
        return bool(self.keepalive_seconds) and control_id in self.held_controls

    def load_state(self, saved: dict) -> None:
        """Settings kept by the app (persisted controls), without device I/O. Used by the CLI."""

    def restore(self, saved: dict) -> None:
        """Re-apply persisted settings on connect; drivers may batch the writes."""
        for c in self.controls:
            if c.persist and saved.get(c.id) is not None:
                self.apply(c.id, saved[c.id])

    def close(self) -> None:
        """Release anything the driver opened besides its node."""

    keepalive_seconds: ClassVar[float | None] = None
    held_controls: ClassVar[frozenset[str]] = frozenset()  # what keepalive() re-sends, see held()
