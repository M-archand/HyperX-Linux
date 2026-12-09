"""Command line: hyperx-linux <command>. Without a command the GUI opens."""
from __future__ import annotations

import argparse
import math
import os
import queue
import sys
import time

from . import APP_ID, __version__, autostart
from . import controls as C
from . import dpi, ipc, keymap
from .config import Config
from .drivers import DRIVERS, Support, display_name, passive_note
from .buttons import ButtonMapper
from .drivers.ngenuity_kb import parse_hex
from .hid import HidError
from .lock import APP, Busy, DeviceLock, read_snapshot
from .manager import EXPECTED_ERRORS, Device, Manager, Session, discover
from .udev import root_script, system_group

COMMANDS = {"list", "status", "get", "set", "listen", "diag", "udev-rules", "devices"}
# open devices, or have the app do it while it has them: not while another command does (device_command)
DEVICE_COMMANDS = {"status", "get", "set", "listen"}
OPEN_SECONDS = 5.0  # how long a command waits for an app that just started to open and read the device
HANDOVER_SECONDS = 10.0  # how long a listen that gave the devices up waits for the app to take them
# for install.sh, so it makes the same decisions as the app: not in --help
HIDDEN = {"udev-group": lambda: system_group() or "", "udev-root-script": lambda: root_script(),
          "autostart": lambda mode="": autostart.install(APP_ID, mode, Config())}
COMMANDS |= set(HIDDEN)


def choose(selector: str | None):
    """The node and driver of the device -d names: the first one, its number in `hyperx-linux list`,
    or part of its name."""
    found = list(discover()[0].values())
    if not found:
        raise SystemExit("no supported HyperX device found (try: hyperx-linux list)")
    if selector is None:
        return found[0]
    if selector.isdigit() and 1 <= int(selector) <= len(found):
        return found[int(selector) - 1]
    matches = [(i, d) for i, d in found if selector.lower() in d.name.lower()]
    if not matches:
        raise SystemExit(f"no device matching {selector!r}")
    return matches[0]


def pick(selector: str | None) -> Device:
    """Open a device like the app does, and read it: a write needs what the device has now (a
    keyboard's profile, a mouse's lift-off distance, the keyboard layout)."""
    info, d = choose(selector)
    try:
        dev = Device(info, d)
    except HidError as e:
        raise SystemExit(str(e)) from None
    try:
        dev.driver.refresh()
    except EXPECTED_ERRORS as e:
        dev.close()
        raise SystemExit(f"{dev.name}: reading it failed: {e}") from None
    return dev


def current(dev: Device, c: C.Control, saved: dict):
    engine = dev.engine_for(c.id)
    if engine:
        return engine.values.get(c.id)
    return dev.driver.values.get(c.id, saved.get(c.id) if c.persist else None)


# ------------------------------------------------------------------ formatting
def fmt(control: C.Control, value) -> str:
    if value is None:
        return "—"
    if isinstance(control, C.Battery):
        b: C.BatteryValue = value
        extra = " full" if b.full else (" charging" if b.charging else "")
        volts = f" ({b.voltage_mv / 1000:.2f} V)" if b.voltage_mv else ""
        return f"{b.level}%{extra}{volts}"
    if isinstance(control, C.Toggle):
        return "on" if value else "off"
    if isinstance(control, C.Choice):
        return control.label(value)
    if isinstance(control, C.Color):
        return "#%02x%02x%02x" % tuple(value)
    if isinstance(control, C.Equalizer):
        return " ".join(f"{g:+.1f}" for g in value)
    if isinstance(control, C.DpiStages):
        return dpi.describe(value)
    if isinstance(control, C.Range) and control.unit:
        return f"{value} {control.unit}"
    if isinstance(control, (C.KeyRemap, C.ButtonMap)):
        return ", ".join(f"{k}={v}" for k, v in value.items()) or "none"
    if isinstance(control, C.KeyColors):
        return ", ".join(f"{k}={v}" for k, v in value.items()) or "none"
    if isinstance(control, C.MacroList):
        return "; ".join(f"{n}:{m.get('mode', 'once')}={m['steps']}" for n, m in value.items()) or "none"
    return str(value)


