"""How `hyperx-linux status|get|set|listen` work while the app has the devices: the app does them.

The app listens on a Unix socket next to each device lock it holds (lock.py): in its runtime folder,
which the Flatpak app shares with the host, so a command on the host reaches the Flatpak app and the
other way round. A command that finds the app holding the lock connects there and sends its
arguments as one line of JSON; the app answers with lines of {"out": text} and {"err": text} for the
command to print, then {"code": exit status}.

Only programs of the same user get that far: the folder is the user's own (0700), the socket is 0600,
and both ends check who is at the other one (SO_PEERCRED).
"""
from __future__ import annotations

import json
import logging
import os
import selectors
import socket
import struct
import threading
from typing import Callable

log = logging.getLogger(__name__)

SOCKET_NAME = "app.sock"
REQUEST_SECONDS = 5.0  # a command sends its line at once
REQUEST_BYTES = 1 << 16


class Gone(Exception):
    """The other end closed the connection, or isn't what it should be."""


def _at(folder: str, use: Callable[[str], None]) -> None:
    """bind() or connect() to the socket in `folder`. An address holds 107 bytes: a longer path (an
    unusual XDG_RUNTIME_DIR) goes through a descriptor of the folder instead."""
    path = os.path.join(folder, SOCKET_NAME)
    if len(os.fsencode(path)) < 108:
        use(path)
        return
    fd = os.open(folder, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        use(f"/proc/self/fd/{fd}/{SOCKET_NAME}")
    finally:
        os.close(fd)


def _same_user(sock: socket.socket) -> bool:
    ucred = struct.Struct("3i")  # pid, uid, gid
    return ucred.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, ucred.size))[1] == os.getuid()


class Connection:
    """A command, as the app sees it: out() and err() print a line there."""

    def __init__(self, sock: socket.socket):
        self._sock = sock
        self._gone = False

    def send(self, message: dict) -> None:
        try:
            self._sock.sendall(json.dumps(message).encode() + b"\n")
        except OSError:
            self._gone = True
            raise Gone from None

    def out(self, text: str) -> None:
        self.send({"out": text})

    def err(self, text: str) -> None:
        self.send({"err": text})

    @property
    def gone(self) -> bool:
        """The command ended (Ctrl+C), or the app is quitting: for work that lasts (listen)."""
        if not self._gone:
            try:  # a command sends nothing after its request: what comes is dropped
                self._gone = not self._sock.recv(4096, socket.MSG_DONTWAIT)
            except BlockingIOError:
                pass
            except OSError:
                self._gone = True
        return self._gone

    def request(self) -> dict:
        if not _same_user(self._sock):
            raise Gone
        self._sock.settimeout(REQUEST_SECONDS)
        try:
            data = b""
            while not data.endswith(b"\n"):
                chunk = self._sock.recv(4096)
                if not chunk or len(data) + len(chunk) > REQUEST_BYTES:
                    raise Gone
                data += chunk
            request = json.loads(data)
        except (OSError, ValueError):  # too slow, or not a command
            raise Gone from None
        self._sock.settimeout(None)
        if not isinstance(request, dict):
            raise Gone
        return request


class Server:
    """The app's end: a socket in each of `folders`, and handler(request, connection) -> exit status for
    each command that connects, on a thread of its own (a listen lasts, a write waits for the device)."""

    def __init__(self, folders: list[str], handler: Callable[[dict, Connection], int]):
        self._handler = handler
        self._paths: list[str] = []
        self._lock = threading.Lock()
        self._connections: set[socket.socket] = set()  # under _lock, as _closed
        self._closed = False
        self._selector = selectors.DefaultSelector()
        self._wake_r, self._wake_w = socket.socketpair()  # close() ends the accept thread through it
        self._selector.register(self._wake_r, selectors.EVENT_READ)
        for folder in folders:
            path = os.path.join(folder, SOCKET_NAME)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                try:
                    os.unlink(path)  # left by an app that crashed: this one holds the lock next to it
                except FileNotFoundError:
                    pass
                _at(folder, sock.bind)
                os.chmod(path, 0o600)
                sock.listen()
            except OSError as e:  # e.g. a read-only folder: commands say to quit the app, as before
                log.warning("can't listen on %s, hyperx-linux commands won't work while the app runs: %s", path, e)
                sock.close()
                continue
            self._paths.append(path)
            self._selector.register(sock, selectors.EVENT_READ)
        self._thread = threading.Thread(target=self._accept, name="commands", daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        while True:
            for key, _events in self._selector.select():
                if key.fileobj is self._wake_r:
                    return
                try:
                    sock, _address = key.fileobj.accept()
                except OSError:
                    continue
                threading.Thread(target=self._serve, args=(sock,), name="command", daemon=True).start()

    def _serve(self, sock: socket.socket) -> None:
        connection = Connection(sock)
        with sock:
            with self._lock:
                if self._closed:
                    return
                self._connections.add(sock)
            try:
                connection.send({"code": self._handler(connection.request(), connection)})
            except Gone:
                pass
            except Exception:  # a bug: the command still ends, the app goes on
                log.exception("a hyperx-linux command failed in the app")
                try:
                    connection.err("the HyperX Linux app failed to do this (a bug: see its log)")
                    connection.send({"code": 1})
                except Gone:
                    pass
            finally:
                with self._lock:
                    self._connections.discard(sock)  # before `with sock` closes it: close() never sees it closed

    def close(self) -> None:
        """Stop answering and remove the sockets. Commands in progress are cut off: a listen ends there."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for sock in self._connections:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self._wake_w.send(b"x")
        self._thread.join()
        for key in list(self._selector.get_map().values()):
            key.fileobj.close()
        self._selector.close()
        self._wake_w.close()
        for path in self._paths:
            try:
                os.unlink(path)
            except OSError:
                pass


def ask(folder: str, request: dict, out: Callable[[str], None], err: Callable[[str], None]) -> int | None:
    """Have the app that holds the lock in `folder` do a command; out() and err() get what it prints.
    Returns its exit status, or None if no app answers there: one from before this existed, or one
    that is starting or quitting. Raises Gone if the app goes away before the command ends."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            _at(folder, sock.connect)
            if not _same_user(sock):
                return None
            sock.sendall(json.dumps(request).encode() + b"\n")
        except OSError:
            return None
        with sock.makefile("r", encoding="utf-8") as lines:
            while True:
                try:
                    message = json.loads(lines.readline())  # "" once the app closed it: not JSON either
                except (OSError, ValueError):
                    raise Gone from None
                if not isinstance(message, dict):
                    raise Gone
                if "code" in message:
                    return message["code"] if isinstance(message["code"], int) else 1
                if "err" in message:
                    err(str(message["err"]))
                else:
                    out(str(message.get("out", "")))
