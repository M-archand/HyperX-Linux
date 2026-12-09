"""Driver tests with replies taken from published captures (see docs/devices/*.md)."""
import threading
import unittest

from hyperx_linux import controls as C
from hyperx_linux.controls import BatteryValue
from hyperx_linux.drivers import DRIVERS
from hyperx_linux.drivers.headset_66 import CloudIIIWireless
from hyperx_linux.drivers.headset_ffbb import CloudStinger2Wireless
from hyperx_linux.drivers.headset_misc import CloudAlpha2Wireless, CloudIIIWired
from hyperx_linux.drivers.keyboards import AlloyEliteRGB, AlloyOriginsCore, AlloyRise75
from hyperx_linux.drivers.ngenuity_kb import AlloyElite2, AlloyOrigins, AlloyOrigins60
from hyperx_linux.drivers.mouse_dseries import Dart
from hyperx_linux.drivers.mouse_universal import Haste2Wireless
from tests.fakes import FakeNode, Recorder

SAMPLE = {
    C.Toggle: True, C.Range: None, C.Choice: None, C.Color: (255, 128, 0), C.Equalizer: None,
}


def sample_value(c):
    if isinstance(c, C.Range):
        return c.min
    if isinstance(c, C.Choice):
        return c.options[0][0]
    if isinstance(c, C.Equalizer):
        return [0.0] * len(c.bands_hz)
    return SAMPLE.get(type(c))


def frame(*data, size=64):
    return bytes(data).ljust(size, b"\0")


PRESS = frame(0xFF, 0x03, 0x04, 0x00, 0x01, 0x00, 0x00, 0x20)  # FF 03: stage 5, awake, DPI button


class Smoke(unittest.TestCase):
    def test_every_driver_survives_a_silent_device(self):
        for d in DRIVERS:
            with self.subTest(driver=d.__name__):
                drv = d(FakeNode(lambda pkt: None), Recorder())
                drv.refresh()
                drv.poll()
                for c in d.controls:
                    if not c.writable or isinstance(c, (C.Battery, C.Info)):
                        continue
                    try:
                        drv.apply(c.id, sample_value(c))
                    except ValueError:
                        pass  # "not read yet" is a valid answer from a silent device
                drv.keepalive()

    def test_controls_are_unique_and_declared(self):
        for d in DRIVERS:
            with self.subTest(driver=d.__name__):
                ids = [c.id for c in d.controls]
                self.assertEqual(len(ids), len(set(ids)))
                self.assertTrue(d.ids and d.name and d.sources)


def universal(replies):
    """Universal protocol responder: replies[(cmd, sub)] for reads, ACK for everything else."""
    def respond(pkt):
        if (pkt[0], pkt[1]) in replies:
            return frame(pkt[0] + 1, pkt[1], *replies[(pkt[0], pkt[1])])
        ack = bytearray(64)
        ack[0:2] = b"\xff\x01"
        ack[14], ack[15], ack[16] = pkt[0], pkt[1], 0
        return bytes(ack)
    return respond