def number(text: str, usage: str) -> float:
    try:
        v = float(text)
    except ValueError:
        v = math.nan
    if not math.isfinite(v):
        raise SystemExit(usage)
    return v


def parse_color(text: str) -> tuple[int, int, int]:
    """#rrggbb, rrggbb or r,g,b with each part 0-255."""
    usage = "use #rrggbb or r,g,b with each part 0-255, e.g. #ff8000 or 255,128,0"
    t = text.strip().lstrip("#")
    if "," in t:
        parts = [p.strip() for p in t.split(",")]
        if len(parts) != 3 or not all(p.isascii() and p.isdigit() and int(p) <= 255 for p in parts):
            raise SystemExit(usage)
        return tuple(int(p) for p in parts)
    if len(t) != 6 or any(ch not in "0123456789abcdefABCDEF" for ch in t):
        raise SystemExit(usage)
    return tuple(int(t[i:i + 2], 16) for i in (0, 2, 4))


def parse(control: C.Control, args: list[str]):
    text = " ".join(args).strip()
    if isinstance(control, C.Toggle):
        if text.lower() in ("on", "1", "true", "yes"):
            return True
        if text.lower() in ("off", "0", "false", "no"):
            return False
        raise SystemExit("use on/off")
    if isinstance(control, C.Range):
        bounds = f"range is {control.min:g}..{control.max:g}"
        v = number(text, f"give a number: {bounds}")
        if not control.min <= v <= control.max:
            raise SystemExit(bounds)
        return int(v) if float(control.step).is_integer() else v
    if isinstance(control, C.Choice):
        for value, label in control.options:
            if text.lower() in (label.lower(), str(value).lower()):
                return value
        if control.unit == "s" and text.rstrip("m").isdigit():
            return int(text.rstrip("m")) * 60
        raise SystemExit("options: " + ", ".join(label for _v, label in control.options))
    if isinstance(control, C.Color):
        return parse_color(text)
    if isinstance(control, C.Action):
        return None
    if isinstance(control, C.Recorder):
        seconds = number(text or "5", "give how many seconds to record, e.g. 5")
        if seconds <= 0:
            raise SystemExit("give how many seconds to record, e.g. 5")
        return seconds
    if isinstance(control, C.KeyRemap):
        # caps=esc fn+q=media:volume-up …; "key=default" removes one, "clear" removes all
        if text.lower() == "clear":
            return {}
        delta = {}
        for item in args:
            key, sep, action = item.partition("=")
            if not sep:
                raise SystemExit("use KEY=ACTION, e.g. capslock=esc or fn+q=media:volume-up")
            fn = key.lower().startswith("fn+")
            keymap.parse_action(action)
            delta[("fn+" if fn else "") + keymap.canonical_key(key[3:] if fn else key)] = action
        return delta
    if isinstance(control, C.ButtonMap):
        # play_pause=media:next volume_up="run:playerctl next" …; "button=default" removes one, "clear" all
        if text.lower() == "clear":
            return {}
        buttons = {b for b, _l in control.buttons}
        delta = {}
        for item in args:
            button, sep, action = item.partition("=")
            button = button.strip().replace("-", "_")
            if not sep or button not in buttons:
                raise SystemExit("use BUTTON=ACTION; buttons: " + ", ".join(sorted(buttons)))
            ButtonMapper.check(action)
            delta[button] = action
        return delta
    if isinstance(control, C.KeyColors):
        # w=#00ff00 a=#00ff00 …, all=#ff0000 for every key; "key=default" removes one, "clear" all
        if text.lower() == "clear":
            return {}
        keys = {k for _layout, ks in control.layouts for k, *_g in ks}
        delta = {}
        for item in args:
            key, sep, color = item.partition("=")
            if not sep:
                raise SystemExit("use KEY=#rrggbb, e.g. w=#00ff00, or all=#ff0000")
            if color.strip().lower() != "default":
                parse_hex(color)
            targets = keys if key.lower() == "all" else {keymap.canonical_key(key)}
            delta.update({k: color.strip() for k in targets})
        return delta
    if isinstance(control, C.MacroList):
        # NAME[:once|toggle|hold]=STEPS; "NAME=" removes it, "clear" removes all
        if text.lower() == "clear":
            return {}
        head, sep, steps = text.partition("=")
        name, _, mode = head.strip().partition(":")
        if not sep or not name:
            raise SystemExit('use NAME=STEPS, e.g. copy-paste="ctrl+c, 50ms, ctrl+v" (optional NAME:hold=…)')
        if not steps.strip():
            return {name: None}
        keymap.parse_macro(steps)
        modes = [m for m, _label in C.MACRO_MODES]
        if (mode or "once") not in modes:
            raise SystemExit(f"unknown macro mode {mode!r}: use {', '.join(modes)}")
        return {name: {"steps": steps.strip(), "mode": mode or "once"}}
    if isinstance(control, C.Equalizer):
        presets = {name.lower(): list(g) for name, g in control.presets}
        if text.lower() in presets:
            return presets[text.lower()]
        usage = (f"give {len(control.bands_hz)} gains in dB or a preset: "
                 + ", ".join(n for n, _g in control.presets))
        gains = [number(x, usage) for x in args]
        if len(gains) != len(control.bands_hz):
            raise SystemExit(usage)
        return [max(control.min_db, min(control.max_db, g)) for g in gains]
    if isinstance(control, C.DpiStages):
        raise SystemExit("edit the DPI stages in the app; here use dpi (the active stage's DPI) and dpi-stage")
    raise SystemExit("this control is read-only")


