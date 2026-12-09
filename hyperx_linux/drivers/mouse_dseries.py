"""NGENUITY 2 "D-series" mice: Pulsefire Dart, Pulsefire Haste Wireless, Pulsefire FPS Pro (rev. CD).

64-byte output reports without a report id ([0] = opcode). Accepted commands come back as an echo
of the request with the read fields filled in; errors as <first 3 bytes> 02 EC <code>
(code 5 through the receiver = mouse asleep or out of range). The Haste Wireless answers every write
with that frame: code AC = accepted, 00 = refused. Writes D0-DF only change RAM;
DE (save to EEPROM) is never sent. Full notes: docs/devices/mice.md
"""
from __future__ import annotations

import threading

from .. import dpi
from ..controls import Battery, BatteryValue, Choice, Color, DpiStages, Group, Range
from . import mouse_layouts
from .base import Driver, Kind, Support

POLLING = {0: 125, 1: 250, 2: 500, 3: 1000}
ERR_LINK_DOWN = 0x05
ACK = 0xAC  # Haste Wireless: "<op> <sub> <index> 02 EC AC" = the write was accepted
EVENT = 0xFF


class DSeriesMouse(Driver):
    kind = Kind.MOUSE
    poll_seconds = 30.0
    dpi_unit = 50  # DPI per step in D3 02 / 53
    polling_offset = 52  # polling code inside the 50 03 config dump
    live_color_reverts = False  # True: the mouse falls back to its saved effect after ~2 s
    held_controls = frozenset({"color", "brightness"})  # only while live_color_reverts: keepalive_seconds
    has_lift_off = False
    host_buttons = True  # remaps and macros happen on the computer (buttons.py); D4/D5/D6 are never sent

    @classmethod
    def match_interface(cls, info):
        # vendor collection with 64-byte input/output reports and no report id
        return super().match_interface(info) and info.descriptor.report_size("out", 0) == 64

    def __init__(self, node, notify):
        super().__init__(node, notify)
        self._color: tuple[int, int, int] | None = None  # the session worker's only, as _brightness
        self._brightness = 100
        # the DPI state, written by the session worker (_read_dpi) and by the node's reader thread
        # (handle_input: FF 03, the DPI button): read and written under _dpi_lock, which is never held across
        # a command or set_value(). _dpi_seq counts the changes
        self._dpi_lock = threading.Lock()
        self._dpi_seq = 0
        self._mask = 0x1F
        self._active = 0
        self._dpis: list[int] = []  # DPI of each stage, from the last 53 read
        # the five stages of the last 53 read, as in "dpi_stages" without "active"; replaced whole, never
        # changed in place
        self._stages: list[dict] | None = None
        c = self.control("dpi_stages")
        # narrowed to the range the mouse reports in 53; the session worker's only
        self._range = (c.min, c.max)
        # the battery as (level, power state, millivolts), written by the session worker (_read_battery: 51)
        # and by the node's reader thread (handle_input: the power byte of FF 03): read and written under
        # _battery_lock, which is never held across a command or set_value(). _battery_seq counts the changes.
        # None until 51 is read: FF 03 has no level
        self._battery_lock = threading.Lock()
        self._battery_seq = 0
        self._battery: tuple[int, int, int | None] | None = None

    @property
    def keepalive_seconds(self):
        return 0.5 if self.live_color_reverts else None

    # ------------------------------------------------------------- transport
    def _cmd(self, *data: int) -> bytes | None:
        """Send one command and return its echo; None on error frames or timeout."""
        pkt = bytes(data) + bytes(64 - len(data))
        reply = self.node.request(lambda: self.node.write(b"\x00" + pkt),
                                  lambda r: len(r) >= 6 and r[:3] == pkt[:3], timeout=1.0)
        if reply is None:
            return None
        if reply[3] == 0x02 and reply[4] == 0xEC and reply[5] != ACK:
            if reply[5] == ERR_LINK_DOWN and self.wireless:
                self.set_online(False)
            return None
        return reply

    # ----------------------------------------------------------------- reads
    def refresh(self) -> None:
        if self.wireless:
            link = self._cmd(0x46)
            self.set_online(bool(link and link[3] == 0x01 and link[4] == 0x01))
            if not self.online:
                return
        self._read_battery()
        self._read_dpi()
        cfg = self._cmd(0x50, 0x03)
        if cfg and cfg[self.polling_offset] in POLLING:
            self.set_value("polling", POLLING[cfg[self.polling_offset]])
        led = self._cmd(0x52, 0x00, 0x00)
        if led:
            self._brightness = min(100, led[7])
            self.set_value("brightness", self._brightness)
            if led[4] >> 4 == 0:  # static effect: the colour is meaningful
                self._color = (led[8], led[9], led[10])
                self.set_value("color", self._color)

    def poll(self) -> None:
        if self.wireless:
            link = self._cmd(0x46)
            self.set_online(bool(link and link[3] == 0x01 and link[4] == 0x01))
            if not self.online:
                return
        self._read_battery()

    def _read_battery(self) -> None:
        with self._battery_lock:
            seq = self._battery_seq
        r = self._cmd(0x51, 0x00, 0x00)
        if r is None or r[4] == 0xFF:
            return
        mv = (r[7] | r[8] << 8) if self.battery_mv else 0
        with self._battery_lock:
            old = self._battery
            # unless an FF 03 event gave the power state after this read was sent: that event is newer than
            # the reply, so its power state stays
            power = old[1] if old is not None and self._battery_seq != seq else r[5]
            voltage = mv if 2500 < mv < 5000 else (old[2] if old is not None else None)
            self._battery = (r[4], power, voltage)
            self._battery_seq += 1
        self._publish_battery()

    battery_mv = False  # Dart reports millivolts in [7..8]
    charging_codes = (1,)  # power state byte of 51 / FF 03
    full_codes = (2,)

    def _publish_battery(self) -> None:
        """Show the battery. As _publish_dpi(): set_value() runs without the lock, and a thread that the other's
        change overtook meanwhile shows the battery again, so what is shown last is the battery as held."""
        while True:
            with self._battery_lock:
                seq, battery = self._battery_seq, self._battery
            if battery is None:
                return
            level, power, voltage = battery
            self.set_value("battery", BatteryValue(level=level, charging=power in self.charging_codes,
                                                   full=power in self.full_codes, voltage_mv=voltage))
            with self._battery_lock:
                if self._battery_seq == seq:
                    return

    def _read_dpi(self) -> None:
        """53 00 00: the whole stage table (NGENUITY's Sensor page), lift-off on the Haste Wireless."""
        with self._dpi_lock:
            seq = self._dpi_seq
        r = self._cmd(0x53, 0x00, 0x00)
        if not r or r[4] >= 5:
            return
        unit = self.dpi_unit
        lo, hi = (r[6] | r[7] << 8) * unit, (r[8] | r[9] << 8) * unit
        c = self.control("dpi_stages")
        self._range = (max(c.min, lo), min(c.max, hi)) if 0 < lo < hi else (c.min, c.max)
        dpis = [(r[12 + 2 * i] | r[13 + 2 * i] << 8) * unit for i in range(5)]
        stages = [{"enabled": bool(r[5] >> i & 1), "dpi": dpis[i],
                   "color": (r[22 + 3 * i], r[23 + 3 * i], r[24 + 3 * i])} for i in range(5)]
        with self._dpi_lock:
            # unless an FF 03 event gave the stage after this read was sent (the DPI button moved it): that
            # event is newer than the reply, so its stage stays
            if self._dpi_seq == seq:
                self._active = r[4]
            self._mask, self._dpis, self._stages = r[5], dpis, stages
            self._dpi_seq += 1
        self._publish_dpi()
        if self.has_lift_off and r[37] in (1, 2):
            self.set_value("lift_off", r[37])

    def _dpi_table(self) -> dict | None:
        """The stage table as last read, with the stage that is active now; None before the first read."""
        with self._dpi_lock:
            return None if self._stages is None else {"active": self._active, "stages": self._stages}

    def _publish_dpi(self) -> None:
        """Show the DPI state. Both threads end their change here. set_value() calls the app, so it runs
        without the lock; a thread that the other's change overtook meanwhile shows the state again, so
        what is shown last is the state."""
        while True:
            with self._dpi_lock:
                seq, active, dpis, stages = self._dpi_seq, self._active, self._dpis, self._stages
            if stages is not None:
                self.set_value("dpi_stages", {"active": active, "stages": stages})
            self.set_value("dpi_stage", active + 1)
            if dpis:
                self.set_value("dpi", dpis[active])
            with self._dpi_lock:
                if self._dpi_seq == seq:
                    return

    # ---------------------------------------------------------------- writes
    def apply(self, control_id: str, value) -> None:
        if control_id == "polling":
            code = next(c for c, hz in POLLING.items() if hz == int(value))
            if self._cmd(0xD0, 0x00, 0x00, 0x01, code):
                self.set_value("polling", int(value))
        elif control_id == "dpi_stage":
            stage = int(value) - 1
            with self._dpi_lock:
                mask = self._mask
            if not mask >> stage & 1:
                raise ValueError(f"DPI stage {value} is disabled on the mouse")
            self._cmd(0xD3, 0x00, 0x00, 0x01, stage)
            self._read_dpi()
        elif control_id == "dpi":
            lo, hi = self._range
            steps = max(lo, min(hi, int(value))) // self.dpi_unit
            with self._dpi_lock:
                active = self._active
            self._cmd(0xD3, 0x02, active, 0x02, steps & 0xFF, steps >> 8)
            self._read_dpi()
        elif control_id == "dpi_stages":
            self._write_stages(value)
        elif control_id == "lift_off" and self.has_lift_off:
            v = 2 if int(value) == 2 else 1
            self._cmd(0xD3, 0x05, 0x00, 0x01, v, v)
            self._read_dpi()
        elif control_id == "color":
            self._color = tuple(int(c) for c in value)
            self._send_led()
            self.set_value("color", self._color)
        elif control_id == "brightness":
            self._brightness = max(0, min(100, int(value)))
            self._send_led()
            self.set_value("brightness", self._brightness)
        else:
            raise KeyError(control_id)

    def _write_stages(self, value) -> None:
        """Write what changed in the stage table, in an order the firmware accepts, then read it back.
        A stage takes DPI and colour only while enabled, and only an enabled stage can be the active one;
        D3 01 makes the first enabled stage active (Haste Wireless, on hardware). So: enable, DPI and
        colour, move the active stage, disable, then set the active stage again after that D3 01."""
        old = self._dpi_table()
        if old is None:
            self._read_dpi()
            old = self._dpi_table()
            if old is None:
                raise ValueError("the DPI stages have not been read from the mouse yet")
        new = dpi.checked(self.control("dpi_stages"), value, *self._range)
        before, after = dpi.mask(old), dpi.mask(new)
        both = before | after
        unit = self.dpi_unit
        cmds = []
        if both != before:
            cmds.append((0xD3, 0x01, 0x00, 0x01, both))
        for i, (o, n) in enumerate(zip(old["stages"], new["stages"], strict=True)):
            if not both >> i & 1:
                continue  # disabled before and after: the mouse refuses writes to it
            steps = n["dpi"] // unit
            if steps != o["dpi"] // unit:
                cmds.append((0xD3, 0x02, i, 0x02, steps & 0xFF, steps >> 8))
            if tuple(n["color"]) != tuple(o["color"]):
                cmds.append((0xD3, 0x03, i, 0x03, *n["color"]))
        select = (0xD3, 0x00, 0x00, 0x01, new["active"])
        if new["active"] != old["active"] or both != before:
            cmds.append(select)  # also before disabling: the active stage never goes away under the mouse
        if after != both:
            cmds += [(0xD3, 0x01, 0x00, 0x01, after), select]
        refused = next((cmd for cmd in cmds if self._cmd(*cmd) is None), None)  # stops at the first refusal
        self._read_dpi()
        if refused is not None and self.online is not False:
            raise ValueError("the mouse refused the DPI stage change (%02X %02X)" % refused[:2])

    led_zone = 0x20  # 00 logo, 10 scroll wheel, 20 both

    def _send_led(self) -> None:
        if self._color is None or self.online is False:
            return
        r, g, b = self._color
        self._cmd(0xD2, self.led_zone, 0x00, 0x08, r, g, b, r, g, b, self._brightness, 0x00)

    @property
    def streaming(self) -> bool:
        return self.live_color_reverts and self._color is not None

    def keepalive(self) -> None:
        if self.live_color_reverts:
            self._send_led()

    # ---------------------------------------------------------------- events
    def handle_input(self, report: bytes) -> None:
        if len(report) >= 5 and report[0] == EVENT and report[1] == 0x03:
            if self.wireless:
                self.set_online(report[4] != 0)
            if report[4]:
                # the DPI button is handled by the firmware: follow it, so the next DPI write goes to
                # the stage that is live. Runs on the reader thread, so no request here: use the last read.
                if report[2] < 5:
                    with self._dpi_lock:
                        self._active = report[2]
                        self._dpi_seq += 1
                    self._publish_dpi()
                with self._battery_lock:
                    old = self._battery
                    if old is not None:  # the level comes from 51 only
                        self._battery = (old[0], report[3], old[2])
                        self._battery_seq += 1
                if old is not None:
                    self._publish_battery()


