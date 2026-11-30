"""Tests for SpytoRec's own Linux audio device, against a fake pactl.

FakePulse keeps sinks, streams and modules as state and answers the pactl
commands SpotifySink runs, the way PulseAudio / pipewire-pulse would. Events
for `pactl subscribe` are pushed by the test.
"""

import json
import queue
import subprocess
import threading
import unittest
from unittest import mock

from spytorec.linux_sink import SpotifySink, is_spotify

SPEAKERS = "alsa_output.usb-Speaker__sink"
FULL = 65536


def _volume(value=FULL, channels=("front-left", "front-right")):
    return {ch: {"value": value, "value_percent": f"{round(value / FULL * 100)}%"} for ch in channels}


class FakeSubscribe:
    """Stands in for the `pactl subscribe` process."""

    def __init__(self):
        self.lines = queue.Queue()
        self.terminated = False

    @property
    def stdout(self):
        while True:
            line = self.lines.get()
            if line is None:
                return
            yield line

    def terminate(self):
        self.terminated = True
        self.lines.put(None)

    def wait(self, timeout=None):
        return 0


class FakePulse:
    def __init__(self):
        self.default = SPEAKERS
        self.sinks = {63: {"index": 63, "name": SPEAKERS, "owner_module": 1,
                           "sample_specification": "s32le 2ch 48000Hz", "mute": False,
                           "volume": _volume(26214)}}
        self.inputs = {}
        self.modules = {}
        self.commands = []
        self.next_index = 200
        self.subscribe = FakeSubscribe()
        self.lock = threading.Lock()

    def add_spotify(self, index=116, sink=63, volume=FULL, name="Spotify"):
        self.inputs[index] = {"index": index, "sink": sink, "mute": False,
                              "volume": _volume(volume, ("aux0", "aux1")),
                              "properties": {"application.name": name}}

    def add_other(self, index=300, sink=63):
        self.inputs[index] = {"index": index, "sink": sink, "mute": False, "volume": _volume(),
                              "properties": {"application.name": "Firefox"}}

    def sink_named(self, name):
        return next((s for s in self.sinks.values() if s["name"] == name), None)

    # --- subprocess.run / Popen ---------------------------------------------

    def run(self, cmd, **kwargs):
        with self.lock:
            args = cmd[1:]
            self.commands.append(args)
            try:
                out = self._answer(args)
            except KeyError as e:
                return subprocess.CompletedProcess(cmd, 1, "", f"No such entity {e}")
            return subprocess.CompletedProcess(cmd, 0, out, "")

    def popen(self, cmd, **kwargs):
        assert cmd == ["pactl", "subscribe"]
        return self.subscribe

    def _answer(self, args):
        if args == ["get-default-sink"]:
            return self.default + "\n"
        if args == ["-f", "json", "list", "sinks"]:
            return json.dumps(list(self.sinks.values()))
        if args == ["-f", "json", "list", "sink-inputs"]:
            return json.dumps(list(self.inputs.values()))
        if args[0] == "load-module":
            module = str(536870900 + len(self.modules))
            params = dict(a.split("=", 1) for a in args[2:])
            name = params["sink_name"]
            index = self.next_index
            self.next_index += 1
            self.sinks[index] = {"index": index, "name": name, "owner_module": module,
                                 "sample_specification": "float32le 2ch 48000Hz", "mute": False,
                                 "volume": _volume(), "module": args[1], "params": params}
            self.modules[module] = index
            return module + "\n"
        if args[0] == "unload-module":
            index = self.modules.pop(args[1])
            for stream in self.inputs.values():
                if stream["sink"] == index:
                    stream["sink"] = self.sink_named(self.default)["index"]
            del self.sinks[index]
            return ""
        if args[0] == "move-sink-input":
            self.inputs[int(args[1])]["sink"] = self.sink_named(args[2])["index"]
            return ""
        if args[0] == "set-sink-input-volume":
            stream = self.inputs[int(args[1])]
            stream["volume"] = _volume(FULL, tuple(stream["volume"]))
            return ""
        if args[0] == "set-sink-input-mute":
            self.inputs[int(args[1])]["mute"] = args[2] == "1"
            return ""
        if args[0] == "set-sink-volume":
            self.sink_named(args[1])["volume"] = _volume()
            return ""
        if args[0] == "set-sink-mute":
            self.sink_named(args[1])["mute"] = args[2] == "1"
            return ""
        raise AssertionError(f"unexpected pactl {args}")


