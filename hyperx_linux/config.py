"""~/.config/hyperx-linux/config.json"""
from __future__ import annotations

import copy
import fcntl
import json
import os
import threading

CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "hyperx-linux")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

DEFAULTS = {
    "notifications": True,
    "notify_mic": True,
    "low_battery": 20,
    "allow_experimental": False,  # let experimental drivers write to devices
    "devices": {},  # driver id -> {control id: value} for persisted controls (+ "eq_preset")
}


class Config:
    """The app and the command line both write the file (not at the same time: see lock.py), and a save
    re-reads it and writes back only what this process changed, so nothing another one saved is lost."""

    def __init__(self, path: str = CONFIG_PATH):
        self.path = path
        self._lock = threading.Lock()
        self._changed: dict[tuple[str, ...], object] = {}  # (key,) or ("devices", driver id, key) -> value
        self.data = copy.deepcopy(DEFAULTS)
        self.data.update(self._read() or {})

    def _read(self) -> dict | None:
        """The file as it is now; None if it is missing or unreadable."""
        try:
            with open(self.path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        with self._lock:
            self.data[key] = value
            self._changed[(key,)] = value
        self.save()

    def device(self, driver_id: str) -> dict:
        """A copy of what is saved for a device: set_device_value() and save() change the stored one
        from other threads."""
        with self._lock:
            return dict(self.data["devices"].get(driver_id) or {})

    def set_device_value(self, driver_id: str, key: str, value) -> None:
        with self._lock:
            self.data["devices"].setdefault(driver_id, {})[key] = value
            self._changed[("devices", driver_id, key)] = value
        self.save()

    def save(self) -> None:
        with self._lock:
            directory = os.path.dirname(self.path)
            os.makedirs(directory, exist_ok=True)
            dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_EX)  # one read-merge-write at a time across processes
                on_disk = self._read()
                if on_disk is None:  # missing or damaged: what this process knows is the best there is
                    on_disk = copy.deepcopy(self.data)
                merged = copy.deepcopy(DEFAULTS)
                merged.update(on_disk)
                for path, value in self._changed.items():
                    target = merged
                    for k in path[:-1]:
                        if not isinstance(target.get(k), dict):
                            target[k] = {}
                        target = target[k]
                    target[path[-1]] = value
                tmp = f"{self.path}.{os.getpid()}.tmp"
                with open(tmp, "w") as f:
                    json.dump(merged, f, indent=2)
                os.replace(tmp, self.path)
            finally:
                os.close(dir_fd)  # also releases the lock
            self._changed.clear()
            # pick up what the other process saved; key by key, so a reader on another thread never
            # finds a key missing
            for key, value in merged.items():
                self.data[key] = value