class Haste2(unittest.TestCase):
    # 33 02 from ngenuity-linux-cli: 1000 Hz, stages 0-3, active stage 1 (800 DPI)
    DPI = bytes.fromhex("080f0107 00ff0000 0f000000 ff1f00ff ff003f00 00ff00".replace(" ", ""))
    BATTERY = bytes.fromhex("36001a00000f0100")  # 54 %, 26 C, 3840 mV

    def setUp(self):
        self.node = FakeNode(universal({(0x52, 0x01): b"\x01", (0x32, 0x02): self.DPI,
                                        (0x50, 0x02): self.BATTERY, (0x40, 0x02): b"\x82",
                                        (0x36, 0x02): b"\x00\x00\x00\x00\x00"}))
        self.d = Haste2Wireless(self.node, Recorder())
        self.d.refresh()

    def test_reads(self):
        v = self.d.values
        self.assertEqual(v["polling"], 1000)
        self.assertEqual(v["dpi_stage"], 2)
        self.assertEqual(v["dpi"], 800)
        self.assertEqual(v["battery"], BatteryValue(54, False, False, 3840))
        self.assertEqual(v["brightness"], 51)
        self.assertEqual(v["lift_off"], 1)

    def test_dpi_is_read_modify_write_in_slot_0(self):
        self.d.apply("dpi", 1600)
        w = [p for p in self.node.written if p[:2] == b"\x32\x01"][-1]
        self.assertEqual(w[2:4], b"\x00\x00")  # slot 0 = RAM
        self.assertEqual(w[4:7], b"\x08\x0f\x01")  # polling, mask and active stage preserved
        self.assertEqual(w[7 + 5 * 1], 1600 // 50 - 1)
        self.assertEqual(w[7:12], bytes.fromhex("0700ff0000"))  # stage 0 untouched

    def test_polling(self):
        self.d.apply("polling", 500)
        w = [p for p in self.node.written if p[:2] == b"\x32\x01"][-1]
        self.assertEqual(w[4], 0x10)

    def test_never_writes_flash_slot(self):
        for cid, value in (("dpi", 400), ("polling", 250), ("brightness", 10), ("lift_off", 2), ("color", (1, 2, 3))):
            self.d.apply(cid, value)
        for p in self.node.written:
            if p[0] in (0x32, 0x36, 0x40) and p[1] == 0x01:
                self.assertEqual(p[2:4], b"\x00\x00", p[:8].hex())
            self.assertNotIn(p[0], (0x10 if p[1] == 0x02 else -1, 0x12, 0x30, 0xF0, 0xFA, 0xFC))


class DartMouse(unittest.TestCase):
    def setUp(self):
        def respond(pkt):
            if pkt[0] == 0x00:
                pkt = pkt[1:]
            if pkt[0] == 0x46:
                return frame(0x46, 0, 0, 0x01, 0x01)
            if pkt[0] == 0x51:  # 60 %, charging, 3983 mV (santeri3700 capture)
                return frame(0x51, 0, 0, 0x03, 0x3C, 0x01, 0x0F, 0x8F, 0x0F)
            if pkt[0] == 0x53:
                r = bytearray(frame(0x53, 0, 0, 0x21, 0x01, 0x1F))
                for i, steps in enumerate((16, 20, 30, 60, 320)):
                    r[12 + 2 * i], r[13 + 2 * i] = steps & 0xFF, steps >> 8
                return bytes(r)
            return frame(*pkt[:12])  # echo
        self.node = FakeNode(respond)
        self.d = Dart(self.node, Recorder())
        self.d.refresh()

    def test_reads(self):
        self.assertEqual(self.d.values["battery"], BatteryValue(60, True, False, 3983))
        self.assertEqual(self.d.values["dpi"], 1000)  # stage 1 = 20 steps of 50

    def test_writes_without_report_id_and_unit_50(self):
        self.d.apply("dpi", 3200)
        w = [p for p in self.node.written if p[1] == 0xD3 and p[2] == 0x02][-1]
        self.assertEqual(w[0], 0x00)  # no report id
        self.assertEqual(w[1:7], bytes([0xD3, 0x02, 0x01, 0x02, 64, 0]))
        # a DPI write never saves or uploads lighting
        self.assertFalse(any(p[1] in (0xD9, 0xDA, 0xDB, 0xDE) for p in self.node.written))

    def test_dpi_button_moves_the_active_stage(self):
        # FF 03: stage 3 (0-based), on battery, awake, DPI button bit
        self.d.handle_input(frame(0xFF, 0x03, 0x03, 0x00, 0x01, 0x00, 0x00, 0x20))
        self.assertEqual(self.d.values["dpi_stage"], 4)
        self.assertEqual(self.d.values["dpi"], 3000)  # stage 4 = 60 steps of 50, from the last 53 read
        self.d.apply("dpi", 3200)
        w = [p for p in self.node.written if p[1] == 0xD3 and p[2] == 0x02][-1]
        self.assertEqual(w[3], 0x03, "the write goes to the stage the button selected")


class DSeriesBattery(unittest.TestCase):
    """The session worker reads 51 while the reader thread takes the power state of FF 03."""

    def setUp(self):
        self.reply = [60, 0x00]  # level and power state of the next 51 reply
        self.during_51 = None  # runs once, when the mouse has made its 51 reply and before the worker has it

        def respond(pkt):
            if pkt[0] == 0x00:
                pkt = pkt[1:]
            if pkt[0] == 0x46:
                return frame(0x46, 0, 0, 0x01, 0x01)
            if pkt[0] == 0x51:  # 3983 mV
                reply = frame(0x51, 0, 0, 0x03, *self.reply, 0x0F, 0x8F, 0x0F)
                hook, self.during_51 = self.during_51, None
                if hook:
                    hook()
                return reply
            return frame(*pkt[:12])  # echo
        self.d = Dart(FakeNode(respond), Recorder())
        self.d.refresh()

    def on_thread(self, fn):
        t = threading.Thread(target=fn, daemon=True)
        t.start()
        t.join(1)
        self.assertFalse(t.is_alive(), "it waited for the other thread: a lock is held across a command")

    def plug_in(self):
        self.d.handle_input(frame(0xFF, 0x03, 0x01, 0x01, 0x01))  # FF 03: stage 2 (as now), charging, awake

    def test_ff03_gives_the_power_state(self):
        self.assertEqual(self.d.values["battery"], BatteryValue(60, False, False, 3983))
        self.plug_in()
        self.assertEqual(self.d.values["battery"], BatteryValue(60, True, False, 3983))

    def test_ff03_during_a_read_keeps_its_power_state(self):
        self.during_51 = lambda: self.on_thread(self.plug_in)  # newer than the reply the worker is waiting for
        self.d.poll()
        self.assertEqual(self.d.values["battery"], BatteryValue(60, True, False, 3983))

    def test_a_read_during_ff03_keeps_its_level(self):
        real, fired = self.d.set_value, []

        def set_value(cid, value):
            if cid == "battery" and not fired:  # a 51 read ends between FF 03's look at the battery and its write
                fired.append(True)
                self.reply[:] = [59, 0x01]
                self.on_thread(self.d.poll)
            real(cid, value)
        self.d.set_value = set_value
        self.plug_in()
        self.assertEqual(self.d.values["battery"], BatteryValue(59, True, False, 3983))


class FakeDSeriesMouse:
    """A Haste Wireless as it behaves on hardware (mice.md §2): it keeps its DPI table, answers writes
    with 02 EC AC (accepted) or 02 EC 00 (refused: DPI or colour of a disabled stage, a disabled stage
    made active, no stage enabled), and every D3 01 makes the first enabled stage active."""

    def __init__(self, unit=100):
        self.unit, self.active, self.mask, self.lift = unit, 2, 0x1F, 1
        self.dpis = [400, 800, 1600, 3200, 6400]
        self.colors = [(255, 0, 0), (0, 0, 255), (255, 255, 0), (0, 255, 0), (255, 255, 255)]
        self.writes: list[bytes] = []
        self.refuse: set[int] = set()  # D3 sub-commands to answer with an error

    def __call__(self, pkt):
        if pkt[0] == 0x00:
            pkt = pkt[1:]
        op, sub, i = pkt[0], pkt[1], pkt[2]

        def error(code=0x00):
            return frame(op, sub, i, 0x02, 0xEC, code)
        if op == 0x46:
            return frame(0x46, 0, 0, 0x01, 0x01)
        if op == 0x53:
            r = bytearray(frame(0x53, 0, 0, 0x22, self.active, self.mask, 2, 0, 160, 0, 4, 0))
            for n in range(5):
                steps = self.dpis[n] // self.unit
                r[12 + 2 * n], r[13 + 2 * n] = steps & 0xFF, steps >> 8
                r[22 + 3 * n:25 + 3 * n] = bytes(self.colors[n])
            r[37] = self.lift
            return bytes(r)
        if op >= 0xD0:
            self.writes.append(bytes(pkt[:8]))
        if op == 0xD3:
            if sub in self.refuse:
                return error()
            if sub == 0x00:
                if not self.mask >> pkt[4] & 1:
                    return error()
                self.active = pkt[4]
            elif sub == 0x01:
                if not pkt[4] & 0x1F:
                    return error()
                self.mask = pkt[4]
                self.active = next(n for n in range(5) if self.mask >> n & 1)
            elif sub in (0x02, 0x03):
                if not self.mask >> i & 1:
                    return error()
                if sub == 0x02:
                    self.dpis[i] = (pkt[4] | pkt[5] << 8) * self.unit
                else:
                    self.colors[i] = tuple(pkt[4:7])
            return error(0xAC)  # accepted
        return frame(*pkt[:12])  # echo


class HasteWirelessStages(unittest.TestCase):
    def setUp(self):
        from hyperx_linux.drivers.mouse_dseries import HasteWireless
        self.mouse = FakeDSeriesMouse()
        self.node = FakeNode(self.mouse)
        self.d = HasteWireless(self.node, Recorder())
        self.d.refresh()
        self.mouse.writes.clear()

    def table(self):
        return self.d.values["dpi_stages"]

    def edit(self, **stages):
        """The current table with some stages changed: s0={"dpi": 500}, …; active=n."""
        t = {"active": stages.pop("active", self.table()["active"]),
             "stages": [dict(s) for s in self.table()["stages"]]}
        for key, changes in stages.items():
            t["stages"][int(key[1:])].update(changes)
        return t

    def d3(self):
        return [w[:6].hex(" ") for w in self.mouse.writes]

    def test_reads_the_whole_table(self):
        self.assertEqual(self.table(), {"active": 2, "stages": [
            {"enabled": True, "dpi": 400, "color": (255, 0, 0)},
            {"enabled": True, "dpi": 800, "color": (0, 0, 255)},
            {"enabled": True, "dpi": 1600, "color": (255, 255, 0)},
            {"enabled": True, "dpi": 3200, "color": (0, 255, 0)},
            {"enabled": True, "dpi": 6400, "color": (255, 255, 255)}]})
        self.assertEqual((self.d.values["dpi"], self.d.values["dpi_stage"], self.d.values["lift_off"]), (1600, 3, 1))

    def test_step_is_100_from_100(self):
        for cid in ("dpi", "dpi_stages"):
            c = self.d.control(cid)
            self.assertEqual((c.min, c.step), (100, 100))  # 53 [6..7] = 1 on hardware
        self.assertEqual(self.d.control("dpi_stages").stops[:2], (100, 400))
        dart = Dart.controls[[c.id for c in Dart.controls].index("dpi_stages")]
        self.assertEqual((dart.min, dart.step, dart.stops[:2]), (200, 50, (200, 400)))

    def test_ec_ac_is_an_acknowledgement(self):
        self.assertIsNotNone(self.d._cmd(0xD3, 0x02, 0x00, 0x02, 0x05, 0x00))  # 02 EC AC
        self.assertEqual(self.mouse.dpis[0], 500)
        self.mouse.mask = 0x1E
        self.assertIsNone(self.d._cmd(0xD3, 0x02, 0x00, 0x02, 0x05, 0x00))  # 02 EC 00: disabled stage
        self.d.apply("polling", 500)
        self.assertEqual(self.d.values["polling"], 500, "accepted, so shown at once")

    def test_refused_polling_is_reported(self):
        mouse = self.node.responder
        self.node.responder = lambda p: frame(0xD0, 0, 0, 0x02, 0xEC, 0x00) if p[1] == 0xD0 else mouse(p)
        before = self.d.values["polling"]
        with self.assertRaisesRegex(ValueError, "refused the polling rate"):
            self.d.apply("polling", 500 if before != 500 else 250)
        self.assertEqual(self.d.values["polling"], before)

    def test_only_what_changed_is_written(self):
        self.d.apply("dpi_stages", self.edit(s1={"dpi": 1000}))
        self.assertEqual(self.d3(), ["d3 02 01 02 0a 00"])  # 1000 / 100, not / 50
        self.d.apply("dpi_stages", self.edit(s4={"color": (0, 145, 255)}))
        self.assertEqual(self.d3()[1:], ["d3 03 04 03 00 91"])
        self.assertEqual(self.mouse.colors[4], (0, 145, 255))
        self.assertEqual(self.table()["stages"][1]["dpi"], 1000, "read back")
        self.d.apply("dpi_stages", self.table())
        self.assertEqual(len(self.d3()), 2, "nothing changed, nothing sent")

    def test_enable_then_write_then_activate(self):
        self.mouse.mask = 0x0F
        self.d.refresh()
        self.mouse.writes.clear()
        self.d.apply("dpi_stages", self.edit(active=4, s4={"enabled": True, "dpi": 12000}))
        self.assertEqual(self.d3(), ["d3 01 00 01 1f 00", "d3 02 04 02 78 00", "d3 00 00 01 04 00"])
        self.assertEqual((self.mouse.active, self.mouse.dpis[4]), (4, 12000))

    def test_disabling_the_active_stage_moves_it_first(self):
        self.d.apply("dpi_stages", self.edit(s2={"enabled": False}))
        self.assertEqual(self.d3(), ["d3 00 00 01 00 00", "d3 01 00 01 1b 00", "d3 00 00 01 00 00"])
        self.assertEqual((self.table()["active"], self.d.values["dpi_stage"]), (0, 1))

    def test_the_active_stage_survives_d3_01(self):
        # D3 01 makes the first enabled stage active: the driver selects the wanted one again
        self.d.apply("dpi_stages", self.edit(s4={"enabled": False}))
        self.assertEqual(self.d3(), ["d3 01 00 01 0f 00", "d3 00 00 01 02 00"])
        self.assertEqual(self.mouse.active, 2)

    def test_enable_one_disable_another(self):
        self.mouse.mask = 0x0F
        self.d.refresh()
        self.mouse.writes.clear()
        self.d.apply("dpi_stages", self.edit(s0={"enabled": False}, s4={"enabled": True}))
        self.assertEqual(self.d3(), ["d3 01 00 01 1f 00", "d3 00 00 01 02 00", "d3 01 00 01 1e 00",
                                     "d3 00 00 01 02 00"])
        self.assertEqual((self.mouse.mask, self.mouse.active), (0x1E, 2))

    def test_the_last_stage_stays_enabled(self):
        with self.assertRaises(ValueError):
            self.d.apply("dpi_stages", self.edit(**{f"s{i}": {"enabled": False} for i in range(5)}))
        self.assertEqual(self.d3(), [])

    def test_refused_write_stops_and_reads_back(self):
        self.mouse.refuse = {0x03}
        with self.assertRaises(ValueError):
            self.d.apply("dpi_stages", self.edit(active=0, s0={"color": (1, 2, 3)}))
        self.assertEqual(self.d3(), ["d3 03 00 03 01 02"], "D3 00 not sent after the refusal")
        self.assertEqual(self.table()["stages"][0]["color"], (255, 0, 0), "shows what the mouse has")

    def test_dpi_button_moves_the_active_stage_in_the_table(self):
        self.d.handle_input(frame(0xFF, 0x03, 0x04, 0x00, 0x01, 0x00, 0x00, 0x20))
        self.assertEqual((self.table()["active"], self.d.values["dpi"]), (4, 6400))
        self.d.apply("dpi_stages", self.edit(s4={"dpi": 7000}))
        self.assertEqual(self.d3(), ["d3 02 04 02 46 00"], "no D3 00: the mouse is already on stage 5")

    def test_a_dpi_button_press_during_a_read_wins(self):
        stuck = []

        def respond(pkt):
            reply = self.mouse(pkt)
            if pkt[1] == 0x53 and not stuck:  # the reader gets the button's event before the worker has the reply
                reader = threading.Thread(target=self.d.handle_input, args=(PRESS,), daemon=True)
                reader.start()
                reader.join(1)
                stuck.append(reader.is_alive())
            return reply
        self.node.responder = respond
        self.d.refresh()
        self.assertEqual(stuck, [False], "handle_input() waited for the read: a lock is held across a command")
        self.assertEqual((self.table()["active"], self.d.values["dpi_stage"], self.d.values["dpi"]), (4, 5, 6400))
        self.mouse.writes.clear()
        self.d.apply("dpi", 7000)
        self.assertEqual(self.d3()[0], "d3 02 04 02 46 00", "the write goes to the stage the button selected")

    def test_what_is_shown_ends_as_the_state(self):
        real, fired, stuck = self.d.set_value, [], []

        def set_value(cid, value):
            real(cid, value)
            if cid == "dpi_stages" and not fired:  # the button is pressed between two of the worker's values
                fired.append(True)
                reader = threading.Thread(target=self.d.handle_input, args=(PRESS,), daemon=True)
                reader.start()
                reader.join(1)
                stuck.append(reader.is_alive())
        self.d.set_value = set_value
        self.mouse.active = 1
        self.d.refresh()
        self.assertEqual(stuck, [False])
        self.assertEqual((self.table()["active"], self.d.values["dpi_stage"], self.d.values["dpi"]), (4, 5, 6400))

    def test_only_d3_dpi_commands(self):
        self.d.apply("dpi_stages", self.edit(active=1, s0={"enabled": False}, s3={"dpi": 900, "color": (1, 1, 1)}))
        self.d.apply("dpi", 2000)
        self.d.apply("dpi_stage", 2)
        self.assertTrue(self.mouse.writes)
        for w in self.mouse.writes:
            self.assertEqual(w[0], 0xD3, w.hex(" "))
            self.assertIn(w[1], (0x00, 0x01, 0x02, 0x03), w.hex(" "))


class Stinger2(unittest.TestCase):
    def setUp(self):
        def respond(pkt):
            cmd = pkt[3]
            if cmd == 0x02:
                return frame(0x06, 0xFF, 0xBB, 0x02, 0x00, 0x0E, 0x98, 0x1F, size=20)
            if cmd in (0x21, 0x23):
                return frame(0x06, 0xFF, 0xBB, cmd, pkt[4], 0x01, size=20)
            return frame(0x06, 0xFF, 0xBB, cmd, 0x01, size=20)
        self.node = FakeNode(respond)
        self.d = CloudStinger2Wireless(self.node, Recorder())
        self.d.refresh()

    def test_battery_voltage_big_endian(self):
        self.assertEqual(self.d.values["battery"], BatteryValue(31, True, False, 3736))

    def test_sidetone_level_is_capped_at_0_db_and_reapplied(self):
        self.d.apply("sidetone_level", 32)
        sent = [p[3:5] for p in self.node.written if p[3] in (0x21, 0x23)]
        self.assertEqual(sent, [b"\x23\x00", b"\x21\x00", b"\x21\x01"])

    def test_never_sends_status_01(self):
        self.d.refresh()
        self.assertFalse(any(p[3] == 0x01 for p in self.node.written))


class CloudIII(unittest.TestCase):
    def test_battery_66(self):
        def respond(pkt):
            if pkt[1] == 0x82:
                return frame(0x66, 0x82, 0x01, size=62)
            if pkt[1] == 0x89:
                return frame(0x66, 0x89, 0x0F, 0x75, 0x4F, size=62)
            return frame(0x66, pkt[1], 0x00, size=62)
        d = CloudIIIWireless(FakeNode(respond), Recorder())
        d.refresh()
        self.assertEqual(d.values["battery"], BatteryValue(79, False, False, 3957))

    def test_wired_sidetone_feature_report(self):
        node = FakeNode()
        CloudIIIWired(node, Recorder()).apply("sidetone", True)
        self.assertEqual(node.features[0][:3], b"\x20\x86\x01")
        self.assertEqual(len(node.features[0]), 62)


class Alpha2(unittest.TestCase):
    def test_audio_block_read_modify_write(self):
        block = bytes.fromhex("5a 00 01 14 00 00 01 0a 00 00 81 01 0d 01".replace(" ", ""))
        node = FakeNode(universal({(0x52, 0x01): b"\x01", (0x60, 0x02): block,
                                   (0x50, 0x02): bytes.fromhex("5d0019006110")}))
        d = CloudAlpha2Wireless(node, Recorder())
        d.refresh()
        v = d.values
        self.assertEqual((v["sidetone"], v["sidetone_level"], v["chat_mix"], v["eq_preset"]), (True, 10, 1, 1))
        d.apply("chat_mix", -5)
        w = [p for p in node.written if p[:2] == b"\x60\x01"][-1]
        self.assertEqual(w[2:14], bytes.fromhex("011400000 10a00007b010d01".replace(" ", "")))


class Keyboards(unittest.TestCase):
    def test_origins_core_planar_grb(self):
        node = FakeNode()
        d = AlloyOriginsCore(node, Recorder())
        d.apply("color", (10, 20, 30))
        frames = [p for p in node.written if p[1] == 0xA2]
        self.assertEqual(len(frames), 7)
        self.assertEqual([p[4] for p in frames], [60] * 6 + [20])
        self.assertEqual(frames[0][5:8], bytes([20, 20, 20]))  # green plane first
        self.assertEqual(frames[0][5 + 16], 10)

    def test_f2_family_init_and_packets(self):
        node = FakeNode()
        d = AlloyOrigins60(node, Recorder())
        d.apply("color", (1, 2, 3))
        d.keepalive()  # the session streams the frame
        self.assertEqual(node.features[0][1:3], b"\x04\xf2")
        self.assertEqual(node.features[0][9], 5)
        self.assertEqual(len(node.features), 6)
        self.assertEqual(node.features[1][5:9], b"\x81\x01\x02\x03")  # LED 1 = ESC; LED 0 has no key
        self.assertEqual(node.features[1][1:5], b"\x81\x00\x00\x00")

    def test_full_size_frames_and_keepalive(self):
        for cls, keepalive in ((AlloyOrigins, True), (AlloyElite2, False)):
            node = FakeNode()
            d = cls(node, Recorder())
            d.apply("color", (1, 2, 3))
            d.keepalive()
            sent = [f[2] for f in node.features]
            self.assertEqual(sent.count(0xE0), 1 if keepalive else 0, cls.__name__)
            frames = [f for f in node.features if f[2] != 0xE0]
            self.assertEqual((frames[0][2], frames[0][9], len(frames)), (0xF2, 9, 10))

    def test_elite_channels(self):
        node = FakeNode()
        AlloyEliteRGB(node, Recorder()).apply("color", (9, 8, 7))
        self.assertEqual([p[:4] for p in node.features],
                         [bytes([7, 0x16, ch, 0xA0]) for ch in (1, 2, 3, 4)])
        self.assertEqual(node.features[0][0x08], 9)
        self.assertTrue(all(len(p) == 264 for p in node.features))

    def test_rise75_frames(self):
        node = FakeNode(universal({}))
        AlloyRise75(node, Recorder()).apply("color", (5, 6, 7))
        self.assertEqual(node.written[0][:4], bytes([0x44, 0x01, 0x06, 0x00]))
        self.assertEqual(len([p for p in node.written if p[:2] == b"\x44\x02"]), 6)



class Translations(unittest.TestCase):
    def test_every_driver_string_is_translated(self):
        from hyperx_linux.i18n import PT_BR
        units = (" Hz", " mm", " min")
        for d in DRIVERS:
            for c in d.controls:
                texts = [c.title, c.subtitle]
                if isinstance(c, C.Choice):
                    texts += [label for _v, label in c.options]
                for t in texts:
                    if t and not t.endswith(units) and not t.isdigit():
                        self.assertIn(t, PT_BR, f"{d.__name__}: add a pt-BR translation in i18n.py")


class HeldSettings(unittest.TestCase):
    """Settings a device keeps only while they are re-sent (keepalive): the CLI warns about them."""

    def held(self, cls):
        d = cls(FakeNode(), Recorder())
        return {c.id for c in d.controls if d.held(c.id)}

    def test_every_driver_holds_lighting_it_sends(self):
        for d in DRIVERS:
            with self.subTest(driver=d.__name__):
                drv = d(FakeNode(), Recorder())
                held = {c for c in drv.controls if drv.held(c.id)}
                self.assertTrue(all(c.group == C.Group.LIGHTING and not isinstance(c, C.Action) for c in held))
                self.assertTrue(not held or drv.keepalive_seconds)

    def test_nothing_is_streamed_until_something_is_picked(self):
        for d in DRIVERS:
            drv = d(FakeNode(lambda pkt: None), Recorder())
            held = sorted(c.id for c in drv.controls if drv.held(c.id))
            if not held:
                continue
            with self.subTest(driver=d.__name__):
                self.assertFalse(drv.streaming)  # the session worker doesn't wake for it
                picked = "color" if "color" in held else held[0]
                drv.apply(picked, sample_value(drv.control(picked)))
                self.assertTrue(drv.streaming)

    def test_which_settings_are_held(self):
        from hyperx_linux.drivers.mouse_dseries import HasteWireless
        from hyperx_linux.drivers.ngenuity_kb import AlloyOrigins65
        self.assertEqual(self.held(AlloyEliteRGB), {"color", "brightness"})  # brightness dims the frames
        self.assertEqual(self.held(AlloyOriginsCore), {"color"})  # brightness is the keyboard's own
        self.assertEqual(self.held(Dart), set())  # keeps its colour
        self.assertEqual(self.held(HasteWireless), {"color", "brightness"})  # falls back after ~2 s
        self.assertEqual(self.held(AlloyOrigins65), {"effect", "color", "color2", "direction", "speed", "key_colors"})
        self.assertIn("brightness", self.held(AlloyOrigins60))  # software brightness on this one


class ValuesFromTwoThreads(unittest.TestCase):
    """The worker and the reader thread change one value: what the app is told last is what the driver holds."""

    def race(self, wireless, change, key, first, second):
        from hyperx_linux.drivers.base import Driver

        class Device(Driver):
            pass
        Device.wireless = wireless
        told, started, stuck = [], [], []

        def notify(k, v):
            if not started:  # the other thread changes it again while the app is being told the first change
                started.append(True)
                other = threading.Thread(target=change, args=(drv, second), daemon=True)
                other.start()
                other.join(1)
                stuck.append(other.is_alive())
            told.append((k, v))
        drv = Device(FakeNode(lambda pkt: None), notify)
        change(drv, first)
        self.assertEqual(stuck, [False], "the other thread waited: a lock is held while the app is told")
        self.assertEqual(told[-1], (key, second))
        return drv

    def test_set_value(self):
        drv = self.race(False, lambda d, v: d.set_value("dpi", v), "dpi", 800, 1600)
        self.assertEqual(drv.values["dpi"], 1600)

    def test_set_online(self):
        drv = self.race(True, lambda d, v: d.set_online(v), "online", True, False)
        self.assertIs(drv.online, False)

    def test_one_thread_tells_once(self):
        rec = Recorder()
        drv = Dart(FakeNode(lambda pkt: None), rec)
        drv.set_value("dpi", 800)
        drv.set_value("dpi", 800)
        drv.set_value("dpi", None)
        self.assertEqual(rec.events, [("dpi", 800), ("dpi", None)])


def hid_node(vid, pid, name, path="/dev/hidraw3", usb_path="1-2"):
    from hyperx_linux.hid import NodeInfo, parse_descriptor
    return NodeInfo(path, vid, pid, 3, name, 0, usb_path, 0x0100, parse_descriptor(b""), b"")


class HpVendorTests(unittest.TestCase):
    """0x03F0 is all of HP Inc: only HyperX devices are listed."""

    def test_which_devices_count_as_hyperx(self):
        from hyperx_linux.drivers import is_hyperx
        cases = [
            (0x0951, 0x9999, "Kingston something", True),  # every Kingston HID device here is HyperX
            (0x03F0, 0x028E, "HP, Inc", True),  # in the catalog
            (0x03F0, 0x1743, "HP, Inc", True),  # a driver's id the catalog doesn't have
            (0x03F0, 0x9999, "HP, Inc HyperX Future Mouse", True),  # unknown id, named HyperX
            (0x03F0, 0x9999, "HP, Inc HP 320K Keyboard", False),
            (0x03F0, 0x9999, "", False),
        ]
        for vid, pid, name, expected in cases:
            with self.subTest(pid=hex(pid), name=name):
                self.assertIs(is_hyperx(hid_node(vid, pid, name)), expected)

    def test_other_hp_devices_are_not_listed_as_unsupported(self):
        from unittest import mock
        from hyperx_linux import manager
        future = hid_node(0x03F0, 0x9998, "HP, Inc HyperX Future Mouse", "/dev/hidraw3", "1-2")
        keyboard = hid_node(0x03F0, 0x9999, "HP, Inc HP 320K Keyboard", "/dev/hidraw4", "1-3")
        with mock.patch.object(manager, "enumerate_nodes", lambda: [future, keyboard]):
            found, other = manager.discover()
        self.assertEqual((found, other), ({}, [future]))

    def test_diag_names_the_hp_devices_it_left_out(self):
        from unittest import mock
        from hyperx_linux import diag
        future = hid_node(0x03F0, 0x9998, "HP, Inc HyperX Future Mouse", "/dev/hidraw3", "1-2")
        keyboard = hid_node(0x03F0, 0x9999, "HP, Inc HP 320K Keyboard", "/dev/hidraw4", "1-3")
        with mock.patch.object(diag, "enumerate_nodes", lambda: [future, keyboard]):
            text = diag.report()
        self.assertIn("### HP, Inc HyperX Future Mouse", text)
        self.assertNotIn("### HP, Inc HP 320K Keyboard", text)
        self.assertIn("Other HP devices, left out (not HyperX by id or name): HP, Inc HP 320K Keyboard `03f0:9999`",
                      text)


if __name__ == "__main__":
    unittest.main()
