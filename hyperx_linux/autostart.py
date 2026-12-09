"""Start in the tray at login: an XDG autostart entry, or the Background portal inside Flatpak.

The entry's only writer: the app's preference and install.sh (through `hyperx-linux autostart`) both
come here, so the entry is the same whichever wrote it last, and installing again keeps the choice
made in the app. No GTK needed, so the installer works where only the command line will.
"""
from __future__ import annotations

import os
import re
import shutil
import sys

IN_FLATPAK = os.path.exists("/.flatpak-info")
AUTOSTART_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "autostart")
LOCAL_BIN = os.path.expanduser("~/.local/bin")  # where install.sh puts the launcher, maybe not on PATH yet
NAME = "HyperX Linux"
COMMENT = "Battery, microphone, EQ and lighting for HyperX peripherals"
# Desktop Entry spec: an Exec argument holding one of these goes in double quotes, where these are escaped
RESERVED = frozenset(" \t\n\"'\\><~|&;$*?#()`")
ESCAPED_IN_QUOTES = re.compile(r'(["`$\\])')


def entry_path(app_id: str) -> str:
    return os.path.join(AUTOSTART_DIR, f"{app_id}.desktop")


def is_enabled(app_id: str) -> bool:
    if IN_FLATPAK:
        return False  # the portal can't be queried; the preference is remembered in the config
    return os.path.exists(entry_path(app_id))


def launcher() -> list[str]:
    """The command that starts the app: the hyperx-linux launcher, else this interpreter on this checkout."""
    found = shutil.which("hyperx-linux", path=os.pathsep.join(p for p in (os.environ.get("PATH"), LOCAL_BIN) if p))
    if found:
        return [found]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return ["env", f"PYTHONPATH={root}", sys.executable, "-m", "hyperx_linux"]


def exec_value(argv: list[str]) -> str:
    """argv as a Desktop Entry Exec value: reserved characters quoted the spec's way (double quotes,
    with " ` $ \\ escaped), % doubled, then backslashes escaped again as the key file's strings want."""
    def quote(arg: str) -> str:
        arg = arg.replace("%", "%%")
        return '"' + ESCAPED_IN_QUOTES.sub(r"\\\1", arg) + '"' if RESERVED & set(arg) else arg
    return " ".join(quote(a) for a in argv).replace("\\", "\\\\")


def entry(app_id: str) -> str:
    return (f"[Desktop Entry]\nType=Application\nName={NAME}\nComment={COMMENT}\n"
            f"Exec={exec_value([*launcher(), '--background'])}\nIcon={app_id}\nTerminal=false\n"
            "StartupNotify=false\nX-GNOME-Autostart-enabled=true\n")


def set_enabled(app_id: str, enabled: bool) -> None:
    if IN_FLATPAK:
        _request_background(enabled)
        return
    path = entry_path(app_id)
    if not enabled:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return
    os.makedirs(AUTOSTART_DIR, exist_ok=True)
    with open(path, "w") as f:
        f.write(entry(app_id))


def install(app_id: str, mode: str, config) -> None:
    """For install.sh: `hyperx-linux autostart default|on|off`. "default" starts the app at login unless
    the user turned that off (in the app, or with install.sh --no-autostart); "on" and "off" are such a
    choice, and are remembered in the config like the app's."""
    if mode not in ("default", "on", "off"):
        raise SystemExit("usage: hyperx-linux autostart default|on|off")
    if mode == "default":
        enabled = config.data.get("autostart") is not False
    else:
        enabled = mode == "on"
        config["autostart"] = enabled
    set_enabled(app_id, enabled)


def _request_background(enabled: bool) -> None:
    from gi.repository import Gio, GLib  # the Flatpak always has GTK; the command line may not

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    except GLib.Error:
        return
    options = {
        "reason": GLib.Variant("s", "Show battery and microphone status in the tray"),
        "autostart": GLib.Variant("b", enabled),
        "commandline": GLib.Variant("as", ["hyperx-linux", "--background"]),
    }
    bus.call("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
             "org.freedesktop.portal.Background", "RequestBackground",
             GLib.Variant("(sa{sv})", ("", options)), None, Gio.DBusCallFlags.NONE, -1, None, None)
