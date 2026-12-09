"""The autostart entry (autostart.py): one writer for the app's preference and install.sh."""
import os
import stat
import tempfile
import unittest
from unittest import mock

from hyperx_linux import autostart, cli
from hyperx_linux.config import Config

try:
    from gi.repository import GLib
except (ImportError, ValueError):
    GLib = None

APP_ID = "io.github.m_archand.HyperXLinux"


class Entry(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.bin = os.path.join(self.tmp, "local bin")  # where install.sh puts the launcher, not on PATH
        os.makedirs(self.bin)
        for p in (mock.patch.object(autostart, "AUTOSTART_DIR", os.path.join(self.tmp, "autostart")),
                  mock.patch.object(autostart, "LOCAL_BIN", self.bin),
                  mock.patch.object(autostart, "IN_FLATPAK", False),
                  mock.patch.dict(os.environ, {"PATH": "/nonexistent"})):
            p.start()
            self.addCleanup(p.stop)
        self.config = Config(os.path.join(self.tmp, "config.json"))

    def install_launcher(self):
        path = os.path.join(self.bin, "hyperx-linux")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def read(self):
        with open(autostart.entry_path(APP_ID)) as f:
            return f.read()

    def test_the_installed_launcher_is_used_even_off_path(self):
        launcher = self.install_launcher()
        autostart.set_enabled(APP_ID, True)
        self.assertIn(f'Exec="{launcher}" --background\n', self.read())  # its folder has a space
        self.assertIn(f"Icon={APP_ID}\n", self.read())
        self.assertTrue(autostart.is_enabled(APP_ID))
        autostart.set_enabled(APP_ID, False)
        self.assertFalse(autostart.is_enabled(APP_ID))
        autostart.set_enabled(APP_ID, False)  # already off

    def test_a_checkout_runs_this_interpreter(self):
        self.assertEqual(autostart.launcher()[-3:], [autostart.sys.executable, "-m", "hyperx_linux"])

    @unittest.skipIf(GLib is None, "PyGObject not installed")
    def test_desktops_read_back_the_same_command(self):
        """GLib parses Exec as GNOME and most desktops do: key-file escapes, then quoting, then %% codes."""
        for argv in (["/home/my user/bin/hyperx-linux", "--background"],
                     ["/odd/$dir`with\"all\\of'them%s/hyperx-linux", "--background"]):
            with self.subTest(argv=argv), mock.patch.object(autostart, "launcher", lambda a=argv: a[:1]):
                autostart.set_enabled(APP_ID, True)
                keyfile = GLib.KeyFile()
                keyfile.load_from_file(autostart.entry_path(APP_ID), GLib.KeyFileFlags.NONE)
                exec_line = keyfile.get_string("Desktop Entry", "Exec")
                _ok, parsed = GLib.shell_parse_argv(exec_line.replace("%%", "%"))
                self.assertEqual(parsed, argv)

    def test_install_starts_at_login_unless_turned_off_in_the_app(self):
        self.install_launcher()
        autostart.install(APP_ID, "default", self.config)
        self.assertTrue(autostart.is_enabled(APP_ID))
        self.config["autostart"] = False  # the app's preference, which also removes the entry
        autostart.set_enabled(APP_ID, False)
        autostart.install(APP_ID, "default", self.config)  # installing again
        self.assertFalse(autostart.is_enabled(APP_ID))

    def test_no_autostart_is_remembered(self):
        self.install_launcher()
        autostart.install(APP_ID, "default", self.config)
        autostart.install(APP_ID, "off", self.config)  # install.sh --no-autostart
        self.assertFalse(autostart.is_enabled(APP_ID))
        autostart.install(APP_ID, "default", self.config)  # a later install.sh without it
        self.assertFalse(autostart.is_enabled(APP_ID))
        self.assertIs(Config(self.config.path)["autostart"], False)
        autostart.install(APP_ID, "on", self.config)
        self.assertTrue(autostart.is_enabled(APP_ID))

    def test_the_hidden_command(self):
        self.install_launcher()
        with mock.patch.object(cli, "Config", lambda: self.config), mock.patch("builtins.print") as printed:
            self.assertEqual(cli.main(["autostart", "default"]), 0)
            printed.assert_not_called()
        self.assertTrue(autostart.is_enabled(APP_ID))
        with self.assertRaises(SystemExit):
            cli.main(["autostart", "maybe"])
        with self.assertRaises(SystemExit):
            cli.main(["autostart"])


if __name__ == "__main__":
    unittest.main()
