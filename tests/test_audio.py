"""The audio engine's PipeWire graphs, built without running PipeWire."""
import json
import os
import subprocess
import tempfile
import unittest
import wave
from unittest import mock

from hyperx_linux import audio as A


def node_names(graph):
    return {n["name"] for n in graph["nodes"]}


def ports_exist(test, graph):
    names = node_names(graph)
    for link in graph["links"]:
        for end in (link["output"], link["input"]):
            test.assertIn(end.split(":")[0], names, end)
    for end in graph["inputs"] + graph["outputs"]:
        test.assertIn(end.split(":")[0], names, end)


class Spatial(unittest.TestCase):
    def test_speaker_angles_follow_width(self):
        narrow, wide = A.speaker_directions(0), A.speaker_directions(1)
        self.assertEqual((narrow["FL"], narrow["FR"], narrow["RL"]), ((0, 15), (0, 345), (0, 165)))
        self.assertEqual((wide["FL"], wide["RR"]), ((0, 75), (0, 255)))
        self.assertEqual((narrow["FC"], narrow["SL"], narrow["SR"]), ((0, 0), (0, 90), (0, 270)))

    def test_every_direction_has_an_impulse_response(self):
        for width in (0, 0.25, 0.5, 0.75, 1):
            for el, az in A.speaker_directions(width).values():
                path = A.hrir_file(el, az)
                self.assertTrue(os.path.exists(path), path)
        with wave.open(A.hrir_file(0, 90)) as w:
            self.assertEqual((w.getnchannels(), w.getframerate()), (2, 44100))

    def test_spatial_graph(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(A, "CACHE_DIR", tmp):
            graph, positions = A.output_graph(A.OutputSettings(spatial=True, experience="immersion"))
        self.assertEqual(positions, list(A.CHANNELS))
        self.assertEqual(len(graph["inputs"]), 8)
        self.assertEqual(len(graph["outputs"]), 2)
        convolvers = [n for n in graph["nodes"] if n["label"] == "convolver"]
        self.assertEqual(len(convolvers), 16 + 2)  # two ears per speaker, plus the room
        mixers = {n["name"]: n for n in graph["nodes"] if n["label"] == "mixer"}
        self.assertEqual(len(mixers["mixL"]["control"]), 8)  # a mixer has 8 inputs at most
        self.assertEqual(sum(n["label"].startswith("bq_") for n in graph["nodes"]), 20)
        ports_exist(self, graph)

    def test_equalizer_only_graph_is_stereo(self):
        graph, positions = A.output_graph(A.OutputSettings(eq=(3,) + (0,) * 9))
        self.assertEqual((positions, len(graph["inputs"])), (["FL", "FR"], 2))
        self.assertFalse(any(n["label"] == "convolver" for n in graph["nodes"]))
        first = next(n for n in graph["nodes"] if n["name"] == "eqL0")
        self.assertEqual(first["control"]["Gain"], 3.0)
        ports_exist(self, graph)

    def test_eq_params_clamp(self):
        params = A.eq_params((20, -20) + (0,) * 8)
        self.assertEqual((params["eqL0:Gain"], params["eqR1:Gain"]), (8.0, -8.0))

    def test_room_tail_has_unit_energy(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(A, "CACHE_DIR", tmp):
            path = A.room_ir("balanced")
            with wave.open(path) as w:
                raw = w.readframes(w.getnframes())
        samples = [int.from_bytes(raw[i:i + 3], "little", signed=True) / (2 ** 23 - 1) for i in range(0, len(raw), 3)]
        for ear in (0, 1):
            self.assertAlmostEqual(sum(v * v for v in samples[ear::2]), 1.0, places=2)
        self.assertIsNone(A.room_ir("performance"))


class Microphone(unittest.TestCase):
    def test_nothing_to_filter(self):
        self.assertIsNone(A.mic_graph(A.MicSettings()))
        self.assertIsNone(A.mic_graph(A.MicSettings(noise="webrtc")))
        self.assertFalse(A.MicSettings().needed)

    def test_chain_order_and_ports(self):
        graph = A.mic_graph(A.MicSettings(noise="rnnoise", highpass=True, preset="low"), "/x/librnnoise_ladspa.so")
        self.assertEqual([n["name"] for n in graph["nodes"]], ["rnnoise", "highpass", "voice0", "voice1"])
        self.assertEqual(graph["links"][0], {"output": "rnnoise:Output", "input": "highpass:In"})
        self.assertEqual((graph["inputs"], graph["outputs"]), (["rnnoise:Input"], ["voice1:Out"]))
        self.assertEqual(graph["nodes"][0]["plugin"], "/x/librnnoise_ladspa.so")
        self.assertEqual(graph["nodes"][3]["control"], {"Freq": 1500.0, "Q": 0.5, "Gain": -5.0})  # NGENUITY's low boost

    def test_webrtc_alone_is_the_new_microphone(self):
        conf = A.mic_config(A.MicSettings(noise="webrtc"), "src", "snk", "hyperx_linux_mic.t", "Headset")
        self.assertIn("libpipewire-module-echo-cancel", conf)
        self.assertNotIn("libpipewire-module-filter-chain", conf)
        self.assertIn('source.props = { node.name = "hyperx_linux_mic.t"', conf)
        self.assertIn('target.object = "snk"', conf)  # echo reference: what the headset plays

    def test_webrtc_then_filters(self):
        conf = A.mic_config(A.MicSettings(noise="webrtc", preset="mid"), "src", None, "hyperx_linux_mic.t", "H")
        self.assertIn('node.name = "hyperx_linux_mic.t.webrtc"', conf)
        self.assertIn('target.object = "hyperx_linux_mic.t.webrtc"', conf)  # the filter chain listens to it
        self.assertIn('playback.props = { node.name = "hyperx_linux_mic.t" media.class = "Audio/Source" }', conf)


class Config(unittest.TestCase):
    def test_spa_quotes_keys_with_spaces(self):
        self.assertEqual(A._spa({"Gain 1": 0.5, "node.name": "x", "flags": [True]}),
                         '{ "Gain 1" = 0.5 node.name = "x" flags = [ true ] }')

    def test_output_config_targets_the_headset(self):
        conf = A.output_config(A.OutputSettings(spatial=True), "alsa_output.usb-x", "hyperx_linux_output.t", "H")
        self.assertIn('target.object = "alsa_output.usb-x"', conf)
        self.assertIn('audio.position = [ "FL" "FR" "FC" "LFE" "RL" "RR" "SL" "SR" ]', conf)
        self.assertIn(f'node.description = "H ({A._("Spatial 7.1")})"', conf)


class PipeWireState(unittest.TestCase):
    DUMP = [
        {"id": 50, "type": "PipeWire:Interface:Device",
         "info": {"props": {"device.vendor.id": "0x03f0", "device.product.id": "0x02cc"}}},
        {"id": 51, "type": "PipeWire:Interface:Node",
         "info": {"props": {"device.id": 50, "media.class": "Audio/Sink", "node.name": "alsa_output.hx"}}},
        {"id": 52, "type": "PipeWire:Interface:Node",
         "info": {"props": {"device.id": 50, "media.class": "Audio/Source", "node.name": "alsa_input.hx"}}},
        {"id": 53, "type": "PipeWire:Interface:Node",
         "info": {"props": {"media.class": "Audio/Sink", "node.name": "hyperx_linux_output.03f0_02cc"}}},
        {"id": 60, "type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
         "metadata": [{"subject": 0, "key": "default.audio.sink", "value": {"name": "alsa_output.hx"}},
                      {"subject": 0, "key": "default.configured.audio.sink",
                       "value": {"name": "hyperx_linux_output.03f0_02cc"}}]},
    ]

    def test_find_headset_nodes(self):
        self.assertEqual(A.find_nodes(0x03F0, 0x02CC, self.DUMP), {"sink": "alsa_output.hx", "source": "alsa_input.hx"})
        self.assertEqual(A.find_nodes(0x03F0, 0x0001, self.DUMP), {})

    def test_default_prefers_the_configured_one(self):
        self.assertEqual(A.default_node("sink", self.DUMP), "hyperx_linux_output.03f0_02cc")
        self.assertIsNone(A.default_node("source", self.DUMP))
        self.assertEqual(A.node_id("hyperx_linux_output.03f0_02cc", self.DUMP), 53)

    def test_controls(self):
        with mock.patch.object(A, "noise_options", lambda: (("off", "Off"), ("webrtc", "WebRTC"))):
            plain = A.AudioEngine(1, 2, "H", lambda k, v: None)
            with_hw_eq = A.AudioEngine(1, 2, "H", lambda k, v: None, hardware_eq=True)
        self.assertTrue(plain.handles("software_eq"))
        self.assertFalse(with_hw_eq.handles("software_eq"))  # the headset's own EQ is used instead
        self.assertEqual(plain.output_name, "hyperx_linux_output.0001_0002")


class FakePipeWire:
    """Stands in for pw-dump, pw-cli and pw-metadata (audio._run), recording every call."""

    def __init__(self, objects, names=True):
        self.objects, self.names, self.calls = list(objects), names, []

    def __call__(self, argv, timeout=10):
        self.calls.append(argv)
        out, err = "", ""
        if argv[0] == "pw-dump":
            pattern = argv[1] if len(argv) > 1 else None
            found = [o for o in self.objects if pattern is None
                     or (o.get("info") or {}).get("props", {}).get("node.name") == pattern]
            out = json.dumps(found)
        elif argv[:2] == ["pw-cli", "set-param"]:
            target = argv[2]
            known = {str(o["id"]) for o in self.objects}
            if self.names:
                known |= {(o.get("info") or {}).get("props", {}).get("node.name") for o in self.objects}
            if target not in known:
                err = f"Error: \"set-param: unknown global '{target}'\"\n"
        return subprocess.CompletedProcess(argv, 0, out, err)

    def full_dumps(self):
        return sum(1 for a in self.calls if a == ["pw-dump"])


class EngineCalls(unittest.TestCase):
    """How many PipeWire commands each change costs: an EQ drag runs one per tick."""

    def engine(self, pw):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        e = A.AudioEngine(0x03F0, 0x02CC, "H", lambda k, v: None, runtime_dir=tmp.name)
        patcher = mock.patch.object(A, "_run", pw)
        patcher.start()
        self.addCleanup(patcher.stop)
        return e

    def test_an_eq_tick_is_one_pw_cli_call_by_name(self):
        pw = FakePipeWire(PipeWireState.DUMP)
        e = self.engine(pw)
        with mock.patch.object(A.Engine, "running", True), mock.patch.object(e, "_update_output") as update:
            e.apply("software_eq", [3.0] * len(A.EQ_BANDS), live=True)
        update.assert_not_called()  # no restart, no gap in the sound
        self.assertEqual(len(pw.calls), 1)
        self.assertEqual(pw.calls[0][:3], ["pw-cli", "set-param", "hyperx_linux_output.03f0_02cc"])

    def test_a_pw_cli_without_names_gets_the_id_from_a_one_node_dump(self):
        pw = FakePipeWire(PipeWireState.DUMP, names=False)
        e = self.engine(pw)
        with mock.patch.object(A.Engine, "running", True), mock.patch.object(e, "_update_output") as update:
            e.apply("software_eq", [3.0] * len(A.EQ_BANDS), live=True)
        update.assert_not_called()
        self.assertEqual([a[:3] for a in pw.calls], [["pw-cli", "set-param", "hyperx_linux_output.03f0_02cc"],
                                                     ["pw-dump", "hyperx_linux_output.03f0_02cc"],
                                                     ["pw-cli", "set-param", "53"]])
        self.assertEqual(pw.full_dumps(), 0)

    def test_a_graph_that_is_gone_is_started_again(self):
        pw = FakePipeWire([o for o in PipeWireState.DUMP if o["id"] != 53])  # e.g. PipeWire restarted
        e = self.engine(pw)
        with mock.patch.object(A.Engine, "running", True), mock.patch.object(e, "_update_output") as update:
            e.apply("software_eq", [3.0] * len(A.EQ_BANDS), live=True)
        update.assert_called_once()

    def test_starting_a_graph_reads_the_whole_graph_once(self):
        pw = FakePipeWire([o for o in PipeWireState.DUMP if o["id"] not in (53, 60)])
        e = self.engine(pw)
        ours = {"id": 53, "type": "PipeWire:Interface:Node",
                "info": {"props": {"media.class": "Audio/Sink", "node.name": e.output_name}}}
        with mock.patch.object(A.Engine, "start", lambda engine, config: pw.objects.append(ours)), \
                mock.patch.object(A.Engine, "check"), mock.patch.object(A.Engine, "running", False), \
                mock.patch.object(A, "_hrirs_ready"):
            e.apply("spatial", True)
        self.assertEqual(pw.full_dumps(), 1)  # the headset and the default device, from the same dump
        self.assertIn(["pw-dump", e.output_name], pw.calls)  # waiting for our node: that node only
        self.assertEqual(pw.calls[-1][:5], ["pw-metadata", "-n", "default", "0", "default.configured.audio.sink"])

    def test_a_pw_dump_that_finds_nothing_by_name_is_slow_but_works(self):
        pw = FakePipeWire([o for o in PipeWireState.DUMP if o["id"] not in (53, 60)])
        e = self.engine(pw)
        ours = {"id": 53, "type": "PipeWire:Interface:Node",
                "info": {"props": {"media.class": "Audio/Sink", "node.name": e.output_name}}}

        def no_names(argv, timeout=10):  # a pw-dump where a name matches nothing
            if argv[0] == "pw-dump" and len(argv) > 1:
                return subprocess.CompletedProcess(argv, 0, "[]", "")
            return pw(argv, timeout)
        clock = iter(range(0, 100, 3))
        with mock.patch.object(A, "_run", no_names), \
                mock.patch.object(A.Engine, "start", lambda engine, config: pw.objects.append(ours)), \
                mock.patch.object(A.Engine, "check"), mock.patch.object(A.Engine, "running", False), \
                mock.patch.object(A, "_hrirs_ready"), mock.patch.object(A.time, "sleep"), \
                mock.patch.object(A.time, "monotonic", lambda: next(clock)):
            e.apply("spatial", True)  # no "didn't create the node" error

    def test_a_refused_graph_fails_at_once(self):
        pw = FakePipeWire([o for o in PipeWireState.DUMP if o["id"] != 53])
        e = self.engine(pw)
        refused = ValueError("PipeWire refused the output graph: bad config")
        with mock.patch.object(A.Engine, "start"), mock.patch.object(A.Engine, "check", side_effect=refused), \
                mock.patch.object(A.Engine, "running", False), mock.patch.object(A, "_hrirs_ready"), \
                mock.patch.object(A.time, "sleep") as sleep:
            with self.assertRaises(ValueError) as caught:
                e.apply("spatial", True)
        self.assertIs(caught.exception, refused)
        sleep.assert_not_called()  # not NODE_WAIT for a node that won't come


class EngineProcess(unittest.TestCase):
    def test_check_reports_a_pipewire_that_ended(self):
        with tempfile.TemporaryDirectory() as tmp:
            e = A.Engine("output-test", tmp)
            e.check()  # never started: nothing to report
            with open(e.log, "w") as f:
                f.write("failed to create context\n")
            e._proc = mock.Mock(poll=lambda: None)
            e.check()  # still running
            e._proc = mock.Mock(poll=lambda: 1)
            with self.assertRaisesRegex(ValueError, "refused the output-test graph: failed to create context"):
                e.check()


if __name__ == "__main__":
    unittest.main()
