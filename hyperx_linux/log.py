"""The app's log, for bug reports: $XDG_STATE_HOME/hyperx-linux/log (~/.local/state/hyperx-linux/log).

Modules log to logging.getLogger(__name__). The app calls setup(), which sends their records to the
log file and stderr and logs every uncaught exception, of any thread. The command line doesn't: its
warnings go to stderr only.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import platform
import sys
import threading

from . import __version__

MAX_BYTES = 1024 * 1024  # then the log moves to log.1: at most 2 MiB on disk
FORMAT = "%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s"

log = logging.getLogger("hyperx_linux")


def log_path() -> str:
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(state, "hyperx-linux", "log")


def setup(path: str | None = None, stderr: bool = True) -> str | None:
    """Log to path (default log_path()) and to stderr. Returns the log file, or None if it can't be written."""
    path = path or log_path()
    for h in list(log.handlers):  # called again: replace, don't duplicate
        log.removeHandler(h)
        h.close()
    log.setLevel(logging.INFO)
    log.propagate = False
    handlers: list[logging.Handler] = [logging.StreamHandler()] if stderr else []
    error = None
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=1,
                                                             encoding="utf-8"))
    except OSError as e:
        error, path = e, None
    formatter = logging.Formatter(FORMAT)
    for h in handlers:
        h.setFormatter(formatter)
        log.addHandler(h)
    sys.excepthook = _uncaught  # also what PyGObject calls for an exception in a GTK callback
    threading.excepthook = _uncaught_in_thread
    if error:
        log.warning("no log file: %s", error)
    log.info("hyperx-linux %s, Python %s, kernel %s", __version__, platform.python_version(), platform.release())
    return path


def _uncaught(exc_type, exc, tb) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    log.critical("uncaught exception", exc_info=(exc_type, exc, tb))


def _uncaught_in_thread(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is SystemExit:  # what threading's own hook ignores too
        return
    log.critical("uncaught exception in thread %s", args.thread.name if args.thread else "?",
                 exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
