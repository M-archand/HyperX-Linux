import io
import pathlib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from hyperx_linux import cli
from hyperx_linux import controls as C
from hyperx_linux.cli import fmt, parse
from hyperx_linux.hid import HidError
from hyperx_linux.drivers.cloud3s import Cloud3SWireless
from hyperx_linux.udev import rules


def control(cid):
    return next(c for c in Cloud3SWireless.controls if c.id == cid)


class Values(unittest.TestCase):
    def test_toggle(self):
        self.assertIs(parse(control("sidetone"), ["on"]), True)
        self.assertEqual(fmt(control("sidetone"), False), "off")

    def test_choice_by_label_or_minutes(self):
        self.assertEqual(parse(control("auto_off"), ["never"]), 0)
        self.assertEqual(parse(control("auto_off"), ["45m"]), 2700)
        self.assertEqual(fmt(control("auto_off"), 2700), "45 min")

    def test_range_bounds(self):
        self.assertEqual(parse(control("sidetone_level"), ["-3"]), -3)
        with self.assertRaises(SystemExit):
            parse(control("sidetone_level"), ["9"])

    def test_eq_preset_and_gains(self):
        self.assertEqual(parse(control("eq"), ["bass"])[:3], [6, 5, 4])
        self.assertEqual(parse(control("eq"), [str(x) for x in range(10)])[-1], 8.0)  # clamped to +8 dB

    def test_color(self):
        c = C.Color("color", "Color", C.Group.LIGHTING)
        self.assertEqual(parse(c, ["#ff8000"]), (255, 128, 0))
        self.assertEqual(parse(c, ["255,", "128,", "0"]), (255, 128, 0))
        self.assertEqual(fmt(c, (255, 128, 0)), "#ff8000")

    def test_bad_colors_are_refused(self):
        c = C.Color("color", "Color", C.Group.LIGHTING)
        for text in ("300,0,0", "1,2", "1,2,3,4", "-1,0,0", "#zz0000", "#fff", "red", "", "²,0,0"):
            with self.subTest(text=text), self.assertRaises(SystemExit) as caught:
                parse(c, [text])
            self.assertIn("#rrggbb", str(caught.exception.code))

    def test_numbers_are_checked(self):
        for text in ("loud", "nan", "inf", ""):
            with self.subTest(text=text), self.assertRaises(SystemExit) as caught:
                parse(control("sidetone_level"), [text])
            self.assertIn("give a number", str(caught.exception.code))
        with self.assertRaises(SystemExit):
            parse(control("eq"), ["x"] * 10)
        with self.assertRaises(SystemExit):
            parse(control("eq"), ["nan"] * 10)
        recorder = C.Recorder("macro_record", "Record", C.Group.KEYS)
        self.assertEqual(parse(recorder, []), 5.0)
        for text in ("soon", "0", "-2"):
            with self.subTest(text=text), self.assertRaises(SystemExit):
                parse(recorder, [text])


class Errors(unittest.TestCase):
    def run_main(self, error):
        with mock.patch.object(cli, "cmd_devices", side_effect=error), \
                redirect_stderr(io.StringIO()) as err:
            code = cli.main(["devices"])
        return code, err.getvalue()

    def test_device_and_value_errors_are_one_line(self):
        for error, text in ((ValueError("unknown key 'foo'"), "error: unknown key 'foo'\n"),
                            (HidError("no permission on /dev/hidraw5"), "error: no permission on /dev/hidraw5\n"),
                            (KeyError("brightness"), "error: brightness\n")):
            with self.subTest(error=error):
                self.assertEqual(self.run_main(error), (1, text))

    def test_ctrl_c_exits_quietly(self):
        self.assertEqual(self.run_main(KeyboardInterrupt()), (130, ""))

    def test_a_bug_keeps_its_traceback(self):
        with self.assertRaises(TypeError):
            self.run_main(TypeError("bug"))


class Generated(unittest.TestCase):
    def test_supported_md_is_current(self):
        from hyperx_linux.udev import supported_table
        text = (pathlib.Path(__file__).parent.parent / "SUPPORTED.md").read_text()
        self.assertTrue(text.endswith(supported_table(markdown=True)),
                        "regenerate SUPPORTED.md (see its header)")