class SpotifySinkTest(unittest.TestCase):

    def setUp(self):
        self.pulse = FakePulse()
        self.enterContext(mock.patch("spytorec.linux_sink.shutil.which", return_value="/usr/bin/pactl"))
        self.notes = []

    def sink(self, **kwargs):
        sink = SpotifySink(run=self.pulse.run, popen=self.pulse.popen,
                           notify=self.notes.append, **kwargs)
        self.addCleanup(sink.close)
        return sink

    def ours(self):
        return self.pulse.sink_named("spytorec")

    def event(self, sink, line):
        """Delivers one `pactl subscribe` line and waits until it is handled."""
        sink._on_event(line)

    # --- opening -------------------------------------------------------------

    def test_listening_forwards_to_the_current_output(self):
        sink = self.sink()
        sink.open()

        ours = self.ours()
        self.assertEqual(ours["module"], "module-remap-sink")
        self.assertEqual(ours["params"]["master"], SPEAKERS)
        self.assertEqual(ours["params"]["remix"], "no")
        self.assertEqual(sink.monitor, "spytorec.monitor")
        self.assertEqual(sink.device_name, "Monitor of SpytoRec")
        self.assertEqual(sink.rate, 48000)

    def test_not_listening_uses_a_null_sink(self):
        self.sink(listen=False).open()
        self.assertEqual(self.ours()["module"], "module-null-sink")

    def test_spotify_is_moved_in_and_nothing_else(self):
        self.pulse.add_spotify()
        self.pulse.add_other()
        self.sink().open()

        self.assertEqual(self.pulse.inputs[116]["sink"], self.ours()["index"])
        self.assertEqual(self.pulse.inputs[300]["sink"], 63)

    def test_spotify_is_found_by_its_binary_too(self):
        self.assertTrue(is_spotify({"application.process.binary": "spotify"}))
        self.assertTrue(is_spotify({"application.name": "Spotify"}))
        self.assertFalse(is_spotify({"application.name": "Firefox"}))
        self.assertFalse(is_spotify({}))

    def test_a_sink_left_by_a_crash_is_unloaded_first(self):
        self.pulse.run(["pactl", "load-module", "module-null-sink", "sink_name=spytorec"])
        stale = self.ours()["owner_module"]
        self.sink().open()

        self.assertIn(["unload-module", stale], self.pulse.commands)
        self.assertEqual(sum(s["name"] == "spytorec" for s in self.pulse.sinks.values()), 1)

    def test_open_without_pactl_raises(self):
        with mock.patch("spytorec.linux_sink.shutil.which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "pactl not found"):
                SpotifySink().open()

    def test_a_failing_load_raises(self):
        run = self.pulse.run
        def refuse(cmd, **kw):
            if cmd[1] == "load-module":
                return subprocess.CompletedProcess(cmd, 1, "", "Module initialization failed")
            return run(cmd, **kw)
        sink = SpotifySink(run=refuse, popen=self.pulse.popen)
        with self.assertRaisesRegex(RuntimeError, "Module initialization failed"):
            sink.open()

    # --- volume --------------------------------------------------------------

    def test_unity_gain_sets_spotify_to_full_volume_and_says_so(self):
        self.pulse.add_spotify(volume=32768)
        with self.assertLogs(level="WARNING"):
            self.sink().open()

        self.assertTrue(all(ch["value"] == FULL for ch in self.pulse.inputs[116]["volume"].values()))
        self.assertEqual(len(self.notes), 1)

    def test_without_unity_gain_volumes_are_left_alone(self):
        self.pulse.add_spotify(volume=32768)
        self.sink(unity_gain=False).open()

        self.assertEqual(self.pulse.inputs[116]["volume"]["aux0"]["value"], 32768)
        self.assertFalse(any(c[0] == "set-sink-input-volume" for c in self.pulse.commands))

    def test_turning_the_sink_down_is_undone(self):
        sink = self.sink()
        sink.open()
        self.ours()["volume"] = _volume(32768)

        with self.assertLogs(level="WARNING"):
            self.event(sink, f"Event 'change' on sink #{self.ours()['index']}\n")

        self.assertEqual(self.ours()["volume"]["front-left"]["value"], FULL)

    def test_changes_to_other_sinks_are_ignored(self):
        sink = self.sink()
        sink.open()
        before = len(self.pulse.commands)

        self.event(sink, "Event 'change' on sink #63\n")

        self.assertEqual(len(self.pulse.commands), before)

    def test_the_user_is_told_once(self):
        sink = self.sink()
        self.pulse.add_spotify(volume=32768)
        with self.assertLogs(level="WARNING"):
            sink.open()
            self.pulse.inputs[116]["volume"] = _volume(1000, ("aux0", "aux1"))
            self.event(sink, "Event 'change' on sink-input #116\n")
        self.assertEqual(len(self.notes), 1)

    # --- following new streams -----------------------------------------------

    def test_a_stream_spotify_opens_later_is_moved_in(self):
        sink = self.sink()
        sink.open()
        self.pulse.add_spotify(index=420)

        self.event(sink, "Event 'new' on sink-input #420\n")

        self.assertEqual(self.pulse.inputs[420]["sink"], self.ours()["index"])

    def test_a_spotify_stream_moved_out_again_is_brought_back(self):
        self.pulse.add_spotify()
        sink = self.sink()
        sink.open()
        self.pulse.inputs[116]["sink"] = 63

        self.event(sink, "Event 'change' on sink-input #116\n")

        self.assertEqual(self.pulse.inputs[116]["sink"], self.ours()["index"])

    def test_our_own_changes_do_not_loop(self):
        self.pulse.add_spotify()
        sink = self.sink()
        sink.open()
        before = len(self.pulse.commands)

        self.event(sink, "Event 'change' on sink-input #116\n")

        # Only the listing: the stream is already in place at full volume
        self.assertEqual(self.pulse.commands[before:], [["-f", "json", "list", "sink-inputs"]])

    def test_events_arrive_through_pactl_subscribe(self):
        sink = self.sink()
        sink.open()
        self.pulse.add_spotify(index=421)
        moved = threading.Event()
        real = sink._place_spotify
        def place():
            real()
            moved.set()
        sink._place_spotify = place

        self.pulse.subscribe.lines.put("Event 'new' on sink-input #421\n")

        self.assertTrue(moved.wait(2))
        self.assertEqual(self.pulse.inputs[421]["sink"], self.ours()["index"])

    def test_unrelated_events_are_ignored(self):
        sink = self.sink()
        sink.open()
        before = len(self.pulse.commands)

        for line in ("Event 'new' on client #393\n", "Event 'remove' on sink-input #116\n", "garbage\n"):
            self.event(sink, line)

        self.assertEqual(len(self.pulse.commands), before)

    # --- closing -------------------------------------------------------------

    def test_close_moves_spotify_back_and_unloads(self):
        self.pulse.add_spotify()
        sink = self.sink()
        sink.open()
        module = self.ours()["owner_module"]

        sink.close()

        self.assertEqual(self.pulse.inputs[116]["sink"], 63)
        self.assertIn(["unload-module", module], self.pulse.commands)
        self.assertIsNone(self.ours())
        self.assertTrue(self.pulse.subscribe.terminated)

    def test_close_twice_is_harmless(self):
        sink = self.sink()
        sink.open()
        sink.close()
        before = len(self.pulse.commands)
        sink.close()
        self.assertEqual(len(self.pulse.commands), before)

    def test_close_before_open_does_nothing(self):
        sink = self.sink()
        sink.close()
        self.assertEqual(self.pulse.commands, [])


if __name__ == "__main__":
    unittest.main()