# -------------------------------------------------------------------- commands
def cmd_list(_a) -> int:
    found, other = discover()
    for i, (info, d) in enumerate(found.values(), 1):
        print(f"{i}. {d.name} [{d.support.value}]  {info.usb_id}  {info.path}")
    for info in other:
        note = passive_note(info)
        print(f"-  {display_name(info)}  {info.usb_id}  {note or 'not supported yet (run: hyperx-linux diag)'}")
    if not found and not other:
        print("no HyperX device found")
    return 0


def show_status(dev: Device, saved: dict, out=print) -> int:
    """Every setting of a device this command opened, or of one the app has (remote())."""
    d = dev.driver
    out(f"{d.name} [{d.support.value}]  {dev.info.usb_id}  {dev.info.path}")
    if d.online is False:
        out("device off or out of range")
        return 1
    width = max(len(c.cli_name) for c in dev.controls)
    for c in dev.controls:
        if isinstance(c, (C.Action, C.Recorder)):
            continue  # buttons: "hyperx-linux set <name>" runs them; the app may still hold what was typed
        out(f"  {c.cli_name:{width}} {fmt(c, current(dev, c, saved))}")
    return 0


def cmd_status(a) -> int:
    dev = pick(a.device)
    try:
        saved = Config().device(dev.driver_id)
        dev.load_engines(saved)
        return show_status(dev, saved)
    finally:
        dev.close()


def find_control(dev: Device, name: str) -> C.Control:
    for c in dev.controls:
        if name in (c.cli_name, c.id):
            return c
    raise SystemExit(f"unknown control {name!r}; controls: " + ", ".join(c.cli_name for c in dev.controls))


def cmd_get(a) -> int:
    dev = pick(a.device)
    try:
        c = find_control(dev, a.control)
        saved = Config().device(dev.driver_id)
        dev.load_engines(saved)
        print(fmt(c, current(dev, c, saved)))
        return 0
    finally:
        dev.close()