class Udev(unittest.TestCase):
    def test_committed_rules_are_current(self):
        path = pathlib.Path(__file__).parent.parent / "udev" / "70-hyperx-linux.rules"
        self.assertEqual(path.read_text(), rules(), "run: python3 -m tools.gen_docs")

    def test_rules_cover_every_id(self):
        text = rules()
        for _vid, pid, _v in Cloud3SWireless.ids:
            self.assertIn(f'ATTRS{{idProduct}}=="{pid:04x}"', text)
        self.assertIn('TAG+="uaccess"', text)

    def test_group_rules_for_systems_without_logind(self):
        lines = [line for line in rules(group="hyperx").splitlines() if 'ATTRS{idVendor}' in line]
        self.assertTrue(lines)
        for line in lines:
            self.assertTrue(line.endswith('TAG+="uaccess", GROUP="hyperx", MODE="0660"'), line)
        self.assertNotIn("GROUP=", rules())

    def test_one_parent_device_per_rule(self):
        # udev matches all ATTRS of a rule on the same parent: the interface number (USB interface)
        # and the ids (USB device) can never match together, so the interface goes through ENV
        lines = [line for line in rules().splitlines() if line and not line.startswith("#")]
        for line in lines:
            if "ATTRS{idVendor}" in line:
                self.assertNotIn("ATTRS{bInterfaceNumber}", line)
            self.assertNotIn("#", line, "udev rejects comments after the keys")
        self.assertIn('ENV{HYPERX_LINUX_IF}=="03", ATTRS{idVendor}=="03f0", ATTRS{idProduct}=="02cc"', rules())

    def test_input_nodes_of_d_series_mice(self):
        # their event nodes are granted like the headsets', after the input label; other mice's are not
        from hyperx_linux.drivers import DRIVERS, Kind
        from hyperx_linux.drivers import mouse_dseries as dseries
        text = rules()
        inputs = text[text.index('LABEL="hyperx_linux_input"'):]
        for d in (dseries.Dart, dseries.DartCable, dseries.HasteWireless, dseries.HasteWirelessCable):
            for vid, pid, _v in d.ids:
                self.assertIn(f'\nATTRS{{idVendor}}=="{vid:04x}", ATTRS{{idProduct}}=="{pid:04x}", TAG+="uaccess"\n',
                              inputs)
        others = {(vid, pid) for d in DRIVERS if d.kind == Kind.MOUSE and not d.host_buttons for vid, pid, _v in d.ids}
        self.assertTrue(others)
        for _vid, pid in others:
            self.assertNotIn(f'ATTRS{{idProduct}}=="{pid:04x}"', inputs)
        self.assertIn('ATTRS{idProduct}=="16e1", TAG+="uaccess", GROUP="hyperx", MODE="0660"', rules(group="hyperx"))

    def test_udevadm_verify(self):
        import shutil
        import subprocess
        import tempfile
        if not shutil.which("udevadm"):
            self.skipTest("no udevadm")
        with tempfile.NamedTemporaryFile("w", suffix=".rules") as f:
            f.write(rules())
            f.flush()
            r = subprocess.run(["udevadm", "verify", "--no-style", f.name], capture_output=True, text=True)
        if "verify" in r.stderr and "nknown" in r.stderr:
            self.skipTest("udevadm without verify (systemd < 254)")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_root_script_follows_the_system(self):
        from hyperx_linux import udev
        with mock.patch.object(udev, "uaccess_supported", lambda: True):
            self.assertIsNone(udev.system_group())
            self.assertNotIn("addgroup", udev.root_script())
        with mock.patch.object(udev, "uaccess_supported", lambda: False):
            self.assertEqual(udev.system_group(), "hyperx")
            script = udev.root_script()
        self.assertIn('grep -qx hyperx || if command -v usermod', script)  # only users not in it yet
        self.assertTrue(script.endswith(f"if [ -d /run/udev ]; then udevadm control --reload-rules "
                                        f"&& udevadm trigger {udev.TRIGGER}; fi"))  # no udevd in containers

    def test_hidden_commands_for_install_sh(self):
        from hyperx_linux import udev
        for uaccess, group in ((True, "\n"), (False, "hyperx\n")):
            with mock.patch.object(udev, "uaccess_supported", lambda u=uaccess: u), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(["udev-group"]), 0)
                self.assertEqual(cli.main(["udev-root-script"]), 0)
                self.assertEqual(out.getvalue(), group + udev.root_script() + "\n")
        with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            cli.main(["--help"])
        self.assertNotIn("udev-root-script", out.getvalue())

    def test_install_sh_asks_python_instead_of_repeating_it(self):
        from hyperx_linux import APP_ID
        from hyperx_linux.udev import RULES_PATH
        text = (pathlib.Path(__file__).parent.parent / "install.sh").read_text()
        for duplicate in ("73-seat-late", "subsystem-match", "groupadd", "usermod", "/run/systemd/seats"):
            self.assertNotIn(duplicate, text, "install.sh should get this from hyperx_linux.udev")
        self.assertIn(f"\nRULE={RULES_PATH} ", text)  # kept for --uninstall, which runs before any download
        self.assertIn(f'\nAPP_ID="{APP_ID}"\n', text)

    def test_install_command(self):
        from hyperx_linux import APP_ID
        from hyperx_linux.udev import RULES_PATH, install_command
        self.assertTrue(install_command(False).startswith("hyperx-linux udev-rules | sudo tee " + RULES_PATH))
        self.assertTrue(install_command(True).startswith(f"flatpak run {APP_ID} udev-rules"))


if __name__ == "__main__":
    unittest.main()
