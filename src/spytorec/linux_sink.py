"""Linux: an audio device of SpytoRec's own that only Spotify plays into.

A hardware output's monitor records every sound the desktop makes. Instead,
SpytoRec loads a sink of its own - a module-remap-sink onto the current
output, so Spotify stays audible, or a module-null-sink when listening is
off - moves Spotify's stream into it, and records that sink's monitor. The
same approach as SpotRec, with two differences:

- Every stream Spotify opens is moved, not just the first: `pactl subscribe`
  reports new and changed streams as they happen (no polling), and Spotify
  opens a new one after an output change or a restart.
- The monitor carries the audio after both the stream's and the sink's volume
  (measured: 50% on either leaves 12.5% of the level). With unity gain on,
  both are held at 100%; the listening volume belongs to the output behind
  the sink, which the recording never sees.

Works with PulseAudio and PipeWire (pipewire-pulse) through `pactl` (16+ for
its JSON output). Closing moves Spotify back and unloads the module; a sink
left behind by a crash is unloaded on the next start.
"""

import json
import logging
import re
import shutil
import subprocess
import threading
from typing import Callable, Dict, List, Optional

SINK_NAME = "spytorec"
SINK_DESCRIPTION = "SpytoRec"

_FULL_VOLUME = 65536
_PACTL_TIMEOUT = 5
_EVENT = re.compile(r"Event '(new|change)' on (sink-input|sink) #(\d+)")


def is_spotify(properties: Dict) -> bool:
    """True for a stream the Spotify client plays."""
    names = (properties.get("application.name"), properties.get("application.process.binary"))
    return any(str(n).strip().lower() == "spotify" for n in names if n)