def cmd_set(a) -> int:
    dev = pick(a.device)
    try:
        d = dev.driver
        cfg = Config()
        c = find_control(dev, a.control)
        if c.id in ("buttons", "button_macros"):  # performed by the app while it runs: just saved
            saved = cfg.device(d.driver_id())
            value = parse(c, a.value)
            if c.id == "buttons" and dev.buttons:  # e.g. mic-mute is for headsets, not mice
                dev.buttons.check_actions(value.values())
            if value:
                value = merged(c, saved, value)
            cfg.set_device_value(d.driver_id(), c.id, value)
            print(f"{c.cli_name}: {fmt(c, value)}  (the app does this while it runs, from its next start)")
            return 0
        if dev.audio and dev.audio.handles(c.id):  # made on this computer: nothing written to the device
            dev.audio.load_state(cfg.device(d.driver_id()))
            value = parse(c, a.value)
            dev.audio.apply(c.id, value)
            cfg.set_device_value(d.driver_id(), c.id, value)
            print(f"{c.cli_name}: {fmt(c, dev.audio.values.get(c.id, value))}")
            return 0
        if d.support == Support.EXPERIMENTAL and not (a.experimental or cfg["allow_experimental"]):
            raise SystemExit("experimental driver: pass --experimental to change settings "
                             "(nobody has confirmed this protocol on real hardware yet)")
        if not c.writable:
            raise SystemExit(f"{c.cli_name} is read-only on this device")
        if c.experimental and not (a.experimental or cfg["allow_experimental"]):
            raise SystemExit(f"{c.cli_name} isn't confirmed on this model yet: pass --experimental to use it")
        saved = cfg.device(d.driver_id())
        d.load_state(saved)
        value = parse(c, a.value)
        if isinstance(c, C.Recorder):
            print(f"recording for {value:g} s: type on the keyboard…", flush=True)
            d.apply(c.id, True)
            time.sleep(value)
            d.apply(c.id, False)
            print(d.values.get(c.id) or "nothing was typed")
            return 0
        if isinstance(c, (C.KeyRemap, C.MacroList, C.KeyColors)) and value:
            value = merged(c, saved, value)
        d.apply(c.id, value)
        if c.persist:
            cfg.set_device_value(d.driver_id(), c.id, value)
        if isinstance(c, C.KeyColors) and value and d.has("effect"):  # painted keys show in the custom effect
            d.apply("effect", "custom")
            cfg.set_device_value(d.driver_id(), "effect", "custom")
        print(f"{c.cli_name}: {fmt(c, d.values.get(c.id, value))}")
        if d.held(c.id):
            print(held_note(d), file=sys.stderr)
        return 0
    finally:
        dev.close()


def merged(c: C.Control, saved: dict, change: dict) -> dict:
    """A control that maps keys, buttons or macro names: its saved entries with these changed or removed."""
    return {k: v for k, v in {**(saved.get(c.id) or {}), **change}.items() if v is not None and v != "default"}


def held_note(d) -> str:
    """For a setting the device keeps only while it is re-sent: this command sends it once and exits."""
    note = (f"note: the {d.name} shows this only while it is re-sent and goes back to its own setting in a "
            "moment. It is saved: the app keeps it while it runs (hyperx-linux --background)")
    if d.has("save_lighting"):
        note += ", or store it on the keyboard: hyperx-linux set save-lighting"
    return note + "."


class GaveWay(Exception):
    """A listen let the devices go, as the app waits for them: it goes on through the app."""


def event_line(controls: dict[str, C.Control], key: str, value) -> str:
    text = fmt(controls[key], value) if key in controls else str(value)
    return f"{time.strftime('%H:%M:%S')} {key}: {text}"


def cmd_listen(a) -> int:
    dev = pick(a.device)
    d = dev.driver
    controls = {c.id: c for c in d.controls}
    d.set_notifier(lambda key, value: print(event_line(controls, key, value), flush=True))
    if not a.resumed:
        print(f"listening to {d.name} (Ctrl+C to stop)…", flush=True)
    try:
        while not dev.node.closed:
            time.sleep(0.5)
            if a.lock.wanted():  # the app started: it would wait for as long as this runs
                raise GaveWay
    except KeyboardInterrupt:
        pass
    finally:
        dev.close()
    return 0


# ------------------------------------------------- the same, in the running app
def app_session(manager: Manager, selector: str | None) -> Session:
    """pick() in the app: its session for that device, read at least once."""
    info, d = choose(selector)
    key = info.usb_path or info.path
    deadline = time.monotonic() + OPEN_SECONDS
    while True:
        session = next((s for s in manager.list() if s.key == key), None)
        if session:
            session.ready.wait(max(0.0, deadline - time.monotonic()))
            return session
        if key in manager.errors:
            raise SystemExit(f"{d.name}: the app can't open it: {manager.errors[key]}")
        if time.monotonic() >= deadline:
            raise SystemExit(f"{d.name}: the app hasn't opened it yet: run this again in a moment")
        time.sleep(0.1)