def dseries_controls(lift_off: bool, battery: bool, step: int, low: int):
    """step: DPI per unit of D3 02 / 53 (50 on the Dart, 100 on the Haste Wireless); low: the lowest DPI.
    The slider has NGENUITY's stops up to the sensor's 16000, starting at the lowest DPI (as NGENUITY's
    Haste 3 configuration: 100, 400, 800, …)."""
    stops = (low, *(s for s in dpi.STOPS[1:] if s <= 16000))  # the first stop is the lowest DPI
    ctrls = [Battery("battery", "Battery", Group.BATTERY)] if battery else []
    ctrls += [
        Range("dpi", "DPI", Group.PERFORMANCE, "Current DPI stage", min=low, max=16000, step=step),
        Choice("dpi_stage", "DPI stage", Group.PERFORMANCE, options=tuple((i, str(i)) for i in range(1, 6))),
        DpiStages("dpi_stages", "DPI stages", Group.PERFORMANCE, min=low, max=16000, step=step,
                  stops=stops, palette=dpi.PALETTE),
        Choice("polling", "Polling rate", Group.PERFORMANCE,
               options=tuple((hz, f"{hz} Hz") for hz in POLLING.values())),
    ]
    if lift_off:
        ctrls.append(Choice("lift_off", "Lift-off distance", Group.PERFORMANCE, options=((1, "1 mm"), (2, "2 mm"))))
    ctrls += [
        Color("color", "Color", Group.LIGHTING, persist=True),
        Range("brightness", "Brightness", Group.LIGHTING, min=0, max=100, step=1, unit="%"),
    ]
    return tuple(ctrls)


