"""One program uses the devices at a time: the app or one `hyperx-linux` command, never both.

Two of them on one device undo each other: the app's lighting keep-alives cover a command's colour,
its next audio graph rebuild drops a command's audio change, and their requests can interleave on the
same hidraw node. So whoever comes second opens nothing: the app waits for the command to end, a
command stops with a message.

The claim is an flock() on a file in the runtime folder, so the kernel lets it go when the process
ends, even after a crash. The Flatpak app's runtime folder is shared with the host
(`$XDG_RUNTIME_DIR/app/<app id>`), so a command installed on the host claims that one too.

While it holds the devices the app also keeps a copy of what it reads from them next to the lock
(SNAPSHOT_NAME), so `hyperx-linux diag` can include it without opening anything.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os

from . import APP_ID, LEGACY_APP_IDS
from .audio import FLATPAK_ID, RUNTIME_DIR

log = logging.getLogger(__name__)

APP = "app"  # the holder name the app writes; a command writes its command line
LOCK_NAME = "devices.lock"
SNAPSHOT_NAME = "devices.json"


class Busy(Exception):
    """Another process holds the devices."""

    def __init__(self, holder: str, pid: int | None, path: str = ""):
        self.holder = holder  # APP, a command line such as "hyperx-linux listen", or "" if unknown
        self.pid = pid
        self.path = path  # the lock file it holds
        super().__init__(describe(holder, pid))


def describe(holder: str, pid: int | None = None) -> str:
    who = ("the HyperX Linux app" if holder == APP else f"'{holder}'" if holder
           else "another HyperX Linux program")
    return f"{who} (pid {pid})" if pid else who


def lock_paths() -> list[str]:
    paths = [os.path.join(RUNTIME_DIR, LOCK_NAME)]
    if not FLATPAK_ID:  # on the host RUNTIME_DIR is $XDG_RUNTIME_DIR/hyperx-linux
        for app_id in (APP_ID, *LEGACY_APP_IDS):  # the original project's Flatpak may be installed too
            shared = os.path.join(os.path.dirname(RUNTIME_DIR), "app", app_id)
            if os.path.isdir(shared):  # that Flatpak app has run in this session
                paths.append(os.path.join(shared, "hyperx-linux", LOCK_NAME))
    return paths


class DeviceLock:
    def __init__(self, holder: str, paths: list[str] | None = None):
        self.holder = holder
        self.paths = paths
        self._fds: list[int] = []
        self._held: list[str] = []  # the paths of _fds

    @property
    def held(self) -> bool:
        return bool(self._fds)

    def acquire(self) -> None:
        """Claim the devices, or raise Busy naming who has them. Does nothing if already held."""
        if self._fds:
            return
        for path in self.paths if self.paths is not None else lock_paths():
            try:
                os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
                fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            except OSError as e:  # e.g. a read-only runtime folder: work unguarded rather than not at all
                log.warning("can't create %s, not checking for other HyperX Linux programs: %s", path, e)
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                busy = Busy(*_read_holder(fd), path)
                os.close(fd)
                self.release()
                raise busy from None
            self._fds.append(fd)
            self._held.append(path)
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{self.holder}\n{os.getpid()}\n".encode(), 0)

    def release(self) -> None:
        fds, self._fds = self._fds, []
        held, self._held = self._held, []
        for path in held:  # a copy left by an app that crashed goes too
            try:
                os.unlink(os.path.join(os.path.dirname(path), SNAPSHOT_NAME))
            except FileNotFoundError:
                pass
            except OSError as e:
                log.warning("can't remove the device snapshot: %s", e)
        for fd in fds:
            os.close(fd)  # also lets the flock go; the file stays, so nobody locks a file being replaced

    def write_snapshot(self, data: dict) -> None:
        """Save what the holder reads from the devices next to each lock it holds, for read_snapshot()."""
        text = json.dumps(data)
        for path in self._held:
            target = os.path.join(os.path.dirname(path), SNAPSHOT_NAME)
            tmp = f"{target}.{os.getpid()}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(text)
            os.replace(tmp, target)

    def __enter__(self) -> "DeviceLock":
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


def read_snapshot(busy: Busy) -> dict | None:
    """What the process named by busy saved with write_snapshot(), if anything."""
    if not busy.path:
        return None
    try:
        with open(os.path.join(os.path.dirname(busy.path), SNAPSHOT_NAME)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("devices"), dict) else None


def _read_holder(fd: int) -> tuple[str, int | None]:
    try:
        holder, _, pid = os.pread(fd, 4096, 0).decode(errors="replace").partition("\n")
        return holder.strip(), int(pid.strip()) if pid.strip().isdigit() else None
    except OSError:
        return "", None
