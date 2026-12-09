"""Save to mouse on the D-series mice (NGENUITY Legacy 2.38's "Save to Mouse"), against fake nodes only: the
exact packets and pauses, the mouse's DE report, every way it can fail, the keepalive pause, and that nothing
else writes DE, D9, DA or DB."""
import threading
import unittest

from hyperx_linux import controls as C
from hyperx_linux.drivers.mouse_dseries import Dart, DartCable, FPSProCD, HasteWireless, HasteWirelessCable
from tests.fakes import FakeNode, Recorder
from tests.test_drivers import FakeDSeriesMouse, frame

SAVE_OPS = (0xD9, 0xDA, 0xDB, 0xDE)  # only Save to mouse sends these
STAGES = ((4, (255, 0, 0)), (8, (0, 0, 255)), (16, (255, 255, 0)), (32, (0, 255, 0)), (64, (255, 255, 255)))
RE_READ = [("w", b"\x00" + frame(0x53, 0, 0)), ("w", b"\x00" + frame(0x50, 3)), ("w", b"\x00" + frame(0x52, 0, 0))]


def pkt(*data):
    """What the driver writes: report id 00, then the 64-byte packet."""
    return b"\x00" + frame(*data)


def w(*data):
    return ("w", pkt(*data))


def progress(rec):
    return [v for k, v in rec.events if k == "save_to_mouse"]


class TimelineNode(FakeNode):
    """A FakeNode that also keeps every write in one timeline with the driver's pauses, and runs on_send after a
    plain send() (to deliver the mouse's DE report, or try the keepalive in the middle of the sequence)."""

    def __init__(self, responder):
        super().__init__(responder)
        self.timeline: list[tuple[str, object]] = []
        self.on_send = None

    def write(self, report):
        super().write(report)
        self.timeline.append(("w", bytes(report)))

    def send(self, report, gap=0):
        super().send(report, gap)
        if self.on_send:
            self.on_send(bytes(report))


def dart_mouse(refuse=()):
    """A Dart as in tests/test_drivers.DartMouse: link up, battery, its stage table, an echo for the rest; no
    answer to the opcodes in refuse."""
    def respond(p):
        p = p[1:] if p[0] == 0x00 else p
        if p[0] in refuse:
            return None
        if p[0] == 0x46:
            return frame(0x46, 0, 0, 0x01, 0x01)
        if p[0] == 0x51:
            return frame(0x51, 0, 0, 0x03, 0x3C, 0x01, 0x0F, 0x8F, 0x0F)
        if p[0] == 0x53:
            r = bytearray(frame(0x53, 0, 0, 0x21, 0x01, 0x1F))
            for i, steps in enumerate((16, 20, 30, 60, 320)):
                r[12 + 2 * i], r[13 + 2 * i] = steps & 0xFF, steps >> 8
            return bytes(r)
        return frame(*p[:12])  # echo
    return respond


def record_sleeps(d, node):
    d._sleep = lambda seconds: node.timeline.append(("sleep", seconds))
    d.save_timeout = 0.05  # the wait for the DE report is real: keep it short