DART_SOURCES = ("https://github.com/santeri3700/hyperx_pulsefire_dart_reverse_engineering",
                "https://github.com/Kota0674/pulsedart")


class Dart(DSeriesMouse):
    name = "HyperX Pulsefire Dart"
    support = Support.COMMUNITY
    wireless = True
    ids = ((0x0951, 0x16E1, "2.4 GHz dongle"), (0x03F0, 0x068E, "2.4 GHz dongle"))
    interfaces = (2,)
    battery_mv = True
    charging_codes = (1, 2)  # 2: powered through another path (ChargePlay/Qi)
    full_codes = (3,)
    controls = dseries_controls(lift_off=False, battery=True, step=50, low=200)
    sources = DART_SOURCES
    art = mouse_layouts.DART


class DartCable(Dart):
    name = "HyperX Pulsefire Dart (USB cable)"
    wireless = False
    ids = ((0x0951, 0x16E2, "USB cable"), (0x03F0, 0x088E, "USB cable"))
    interfaces = (1,)


class HasteWireless(DSeriesMouse):
    name = "HyperX Pulsefire Haste Wireless"
    support = Support.VERIFIED  # tested on hardware through its 2.4 GHz receiver
    wireless = True
    ids = ((0x03F0, 0x028E, "2.4 GHz dongle"),)
    interfaces = (2,)
    dpi_unit = 100
    polling_offset = 53
    live_color_reverts = True
    has_lift_off = True
    led_zone = 0x00
    controls = dseries_controls(lift_off=True, battery=True, step=100, low=100)  # 53 [6..7] = 1
    art = mouse_layouts.HASTE_WIRELESS
    sources = ("https://github.com/evan-razzaque/open-pulsefire-haste",)


