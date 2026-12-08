import json
import os
import tempfile
import threading
import unittest

from hyperx_linux.config import DEFAULTS, Config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "hyperx-linux", "config.json")

    def on_disk(self) -> dict:
        with open(self.path) as f:
            return json.load(f)

    def test_cli_change_survives_the_apps_next_save(self):
        app = Config(self.path)  # loaded at startup
        Config(self.path).set_device_value("Cloud3S", "buttons", {"mute": "run:true"})  # hyperx-linux set
        app.set_device_value("Cloud3S", "sidetone", True)
        app["low_battery"] = 15
        disk = self.on_disk()
        self.assertEqual(disk["devices"]["Cloud3S"], {"buttons": {"mute": "run:true"}, "sidetone": True})
        self.assertEqual(disk["low_battery"], 15)
        self.assertEqual(app.device("Cloud3S")["buttons"], {"mute": "run:true"})  # the app sees it too

    def test_device_returns_a_copy(self):
        cfg = Config(self.path)
        cfg.set_device_value("D", "eq", 1)
        saved = cfg.device("D")
        cfg.set_device_value("D", "sidetone", True)  # e.g. the GTK thread while a worker reads `saved`
        self.assertEqual(saved, {"eq": 1})
        saved["eq"] = 5
        self.assertEqual(cfg.device("D"), {"eq": 1, "sidetone": True})
        self.assertEqual(cfg.device("unknown"), {})
        self.assertNotIn("unknown", cfg["devices"])  # reading doesn't add an entry

    def test_stale_values_in_memory_are_not_written_back(self):
        app = Config(self.path)
        Config(self.path)["low_battery"] = 30
        app["notify_mic"] = False
        self.assertEqual(self.on_disk()["low_battery"], 30)
        self.assertEqual(app["low_battery"], 30)

    def test_last_writer_wins_on_the_same_key(self):
        app, cli = Config(self.path), Config(self.path)
        cli.set_device_value("D", "eq", 1)
        app.set_device_value("D", "eq", 2)
        self.assertEqual(self.on_disk()["devices"]["D"]["eq"], 2)

    def test_damaged_file_keeps_what_the_app_knows(self):
        app = Config(self.path)
        app.set_device_value("D", "eq", 1)
        with open(self.path, "w") as f:
            f.write("{not json")
        app.set_device_value("D", "sidetone", True)
        self.assertEqual(self.on_disk()["devices"]["D"], {"eq": 1, "sidetone": True})

    def test_top_level_that_is_not_an_object_is_ignored(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump([1, 2], f)
        self.assertEqual(Config(self.path).data, DEFAULTS)

    def test_concurrent_writers_lose_nothing(self):
        configs = [Config(self.path) for _ in range(4)]

        def write(n, cfg):
            for i in range(25):
                cfg.set_device_value(f"D{n}", f"k{i}", i)

        threads = [threading.Thread(target=write, args=(n, c)) for n, c in enumerate(configs)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        devices = self.on_disk()["devices"]
        for n in range(4):
            self.assertEqual(len(devices[f"D{n}"]), 25, n)


if __name__ == "__main__":
    unittest.main()