class HasteSave(unittest.TestCase):
    """Haste Wireless: RAM sync, the lighting as one uploaded frame, DE FF and the mouse's DE report."""

    def setUp(self):
        self.d, self.node, self.rec, self.mouse = self.make(HasteWireless)

    def make(self, cls):
        mouse = FakeDSeriesMouse()
        self.answers = {}  # opcode -> the mouse's answer, instead of the fake's

        def respond(p):
            op = p[1] if p[0] == 0x00 else p[0]
            return self.answers[op] if op in self.answers else mouse(p)
        node = TimelineNode(respond)
        rec = Recorder()
        d = cls(node, rec)
        record_sleeps(d, node)
        d.refresh()
        d.apply("color", (255, 128, 0))
        d.apply("brightness", 50)
        # 52 after a save: effect 4 (the uploaded frames), brightness 64, the colour as stored (scaled)
        self.answers[0x52] = frame(0x52, 0, 0, 0x0B, 0x40, 0, 0, 0x64, 0x80, 0x40, 0x00)
        node.written.clear()
        node.timeline.clear()
        rec.events.clear()
        return d, node, rec, mouse

    def deliver(self, report, also=None):
        """The mouse answers DE FF with report, from another thread (as the node's reader thread)."""
        def hook(sent):
            if also:
                also(sent)
            if sent[1] == 0xDE:
                t = threading.Thread(target=self.d.handle_input, args=(report,))
                t.start()
                t.join(1)
        self.node.on_send = hook

    def expected(self, link=True, polling=()):
        """The whole save; polling = the D0 write, when the mouse's rate differs from the app's."""
        t = [w(0x46)] if link else []
        t += [w(0x50, 3), w(0xD3, 1, 0, 1, 0x1F)]
        for i, (steps, color) in enumerate(STAGES):
            t += [w(0xD3, 2, i, 2, steps, 0), w(0xD3, 3, i, 3, *color)]
        t += [w(0xD3, 5, 0, 1, 1, 1), w(0xD3, 0, 0, 1, 2), *polling,
              w(0xD2, 0, 0x40, 8, 0xFF, 0xFF, 0xFF, 0, 0, 0, 0x64, 0), ("sleep", 0.05)]
        for p in range(6):
            t += [w(0xDA, 1, p, 0x3C, *((0x80, 0x40, 0x00) if p == 0 else ())), ("sleep", 0.1)]
        t += [w(0xD9, 0, 0, 3, 0x55, 1, 0x23), ("sleep", 0.01), w(0xDB, 0x55), ("sleep", 0.5), w(0xDB, 0xAA),
              w(0xDE, 0xFF), ("sleep", 0.01), ("sleep", 2.0), ("sleep", 1.0), *RE_READ]
        return t

    def written_ops(self):
        return [p[1] for p in self.node.written]

    def test_exact_timeline(self):
        self.deliver(frame(0xDE, 0xFF, 0x00, 0x02, 0xEC, 0xAC))
        self.d.apply("save_to_mouse", None)
        self.assertEqual(self.node.timeline, self.expected())
        self.assertTrue(all(len(p) == 65 for p in self.node.written))

    def test_progress(self):
        self.deliver(frame(0xDE, 0xFF, 0x00, 0x02, 0xEC, 0xAC))
        self.d.apply("save_to_mouse", None)
        steps = progress(self.rec)
        self.assertEqual(steps[0], 0)
        self.assertIsNone(steps[-1])
        self.assertTrue(all(isinstance(v, int) for v in steps[:-1]))
        self.assertEqual(steps[:-1], sorted(steps[:-1]))
        self.assertIn(100, steps)
        # effect 4 is stored at brightness 64 with the colour scaled: the app keeps its own
        self.assertEqual(self.d.values["brightness"], 50)
        self.assertEqual(self.d._color, (255, 128, 0))

    def test_reports_are_logged_during_a_save(self):
        self.deliver(frame(0xDE, 0xFF, 0x00, 0x02, 0xEC, 0xAC))
        with self.assertLogs("hyperx_linux.drivers.mouse_dseries", "INFO") as logs:
            self.d.apply("save_to_mouse", None)
        self.assertTrue(any("de ff 00 02 ec ac" in line for line in logs.output), logs.output)

    def test_keepalive_paused(self):
        seen = []

        def try_keepalive(sent):
            if sent[1] == 0xDA and sent[3] == 0:
                before = len(self.node.written)
                self.d.keepalive()
                seen.append((len(self.node.written) == before, self.d.streaming))
        self.deliver(frame(0xDE, 0xFF, 0x00, 0x02, 0xEC, 0xAC), also=try_keepalive)
        self.d.apply("save_to_mouse", None)
        self.assertEqual(seen, [(True, False)])
        self.assertTrue(self.d.streaming)
        before = len(self.node.written)
        self.d.keepalive()
        self.assertEqual(self.node.written[before:], [pkt(0xD2, 0, 0, 8, 255, 128, 0, 255, 128, 0, 50, 0)])

    def test_no_de_report_times_out(self):
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            self.d.apply("save_to_mouse", None)
        t = self.node.timeline
        de = t.index(w(0xDE, 0xFF))
        self.assertEqual(t[de + 1:], [("sleep", 0.01), ("sleep", 2.0), ("sleep", 1.0), *RE_READ])
        self.assertEqual(self.written_ops().count(0xDE), 1)
        self.assertIsNone(progress(self.rec)[-1])
        self.assertIsNone(self.d._save_started)
        before = len(self.node.written)
        self.d.keepalive()
        self.assertEqual(len(self.node.written), before + 1)  # the colour is streamed again

    def test_de_error_frame(self):
        self.deliver(frame(0xDE, 0xFF, 0x00, 0x02, 0xEC, 0x00))
        with self.assertRaisesRegex(ValueError, "code 00"):
            self.d.apply("save_to_mouse", None)
        self.assertEqual(self.node.timeline[-3:], RE_READ)
        self.assertIsNone(progress(self.rec)[-1])

    def test_refused_ram_write(self):
        self.mouse.refuse = {0x05}
        with self.assertRaisesRegex(ValueError, "D3 05"):
            self.d.apply("save_to_mouse", None)
        self.assertFalse(any(op in (0xD0, 0xD2, *SAVE_OPS) for op in self.written_ops()))
        self.assertEqual(self.node.written[-2:], [pkt(0xD3, 5, 0, 1, 1, 1), pkt(0x53, 0, 0)])
        self.assertIsNone(progress(self.rec)[-1])

    def test_polling_already_right_is_not_written(self):
        # the Haste Wireless refused a D0 at its current rate (hardware, 2026-12-09): the save must not need it
        self.answers[0xD0] = frame(0xD0, 0, 0, 0x02, 0xEC, 0x00)
        self.deliver(frame(0xDE, 0xFF, 0x00, 0x02, 0xEC, 0xAC))
        self.d.apply("save_to_mouse", None)
        self.assertEqual(self.node.timeline, self.expected())
        self.assertNotIn(0xD0, self.written_ops())

    def test_polling_differs(self):
        self.answers[0x50] = frame(0x50, 0x03, *bytes(51), 0x03)  # [53] = 3: the mouse runs at 1000 Hz
        self.deliver(frame(0xDE, 0xFF, 0x00, 0x02, 0xEC, 0xAC))
        self.d.apply("save_to_mouse", None)  # the app shows 125 Hz
        self.assertEqual(self.node.timeline, self.expected(polling=[w(0xD0, 0, 0, 1, 0)]))

    def test_polling_differs_and_refused(self):
        self.answers[0x50] = frame(0x50, 0x03, *bytes(51), 0x03)
        self.answers[0xD0] = frame(0xD0, 0, 0, 0x02, 0xEC, 0x00)
        with self.assertRaisesRegex(ValueError, "refused D0 00; nothing was saved"):
            self.d.apply("save_to_mouse", None)
        self.assertFalse(any(op in (0xD2, *SAVE_OPS) for op in self.written_ops()))
        self.assertEqual(self.node.written[-2:], [pkt(0xD0, 0, 0, 1, 0), pkt(0x53, 0, 0)])
        self.assertIsNone(progress(self.rec)[-1])

    def test_offline(self):
        self.answers[0x46] = frame(0x46, 0, 0, 0x01, 0x00)  # the receiver: mouse asleep
        with self.assertRaisesRegex(ValueError, "off or out of range"):
            self.d.apply("save_to_mouse", None)
        self.assertEqual(self.node.written, [pkt(0x46)])
        self.assertIs(self.d.online, False)
        self.assertEqual(progress(self.rec), [None])

    def test_no_colour(self):
        self.d._color = None
        with self.assertRaisesRegex(ValueError, "pick a color"):
            self.d.apply("save_to_mouse", None)
        self.assertFalse(any(op >= 0xD0 for op in self.written_ops()))

    def test_polling_not_read(self):
        self.d.values.pop("polling")
        with self.assertRaisesRegex(ValueError, "polling rate"):
            self.d.apply("save_to_mouse", None)
        self.assertEqual(self.node.written, [pkt(0x46)])

    def test_lift_off_not_read(self):
        self.d.values.pop("lift_off")
        with self.assertRaisesRegex(ValueError, "lift-off"):
            self.d.apply("save_to_mouse", None)
        self.assertEqual(self.node.written, [pkt(0x46)])

    def test_cable_skips_link_check(self):
        self.d, self.node, self.rec, self.mouse = self.make(HasteWirelessCable)
        self.deliver(frame(0xDE, 0xFF, 0x00, 0x02, 0xEC, 0xAC))
        self.d.apply("save_to_mouse", None)
        self.assertEqual(self.node.timeline, self.expected(link=False))
        self.assertEqual(self.node.written[0], pkt(0x50, 3))  # no 46 on the cable