class SpotifySink:
    """Owns SpytoRec's sink and keeps Spotify's streams in it."""

    def __init__(self, listen: bool = True, unity_gain: bool = True,
                 name: str = SINK_NAME, description: str = SINK_DESCRIPTION,
                 run: Callable = subprocess.run, popen: Callable = subprocess.Popen,
                 notify: Optional[Callable[[str], None]] = None):
        self.name = name
        self.description = description
        self.listen = listen
        self.unity_gain = unity_gain
        self.rate: Optional[int] = None
        self._run = run
        self._popen = popen
        self._notify = notify or (lambda message: None)

        self._module: Optional[str] = None
        self._master: Optional[str] = None
        self._index: Optional[int] = None
        self._watcher = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._closed = False
        self._warned_volume = False

    @property
    def monitor(self) -> str:
        """The capture device id: the sink's monitor source."""
        return f"{self.name}.monitor"

    @property
    def device_name(self) -> str:
        """The capture device's name as the audio backend lists it."""
        return f"Monitor of {self.description}"

    # --- lifecycle -----------------------------------------------------------

    def open(self) -> None:
        if shutil.which("pactl") is None:
            raise RuntimeError("pactl not found (install pulseaudio-utils, or libpulse on Arch)")

        self._unload_stale()
        self._master = self._pactl("get-default-sink").strip() or None

        props = f"sink_properties=device.description={self.description}"
        if self.listen and self._master:
            args = ["module-remap-sink", f"sink_name={self.name}", f"master={self._master}",
                    props, "channels=2", "remix=no"]
        else:
            args = ["module-null-sink", f"sink_name={self.name}", props, "channels=2"]
        self._module = self._pactl("load-module", *args).strip()

        sink = self._sink()
        if sink is None:
            self.close()
            raise RuntimeError(f"the sink {self.name} did not appear after loading it")
        self._index = sink["index"]
        self.rate = _rate(sink.get("sample_specification", ""))

        how = f"forwarding to {self._master}" if self.listen and self._master else "muted"
        logging.info(f"Audio device '{self.description}' ready ({how}, {self.rate}Hz)")

        if self.unity_gain:
            self._pin_sink(sink)
        # Watch before moving, so a stream Spotify opens in between is not missed
        self._watch()
        self._place_spotify()

    def close(self) -> None:
        """Moves Spotify back to the output and unloads the sink. Safe to repeat."""
        if self._closed:
            return
        self._closed = True

        if self._watcher is not None:
            try:
                self._watcher.terminate()
                self._watcher.wait(timeout=2)
            except Exception as e:
                logging.debug(f"pactl subscribe did not stop: {e}")
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._watcher is not None and self._watcher.stdout is not None:
            self._watcher.stdout.close()

        if self._module is None:
            return
        if self._master:
            for stream in self._spotify_streams():
                if stream["sink"] == self._index:
                    self._try_pactl("move-sink-input", str(stream["index"]), self._master)
        self._try_pactl("unload-module", self._module)
        logging.info(f"Audio device '{self.description}' removed")
        self._module = None

    # --- Spotify's streams ---------------------------------------------------

    def _place_spotify(self) -> None:
        """Moves each Spotify stream into the sink, at full volume if pinned."""
        with self._lock:
            if self._closed:
                return
            for stream in self._spotify_streams():
                index = str(stream["index"])
                if stream["sink"] != self._index:
                    if self._try_pactl("move-sink-input", index, self.name):
                        logging.info(f"Moved Spotify's stream #{index} into '{self.description}'")
                if self.unity_gain and _below_full(stream):
                    self._try_pactl("set-sink-input-volume", index, "100%")
                    self._warn_volume("Spotify's volume was below 100%; set it to 100% so the "
                                      "recording keeps its full level")
                if self.unity_gain and stream.get("mute"):
                    self._try_pactl("set-sink-input-mute", index, "0")

    def _spotify_streams(self) -> List[Dict]:
        try:
            streams = json.loads(self._pactl("-f", "json", "list", "sink-inputs") or "[]")
        except (RuntimeError, ValueError) as e:
            logging.debug(f"Could not list audio streams: {e}")
            return []
        return [s for s in streams if is_spotify(s.get("properties") or {})]

    def _pin_sink(self, sink: Dict) -> None:
        if _below_full(sink):
            self._try_pactl("set-sink-volume", self.name, "100%")
            self._warn_volume(f"'{self.description}' was below 100%; set it back so the "
                              f"recording keeps its full level")
        if sink.get("mute"):
            self._try_pactl("set-sink-mute", self.name, "0")

    def _warn_volume(self, message: str) -> None:
        logging.warning(message)
        if not self._warned_volume:
            self._warned_volume = True
            self._notify(message + " (change the listening volume on your speakers instead)")

    # --- watching for streams ------------------------------------------------

    def _watch(self) -> None:
        self._watcher = self._popen(["pactl", "subscribe"], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self._thread = threading.Thread(target=self._follow, name="pactl-subscribe", daemon=True)
        self._thread.start()

    def _follow(self) -> None:
        for line in self._watcher.stdout:
            if self._closed:
                break
            try:
                self._on_event(line)
            except Exception as e:
                logging.debug(f"Audio event not handled ({line.strip()}): {e}")
        if not self._closed:
            logging.warning("Lost the audio server's event stream; new Spotify streams "
                            "will not be moved into the SpytoRec device")

    def _on_event(self, line: str) -> None:
        match = _EVENT.search(line)
        if not match:
            return
        _, kind, index = match.groups()
        if kind == "sink-input":
            # Our own moves and volume changes come back here too; they find
            # nothing left to do, so they do not loop
            self._place_spotify()
        elif self.unity_gain and int(index) == self._index:
            sink = self._sink()
            if sink is not None:
                self._pin_sink(sink)

    # --- pactl ---------------------------------------------------------------

    def _sink(self) -> Optional[Dict]:
        try:
            sinks = json.loads(self._pactl("-f", "json", "list", "sinks") or "[]")
        except (RuntimeError, ValueError) as e:
            logging.debug(f"Could not list sinks: {e}")
            return None
        return next((s for s in sinks if s.get("name") == self.name), None)

    def _unload_stale(self) -> None:
        """Unloads a sink of this name left behind by an earlier run."""
        sink = self._sink()
        if sink is None:
            return
        owner = sink.get("owner_module")
        if owner is not None and self._try_pactl("unload-module", str(owner)):
            logging.info(f"Removed '{self.description}' left over from an earlier run")

    def _pactl(self, *args: str) -> str:
        try:
            result = self._run(["pactl", *args], capture_output=True, text=True,
                               timeout=_PACTL_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RuntimeError(f"pactl {args[0]} failed: {e}") from e
        if result.returncode != 0:
            raise RuntimeError(f"pactl {' '.join(args)}: {result.stderr.strip() or result.returncode}")
        return result.stdout

    def _try_pactl(self, *args: str) -> bool:
        try:
            self._pactl(*args)
            return True
        except RuntimeError as e:
            logging.warning(str(e))
            return False


def _below_full(node: Dict) -> bool:
    """True when any channel of a sink or stream is under 100%."""
    volume = node.get("volume") or {}
    return any(int(ch.get("value", _FULL_VOLUME)) < _FULL_VOLUME for ch in volume.values())


def _rate(spec: str) -> Optional[int]:
    """The rate out of a sample spec like 'float32le 2ch 48000Hz'."""
    match = re.search(r"(\d+)\s*Hz", spec or "")
    return int(match.group(1)) if match else None
