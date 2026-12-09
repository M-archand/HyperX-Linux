"""Application: manager lifecycle, tray icon, notifications and preferences."""
from __future__ import annotations

import os
import sys
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from .. import APP_ID, REPO_URL, __version__  # noqa: E402
from .. import autostart, cli  # noqa: E402
from .. import controls as C  # noqa: E402
from .. import log as applog  # noqa: E402
from ..i18n import _  # noqa: E402
from ..lock import APP  # noqa: E402
from ..manager import Manager, Session  # noqa: E402
from .page import battery_icon  # noqa: E402
from . import compat, theme  # noqa: E402
from .tray import MenuItem, Notifier, Tray  # noqa: E402
from .trayicon import battery_pixmaps  # noqa: E402
from .window import APP_NAME, Window  # noqa: E402

USER_ECHO_S = 2.0  # changes made from the UI don't raise notifications
# quitting ends the app after this even if stopping the devices hasn't finished (a stuck PipeWire call):
# a hidden app that never ends would hold the devices, and the next start would wait for it
QUIT_LIMIT_SECONDS = 20

class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.manager = Manager(commands=cli.remote)  # hyperx-linux commands work while the app runs
        self.manager.on_change = lambda s, k, v: GLib.idle_add(self._on_change, s, k, v)
        self.window: Window | None = None
        self.tray: Tray | None = None
        self.notifier = Notifier(APP_NAME)
        self._user_set: dict[tuple[str, str], float] = {}
        self._low_warned: set[str] = set()
        self._seen: dict[tuple[str, str], object] = {}  # last value per (device, key) for notifications
        self._last_menu = None
        self._said_background = False
        self._sleep_bus: Gio.DBusConnection | None = None
        self._sleep_fd: int | None = None  # logind delay inhibitor, see _watch_sleep
        self._sleep_warned = False
        self._sleep_cycle = 0  # counts PrepareForSleep(true); _sleep_ready() acts for the latest only
        self._sleeping = False
        self._quitting = False
        self.add_main_option("background", ord("b"), GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             _("Show in tray only"), None)

    # -------------------------------------------------------------- lifecycle
    def do_startup(self):
        Adw.Application.do_startup(self)
        self.hold()  # keep running in the tray with the window closed
        theme.apply()
        for name, cb in (("about", self._about), ("quit", lambda *_a: self._quit()),
                         ("show", lambda *_a: self.show_window()), ("preferences", self._preferences)):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            self.add_action(act)
        self.set_accels_for_action("app.quit", ["<Ctrl>q"])
        try:
            self.tray = Tray(app_id="hyperx-linux", title=APP_NAME, on_activate=self.show_window,
                             on_shown=self._on_tray_shown)
        except GLib.Error as e:
            applog.log.warning("tray unavailable: %s", e.message)
            GLib.idle_add(self._on_tray_shown, False)
        Adw.StyleManager.get_default().connect("notify::dark", lambda *_a: self._update_tray(force=True))
        self._update_tray()
        self._watch_sleep()
        self._watch_lock()
        self.manager.start()

    def _watch_sleep(self):
        """Pause lighting streams before suspend: some keyboards stop waking the PC otherwise. A delay
        inhibitor makes logind wait for that (up to its InhibitDelayMaxSec, 5 s by default) instead of
        suspending while a frame is on its way; it is let go once the workers are idle, and taken
        again on resume. The frames stop on the main loop, so a resume never overtakes a pause; the
        wait for a frame in progress (up to PAUSE_WAIT_SECONDS) runs on a thread."""
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM)
        except GLib.Error:
            return
        self._sleep_bus = bus
        self._inhibit_sleep()

        def on_signal(_conn, _sender, _path, _iface, _signal, params):
            if params.unpack()[0]:
                self.manager.pause(timeout=None)
                self._sleeping = True
                self._sleep_cycle += 1
                threading.Thread(target=self._wait_for_frames, args=(self._sleep_cycle,), name="sleep-wait",
                                 daemon=True).start()
            else:
                self._sleeping = False
                self.manager.resume()
                self._inhibit_sleep()
        bus.signal_subscribe("org.freedesktop.login1", "org.freedesktop.login1.Manager", "PrepareForSleep",
                             "/org/freedesktop/login1", None, Gio.DBusSignalFlags.NONE, on_signal)

    def _watch_lock(self):
        """Pause lighting streams while the session is locked: the devices show their own lighting until
        it is unlocked, and wireless ones save battery. Follows logind's LockedHint, which GNOME, KDE and
        other lockers set; without logind, or with a locker that doesn't set it, the lighting keeps going."""
        login1, session = "org.freedesktop.login1", "org.freedesktop.login1.Session"
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM)
            path = bus.call_sync(login1, "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "GetSession",
                                 GLib.Variant("(s)", ("auto",)), GLib.VariantType("(o)"),
                                 Gio.DBusCallFlags.NONE, -1, None).unpack()[0]
        except GLib.Error as e:  # no logind, or not started from a login session
            applog.log.info("lighting keeps going while the screen is locked: %s", e.message)
            return

        def on_changed(_conn, _sender, _path, _iface, _signal, params):
            _name, changed, _invalidated = params.unpack()
            if "LockedHint" in changed:
                self._set_locked(changed["LockedHint"])
        bus.signal_subscribe(login1, "org.freedesktop.DBus.Properties", "PropertiesChanged", path, session,
                             Gio.DBusSignalFlags.NONE, on_changed)
        try:  # started while locked (autostart racing the locker)
            locked = bus.call_sync(login1, path, "org.freedesktop.DBus.Properties", "Get",
                                   GLib.Variant("(ss)", (session, "LockedHint")), GLib.VariantType("(v)"),
                                   Gio.DBusCallFlags.NONE, -1, None).unpack()[0]
        except GLib.Error:
            return
        self._set_locked(locked)

    def _set_locked(self, locked: bool) -> None:
        if locked:
            self.manager.pause(timeout=None, reason="lock")
        else:
            self.manager.resume("lock")

    def _wait_for_frames(self, cycle: int) -> None:
        """Off the main loop: wait for the lighting frames in progress, then let the system sleep."""
        self.manager.wait_idle()
        GLib.idle_add(self._sleep_ready, cycle)

    def _sleep_ready(self, cycle: int) -> bool:
        # resumed meanwhile (no inhibitor, so logind didn't wait): the one still held is for the next sleep
        if self._sleeping and cycle == self._sleep_cycle:
            self._release_sleep()
        return False

    def _inhibit_sleep(self) -> None:
        if self._sleep_fd is not None or self._sleep_bus is None:
            return
        try:
            reply, fds = self._sleep_bus.call_with_unix_fd_list_sync(
                "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "Inhibit",
                GLib.Variant("(ssss)", ("sleep", APP_NAME, "Stops device lighting before sleep", "delay")),
                GLib.VariantType("(h)"), Gio.DBusCallFlags.NONE, -1, None, None)
        except GLib.Error as e:  # e.g. no logind: lighting is still paused, only without the wait
            if not self._sleep_warned:
                self._sleep_warned = True
                applog.log.warning("can't delay sleep, lighting may still be sent while suspending: %s", e.message)
            return
        self._sleep_fd = fds.steal_fds()[reply.unpack()[0]]  # logind holds the inhibitor while this stays open

    def _release_sleep(self) -> None:
        fd, self._sleep_fd = self._sleep_fd, None
        if fd is not None:
            os.close(fd)

    def do_command_line(self, cmdline):
        opts = cmdline.get_options_dict().end().unpack()
        if not opts.get("background") or self.window is not None:
            self.show_window()
        return 0

    def show_window(self):
        if self._quitting:  # the tray icon stays until the app ends
            return False
        if self.window is None:
            self.window = Window(self)
            self.window.connect("close-request", self._on_close_request)
            self._show_busy()
        self.window.present()
        return False

    def _show_busy(self) -> None:
        """A hyperx-linux command has the devices: the manager connects them once it ends."""
        busy = self.manager.busy
        if busy and self.window:
            self.window.toast(_("Another HyperX Linux is using the devices. Quit it to use them here.")
                              if busy.holder == APP else
                              _("“{command}” is using the devices. They appear here when it ends.",
                                command=busy.holder or "hyperx-linux"))

    @property
    def _has_tray(self) -> bool:
        return bool(self.tray and self.tray.shown)

    def _on_close_request(self, _window) -> bool:
        if not self._has_tray:  # a hidden window could only come back by launching the app again
            self._quit()
        return False  # with a tray: hidden (hide-on-close), the tray icon opens it again

    def _on_tray_shown(self, shown: bool) -> None:
        """Running without a window and nothing on screen to show it: say once how to open it."""
        applog.log.info("tray %s", "shown" if shown else "unavailable: closing the window quits")
        if shown or self._said_background or (self.window is not None and self.window.get_visible()):
            return
        self._said_background = True
        self._notify("background", APP_NAME,
                     _("Running in the background. Open HyperX Linux from the app menu to show the window."))

    def _quit(self):
        """Hide at once, then stop the devices on a thread (PipeWire graphs, button readers, a scan in
        progress: seconds) and end once that is done, or after QUIT_LIMIT_SECONDS."""
        if self._quitting:
            return
        self._quitting = True
        if self.window:
            self.window.set_visible(False)
        threading.Thread(target=self._stop_devices, name="quit", daemon=True).start()
        GLib.timeout_add_seconds(QUIT_LIMIT_SECONDS, self._quit_anyway)

    def _stop_devices(self) -> None:
        try:
            self.manager.stop()
        except Exception:  # still end the app
            applog.log.exception("stopping the devices failed")
        GLib.idle_add(self._end)

    def _end(self) -> bool:
        self.quit()
        return False

    def _quit_anyway(self) -> bool:
        applog.log.warning("stopping the devices takes over %d s: quitting anyway", QUIT_LIMIT_SECONDS)
        self.quit()
        return False

    # ---------------------------------------------------------------- actions
    def set_control(self, session: Session, control_id: str, value, live: bool) -> None:
        self._user_set[(session.key, control_id)] = time.monotonic()
        session.set(control_id, value, live)

    def save_preset(self, session: Session, name: str | None) -> None:
        self.manager.config.set_device_value(session.driver_id, "eq_preset", name)

    def _about(self, *_a):
        compat.present_about(self.window, APP_NAME, app_icon(), __version__, REPO_URL,
                             _("Linux control panel for HyperX peripherals (unofficial)."))

    def _preferences(self, *_a):
        cfg = self.manager.config
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(title=_("Preferences"))
        rows = []
        for key, title, subtitle in (
            ("notifications", "Desktop notifications", ""),
            ("notify_mic", "Notify when the microphone is muted", ""),
            ("allow_experimental", "Allow experimental drivers",
             "Lets drivers that nobody has tested on real hardware change settings"),
        ):
            row = Adw.SwitchRow(title=_(title), subtitle=_(subtitle), active=bool(cfg[key]))
            row.connect("notify::active", lambda w, _p, k=key: self._set_pref(k, w.get_active()))
            rows.append(row)
        # the entry itself, as install.sh may have written or removed it; the Flatpak's portal can't be asked
        start = bool(cfg.data.get("autostart")) if autostart.IN_FLATPAK else autostart.is_enabled(APP_ID)
        row = Adw.SwitchRow(title=_("Start in the tray at login"), active=start)
        row.connect("notify::active", lambda w, _p: self._set_autostart(w.get_active()))
        rows.append(row)
        low = Adw.SpinRow.new_with_range(5, 50, 5)
        low.set_title(_("Low battery warning (%)"))
        low.set_value(cfg["low_battery"])
        low.connect("notify::value", lambda w, _p: self._set_pref("low_battery", int(w.get_value())))
        for row in (*rows, low):
            group.add(row)
        page.add(group)
        compat.present_preferences(self.window, page)

    def _set_autostart(self, enabled: bool) -> None:
        autostart.set_enabled(APP_ID, enabled)
        self.manager.config["autostart"] = enabled

    def _set_pref(self, key, value):
        self.manager.config[key] = value
        if key == "allow_experimental" and self.window:
            for page in list(self.window.pages):  # rebuild pages so rows pick up the new permission
                self.window.stack.remove(self.window.pages.pop(page))
            self.window.rebuild()

    # ----------------------------------------------------------------- events
    def _on_change(self, session: Session | None, key: str, value):
        if session is None:
            if key == "scan_error":
                if value and self.window:
                    self.window.toast(_("Looking for devices failed: {error}", error=value))
            elif key == "busy":
                self._show_busy()
            elif self.window:  # device list changed
                self.window.rebuild()
        else:
            if self.window:
                self.window.on_change(session, key, value)
            self._maybe_notify(session, key, value)
        self._update_tray()
        return False

    def _notify(self, key, summary, body="", icon=None, urgency=1):
        if self.manager.config["notifications"]:
            self.notifier.notify(key, summary, body, icon, urgency)

    def _maybe_notify(self, s: Session, key: str, value) -> None:
        recent = time.monotonic() - self._user_set.get((s.key, key), 0) < USER_ECHO_S
        if key == "battery" and isinstance(value, C.BatteryValue) and value.level is not None:
            low = self.manager.config["low_battery"]
            if value.level <= low and not value.charging and s.key not in self._low_warned:
                self._low_warned.add(s.key)
                self._notify(f"battery:{s.key}", _("Low battery: {level}%", level=value.level),
                             f"{s.name} · {_('Charge it soon.')}", "battery-level-10-symbolic", urgency=2)
            elif value.level > low:
                self._low_warned.discard(s.key)
            if value.full and self._seen.get((s.key, "full")) is False:
                self._notify(f"battery:{s.key}", _("Fully charged"), s.name, "battery-level-100-charged-symbolic")
            self._seen[(s.key, "full")] = value.full
        elif key == "mic_mute" and self.manager.config["notify_mic"] and not recent:
            if (s.key, "mic_mute") in self._seen:
                if value:
                    self._notify(f"mic:{s.key}", _("Microphone muted"), s.name, "microphone-sensitivity-muted-symbolic")
                else:
                    self._notify(f"mic:{s.key}", _("Microphone on"), s.name, "audio-input-microphone-symbolic")
            self._seen[(s.key, "mic_mute")] = value
        elif key == "online" and value is not None:
            prev = self._seen.get((s.key, "online"))
            if prev is not None and prev != value:
                text = _("{name} connected", name=s.name) if value else _("{name} disconnected", name=s.name)
                self._notify(f"link:{s.key}", text, "", None if value else "battery-missing-symbolic")
            self._seen[(s.key, "online")] = value

    # ------------------------------------------------------------------- tray
    def _update_tray(self, force: bool = False):
        if not self.tray:
            return
        sessions = self.manager.list()
        lines, items = [], []
        main_battery = None
        for s in sessions:
            values = s.values
            b = values.get("battery")
            if s.online is False:
                text = _("Device off or out of range")
            elif isinstance(b, C.BatteryValue) and b.level is not None:
                text = _("Battery {level}%", level=b.level) + (f" ({_('charging')})" if b.charging else "")
                if main_battery is None:
                    main_battery = (b, s.online)
            else:
                text = _("Connected")
            if values.get("mic_mute"):
                text += f" · {_('mic muted')}"
            lines.append(f"{s.name}: {text}")
            items.append(MenuItem(label=f"{s.name}: {text}", enabled=False, key=f"status:{s.key}"))
            if any(c.id == "mic_mute" for c in s.controls) and s.online and s.writable:
                items.append(MenuItem(label=_("Mute microphone"), checked=bool(values.get("mic_mute")),
                                      key=f"mic:{s.key}",
                                      action=lambda s=s: self.set_control(s, "mic_mute",
                                                                         not s.values.get("mic_mute"), False)))
        icon = battery_icon(*main_battery) if main_battery else "audio-headset-symbolic"
        pixmaps = None
        if main_battery:
            b, online = main_battery
            dark = Adw.StyleManager.get_default().get_dark()
            low = b.level is not None and b.level <= self.manager.config["low_battery"]
            pixmaps = battery_pixmaps(b.level if online else None, bool(b.charging), low, dark)
        tooltip = "\n".join(lines) or _("No HyperX device found")
        if force:
            self.tray.pixmaps = None  # make update() emit NewIcon
        self.tray.update(icon=icon, tooltip=tooltip, pixmaps=pixmaps)
        menu = items + [MenuItem(separator=True), MenuItem(label=_("Open"), action=self.show_window, key="open"),
                        MenuItem(label=_("Quit"), action=self._quit, key="quit")]
        key = tuple((m.key, m.label, m.enabled, m.checked, m.separator) for m in menu)
        if key != self._last_menu:
            self._last_menu = key
            self.tray.set_menu(menu)


def app_icon() -> str:
    icons = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
    return APP_ID if icons.has_icon(APP_ID) else "audio-headset"


def main(argv=None) -> int:
    if not Gtk.init_check() or Gdk.Display.get_default() is None:
        print(_("No graphical session found. The command line works anywhere: hyperx-linux -h"), file=sys.stderr)
        return 1
    applog.setup()
    # running from a checkout: the app icon isn't installed in an icon theme yet
    icons = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data", "icons")
    if os.path.isdir(icons):
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(icons)
    Gtk.Window.set_default_icon_name(APP_ID)
    return App().run(argv if argv is not None else sys.argv)