class DartSave(unittest.TestCase):
    """Dart: the colour as its built-in static effect (D2), DE FF with its reply, about 1 s, the re-read."""

    def setUp(self):
        self.refuse: set[int] = set()  # opcodes the mouse doesn't answer
        self.node = TimelineNode(dart_mouse(self.refuse))
        self.rec = Recorder()
        self.d = Dart(self.node, self.rec)
        record_sleeps(self.d, self.node)
        self.d.refresh()
        self.d.apply("color", (255, 128, 0))
        self.d.apply("brightness", 50)
        self.node.written.clear()
        self.node.timeline.clear()
        self.rec.events.clear()

    def test_exact_sequence(self):
        self.d.apply("save_to_mouse", None)
        self.assertEqual(self.node.timeline, [w(0x46), w(0xD2, 0x20, 0, 8, 255, 128, 0, 255, 128, 0, 50, 0),
                                              w(0xDE, 0xFF), *[("sleep", 0.1)] * 10, *RE_READ])
        steps = progress(self.rec)
        self.assertEqual(steps[0], 0)
        self.assertIn(100, steps)
        self.assertEqual(steps[:-1], sorted(steps[:-1]))
        self.assertIsNone(steps[-1])

    def test_no_de_reply(self):
        self.refuse.add(0xDE)
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            self.d.apply("save_to_mouse", None)
        self.assertEqual([p[1] for p in self.node.written].count(0xDE), 1)
        t = self.node.timeline
        self.assertEqual(t[t.index(w(0xDE, 0xFF)) + 1:], [*[("sleep", 0.1)] * 10, *RE_READ])
        self.assertIsNone(progress(self.rec)[-1])

    def test_d2_refused(self):
        self.refuse.add(0xD2)
        with self.assertRaisesRegex(ValueError, "D2"):
            self.d.apply("save_to_mouse", None)
        self.assertFalse(any(p[1] == 0xDE for p in self.node.written))
        self.assertIsNone(progress(self.rec)[-1])