def app_set(s: Session, c: C.Control, words: list[str], out) -> int:
    """cmd_set in the app: its session writes the value, saves it and keeps it (no note for a held one)."""
    if not c.writable:
        raise SystemExit(f"{c.cli_name} is read-only on this device")
    if not s.can_write(c):
        raise SystemExit(f"{c.cli_name}: nobody has confirmed this on real hardware yet. While the app runs "
                         "its preferences decide: turn on “Allow experimental drivers” there")
    value = parse(c, words)
    if isinstance(c, C.Recorder):
        out(f"recording for {value:g} s: type on the keyboard…")
        s.set_and_wait(c.id, True)
        time.sleep(value)
        s.set_and_wait(c.id, False)
        out(s.values.get(c.id) or "nothing was typed")
        return 0
    if isinstance(c, (C.KeyRemap, C.ButtonMap, C.MacroList, C.KeyColors)) and value:
        value = merged(c, s.manager.config.device(s.driver_id), value)
    s.set_and_wait(c.id, value)
    if isinstance(c, C.KeyColors) and value and s.driver.has("effect"):  # painted keys show in the custom effect
        s.set_and_wait("effect", "custom")
    out(f"{c.cli_name}: {fmt(c, s.values.get(c.id, value))}")
    return 0


def app_listen(s: Session, connection: ipc.Connection, resumed: bool) -> int:
    controls = {c.id: c for c in s.controls}
    events: queue.SimpleQueue = queue.SimpleQueue()
    unwatch = s.manager.watch(lambda session, key, value:
                              events.put((key, value)) if session is s and key != "error" else None)
    try:
        if not resumed:
            connection.out(f"listening to {s.name} (Ctrl+C to stop)…")
        while not s.closed and not connection.gone:
            try:
                connection.out(event_line(controls, *events.get(timeout=0.5)))
            except queue.Empty:
                pass
    finally:
        unwatch()
    return 0


def remote(manager: Manager, request: dict, connection: ipc.Connection) -> int:
    """A status, get, set or listen that found the app holding the devices (device_command): the app
    does it here, on a thread of its own, with the device as its session has it. Reads show what the
    session read last, writes go through its worker like the window's, and are saved."""
    cmd, selector, name = request.get("cmd"), request.get("device"), request.get("control")
    words = request.get("value") or []
    try:
        if (cmd not in DEVICE_COMMANDS or not isinstance(selector, (str, type(None)))
                or (cmd in ("get", "set") and not isinstance(name, str))
                or not isinstance(words, list) or not all(isinstance(w, str) for w in words)):
            raise SystemExit("this hyperx-linux and the running HyperX Linux app are different versions: "
                             "quit the app and start it again")
        s = app_session(manager, selector)
        if cmd == "status":
            return show_status(s, manager.config.device(s.driver_id), connection.out)
        if cmd == "listen":
            return app_listen(s, connection, bool(request.get("resumed")))
        c = find_control(s, name)
        if cmd == "set":
            return app_set(s, c, words, connection.out)
        connection.out(fmt(c, current(s, c, manager.config.device(s.driver_id))))
        return 0
    except SystemExit as e:  # how choose(), find_control() and parse() say no
        connection.err(str(e.code))
        return 1
    except EXPECTED_ERRORS as e:
        connection.err(error_text(e))
        return 1


def device_command(a) -> int:
    """status, get, set, listen: with the devices while nobody has them, through the app while it has
    them (ipc.py). A listen that has them gives them to an app that starts, and goes on through it."""
    request = {k: v for k, v in vars(a).items() if k != "fn"}
    a.lock, a.resumed = DeviceLock(f"hyperx-linux {a.cmd}"), False
    handover = 0.0  # until when the app a listen gave way to may still be taking the devices
    while True:
        try:
            with a.lock:
                return a.fn(a)
        except GaveWay:
            a.resumed = request["resumed"] = True  # no second "listening to …" line
            handover = time.monotonic() + HANDOVER_SECONDS
            while a.lock.wanted() and time.monotonic() < handover:
                time.sleep(0.1)
            continue
        except Busy as e:
            if e.holder == APP:
                try:
                    code = ipc.ask(os.path.dirname(e.path), request, lambda text: print(text, flush=True),
                                   lambda text: print(text, file=sys.stderr))
                except ipc.Gone:
                    raise SystemExit("the HyperX Linux app quit before this was done") from None
                except KeyboardInterrupt:
                    if a.cmd != "listen":
                        raise
                    return 0  # as cmd_listen ends
                if code is not None:
                    return code
            if time.monotonic() >= handover:
                raise
        time.sleep(0.1)  # the app has the devices and is about to answer