class HasteWirelessCable(HasteWireless):
    name = "HyperX Pulsefire Haste Wireless (USB cable)"
    support = Support.COMMUNITY  # same commands, but not tried over the cable yet
    wireless = False
    ids = ((0x03F0, 0x048E, "USB cable"),)


class FPSProCD(Driver):
    """FPS Pro revision 'CD': D-series opcodes, but the mouse sends no echo, so nothing is readable."""

    name = "HyperX Pulsefire FPS Pro"
    kind = Kind.MOUSE
    support = Support.EXPERIMENTAL
    ids = ((0x0951, 0x1729, "rev. CD"), (0x03F0, 0x0693, "rev. CD"))
    interfaces = (2,)
    keepalive_seconds = 0.25  # NGENUITY streams the colour at 12-16 Hz
    held_controls = frozenset({"color"})
    controls = (
        Choice("polling", "Polling rate", Group.PERFORMANCE, readable=False, persist=True,
               options=tuple((hz, f"{hz} Hz") for hz in POLLING.values())),
        Color("color", "Color", Group.LIGHTING, readable=False, persist=True),
    )
    sources = ("https://gitlab.com/CalcProgrammer1/OpenRGB/-/issues/4250",)

    @classmethod
    def match_interface(cls, info):
        return super().match_interface(info) and info.descriptor.report_size("out", 0) == 64

    def __init__(self, node, notify):
        super().__init__(node, notify)
        self._color = None

    def _send(self, *data: int) -> None:
        self.node.send(b"\x00" + bytes(data) + bytes(64 - len(data)))

    def apply(self, control_id, value):
        if control_id == "polling":
            code = next(c for c, hz in POLLING.items() if hz == int(value))
            self._send(0xD0, 0x00, 0x00, 0x01, code)
            self.set_value("polling", int(value))
        elif control_id == "color":
            self._color = tuple(int(c) for c in value)
            self.keepalive()
            self.set_value("color", self._color)
        else:
            raise KeyError(control_id)

    @property
    def streaming(self) -> bool:
        return self._color is not None

    def keepalive(self):
        if self._color:
            r, g, b = self._color
            self._send(0xD8, 0x00, 0x00, 0x06, r, g, b, r, g, b, 0x64)  # wheel + logo


MODELS = (Dart, DartCable, HasteWireless, HasteWirelessCable, FPSProCD)