class SaveGuards(unittest.TestCase):
    def test_declared_on_the_four_d_series_only(self):
        for cls in (Dart, DartCable, HasteWireless, HasteWirelessCable):
            with self.subTest(driver=cls.__name__):
                c = next(c for c in cls.controls if c.id == "save_to_mouse")
                self.assertIsInstance(c, C.Action)
                self.assertTrue(c.experimental and c.confirm)
                self.assertEqual((c.group, c.button, c.persist), (C.Group.SYSTEM, "Save", False))
        self.assertFalse(any(c.id == "save_to_mouse" for c in FPSProCD.controls))

    def test_nothing_else_saves(self):
        haste, dart = FakeNode(FakeDSeriesMouse()), FakeNode(dart_mouse())
        for d, node in ((HasteWireless(haste, Recorder()), haste), (Dart(dart, Recorder()), dart)):
            with self.subTest(driver=type(d).__name__):
                d.refresh()
                d.apply("dpi", 1600)
                d.apply("dpi_stage", 2)
                d.apply("dpi_stages", d.values["dpi_stages"])
                d.apply("polling", 500)
                if d.has_lift_off:
                    d.apply("lift_off", 2)
                d.apply("color", (1, 2, 3))
                d.apply("brightness", 40)
                d.refresh()
                d.poll()
                d.keepalive()
                d.handle_input(frame(0xDE, 0xFF, 0, 0x02, 0xEC, 0xAC))
                self.assertTrue(node.written)
                self.assertFalse([p[:8].hex(" ") for p in node.written if p[1] in SAVE_OPS])

    def test_de_report_outside_a_save_changes_nothing(self):
        node = FakeNode(FakeDSeriesMouse())
        d = HasteWireless(node, Recorder())
        d.refresh()
        values, written = dict(d.values), len(node.written)
        d.handle_input(frame(0xDE, 0xFF, 0x00, 0x02, 0xEC, 0xAC))
        self.assertEqual(d.values, values)
        self.assertFalse(d._save_done.is_set())
        self.assertIsNone(d._save_reply)
        self.assertEqual(len(node.written), written)

    def test_silent_device_fails_before_any_pause(self):
        for cls in (Dart, DartCable, HasteWireless, HasteWirelessCable):
            with self.subTest(driver=cls.__name__):
                node = TimelineNode(lambda p: None)
                d = cls(node, Recorder())
                record_sleeps(d, node)
                d.apply("color", (255, 128, 0))
                with self.assertRaises(ValueError):
                    d.apply("save_to_mouse", None)
                self.assertNotIn("sleep", [kind for kind, _v in node.timeline])
                self.assertFalse(any(p[1] in SAVE_OPS for p in node.written))
                self.assertIsNone(d.values["save_to_mouse"])

    def test_defaults(self):
        self.assertEqual(HasteWireless.save_timeout, 3.0)
        self.assertEqual(Dart.save_timeout, 3.0)
        self.assertIsNone(HasteWireless(FakeNode(), Recorder())._save_started)


if __name__ == "__main__":
    unittest.main()