def error_text(e: Exception) -> str:
    return f"error: {e.args[0] if isinstance(e, KeyError) and e.args else e}"


def cmd_diag(a) -> int:
    from .diag import report
    try:
        with DeviceLock("hyperx-linux diag"):
            print(report(probe=a.probe))
    except Busy as e:  # descriptors come from sysfs, values from what the app keeps: still worth a report
        print(report(probe=a.probe, skip_reads=f"{e} is using the devices",
                     app=read_snapshot(e) if e.holder == APP else None))
    return 0


def cmd_udev(a) -> int:
    from .udev import OPT_OUTS, RULES_PATH, installed, left_out, rules
    kept = frozenset() if a.all else left_out(installed())
    if kept:
        print(f"Leaving out {', '.join(o for o in OPT_OUTS if o in kept)}, as {RULES_PATH} does "
              f"(--all puts it back)", file=sys.stderr)
    asked = {o for o in OPT_OUTS if getattr(a, "no_" + o.replace("-", "_"))}
    print(rules(group=a.group, leave_out=kept | asked), end="")
    return 0


def cmd_devices(a) -> int:
    from .udev import supported_table
    print(supported_table(markdown=a.markdown), end="")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="hyperx-linux", description="Control HyperX peripherals on Linux.")
    ap.add_argument("--version", action="version", version=f"hyperx-linux {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="devices that are plugged in").set_defaults(fn=cmd_list)
    p = sub.add_parser("status", help="read every setting")
    p.add_argument("-d", "--device", help="number from 'list' or part of the name")
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser("get", help="read one setting")
    p.add_argument("control")
    p.add_argument("-d", "--device")
    p.set_defaults(fn=cmd_get)
    p = sub.add_parser("set", help="change one setting, e.g. 'set sidetone on', 'set eq bass'")
    p.add_argument("control")
    p.add_argument("value", nargs="*")
    p.add_argument("-d", "--device")
    p.add_argument("--experimental", action="store_true", help="allow writes with an experimental driver")
    p.set_defaults(fn=cmd_set)
    p = sub.add_parser("listen", help="print events (buttons, battery, mute) as they happen")
    p.add_argument("-d", "--device")
    p.set_defaults(fn=cmd_listen)
    p = sub.add_parser("diag", help="report to attach to a GitHub issue")
    p.add_argument("--probe", action="store_true",
                   help="also run the read commands of experimental drivers")
    p.set_defaults(fn=cmd_diag)
    p = sub.add_parser("udev-rules", help="print udev rules for every supported device")
    p.add_argument("--group", help="also grant access to this group (systems without systemd-logind)")
    p.add_argument("--no-uinput", action="store_true",
                   help="leave out /dev/uinput (button actions that type keys, passing remapped devices on)")
    p.add_argument("--no-keyboard-interface", action="store_true",
                   help="leave out the keyboards whose lighting goes through the node that also carries "
                        "their key presses (Alloy Origins, Origins 60/65, Elite 2)")
    p.add_argument("--all", action="store_true",
                   help="grant everything again, even what the installed rules leave out")
    p.set_defaults(fn=cmd_udev)
    p = sub.add_parser("devices", help="table of supported models")
    p.add_argument("--markdown", action="store_true")
    p.set_defaults(fn=cmd_devices)
    if argv[:1] and argv[0] in HIDDEN:
        out = HIDDEN[argv[0]](*argv[1:])
        if out is not None:
            print(out)
        return 0
    a = ap.parse_args(argv)
    try:
        return device_command(a) if a.cmd in DEVICE_COMMANDS else a.fn(a)
    except Busy as e:
        if e.holder == APP:  # one from before commands went through it, or one that is starting or quitting
            raise SystemExit("the HyperX Linux app is running and doesn't take commands: change settings "
                             "there, or quit it (tray menu → Quit) and run this again") from None
        raise SystemExit(f"{e} is using the devices: run this again when it ends") from None
    except EXPECTED_ERRORS as e:  # the device or a value said no: a message, not a traceback (a bug keeps one)
        print(error_text(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


__all__ = ["COMMANDS", "DRIVERS", "main"]
