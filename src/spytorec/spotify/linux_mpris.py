"""Linux track source: follows the Spotify desktop client over MPRIS (D-Bus).
No Web API, credentials, Premium, or quota.

Driven by signals, not polling. jeepney's router thread receives Spotify's
PropertiesChanged and Seeked, and the bus's NameOwnerChanged for Spotify; a
listener thread applies them to a snapshot that get_playback() reads without
a D-Bus round trip, and wakes the engine through wait(). Position is not part
of PropertiesChanged (MPRIS spec), so it is read once when the track or the
playback status changes, taken from Seeked, and run on the monotonic clock in
between.

What the Spotify client (1.2.x) does, as observed:
- One PropertiesChanged carries the whole Metadata at a track change, well
  before the new track is audible: its audio reaches the capture 2.57-2.71s
  later (measured), as Spotify buffers that far ahead of its output, and
  Position reads 0 for ~0.5-1s. capture_delay_ms = auto starts the
  BoundaryTracker from that delay (capture_delay_ms below); it then holds
  for the gap and keeps learning.
- Seeked also fires on its own in a track's last seconds (a clock re-sync), so
  a seek only moves the position: mpris:trackid alone decides a track change.
- mpris:trackid is an object path, /com/spotify/track/<id>. Its last part is
  the Web API's track id, so blocklist ``id:`` entries match across sources.
- No release date (the year tag falls back to "0000").
"""

import hashlib
import logging
import queue
import re
import threading
import time
from contextlib import ExitStack
from typing import Dict, List, Optional

from spytorec.spotify.base import TrackSource, make_playback

try:
    from jeepney import DBusAddress, HeaderFields, MatchRule, Properties, message_bus
    from jeepney.io.threading import Proxy, open_dbus_router
    from jeepney.wrappers import unwrap_msg
    _JEEPNEY_AVAILABLE = True
except ImportError:
    _JEEPNEY_AVAILABLE = False

BUS_NAME = "org.mpris.MediaPlayer2.spotify"
OBJECT_PATH = "/org/mpris/MediaPlayer2"
PLAYER_INTERFACE = "org.mpris.MediaPlayer2.Player"
_PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
_DBUS_NAME = "org.freedesktop.DBus"
_DBUS_PATH = "/org/freedesktop/DBus"
_NO_TRACK = "/org/mpris/MediaPlayer2/TrackList/NoTrack"

# Seconds a D-Bus call may take before it is given up on
_CALL_TIMEOUT = 2.0

# Older clients pointed artUrl at a host that no longer serves the image
_OLD_ART_PREFIX = "https://open.spotify.com/image/"
_ART_PREFIX = "https://i.scdn.co/image/"


class MprisSource(TrackSource):
    name = "Linux / Spotify (MPRIS)"
    needs_auth = False
    # Measured: the audio of a new track reaches the capture 2.57-2.71s after
    # its Metadata signal (Spotify buffers that much ahead of its output)
    capture_delay_ms = 2600

    def __init__(self, cfg, bus_name: str = BUS_NAME):
        self.cfg = cfg
        self._bus_name = bus_name
        self._player = None
        self._router = None
        self._exit = ExitStack()
        self._signals: "queue.Queue" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._changed = threading.Event()

        # The snapshot get_playback() reads; guarded by _lock
        self._lock = threading.Lock()
        self._owner: Optional[str] = None
        self._metadata: Dict = {}
        self._status = "Stopped"
        self._position_us = 0
        self._position_at = time.monotonic()

    # --- lifecycle -----------------------------------------------------------

    def connect(self) -> None:
        if not _JEEPNEY_AVAILABLE:
            raise RuntimeError("the jeepney package is not installed (pip install jeepney)")

        self._player = DBusAddress(OBJECT_PATH, bus_name=self._bus_name,
                                   interface=PLAYER_INTERFACE)
        try:
            self._router = self._exit.enter_context(open_dbus_router(bus="SESSION"))
            self._subscribe()
        except Exception as e:
            self._exit.close()
            self._router = None
            raise RuntimeError(f"could not reach the D-Bus session bus: {e}") from e

        # Subscribed first, so nothing between this read and the listener is lost
        self._owner = self._name_owner()
        if self._owner:
            self._load()
        else:
            logging.info("Spotify is not on the session bus yet; waiting for it")
        # The engine reads this state first anyway; only later changes wake it
        self._changed.clear()

        self._thread = threading.Thread(target=self._listen, name="mpris-listener",
                                        daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._signals.put(None)  # wakes the listener
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        self._exit.close()
        self._router = None

    def _subscribe(self) -> None:
        """Asks the bus for Spotify's signals and routes them to the listener."""
        props = MatchRule(type="signal", sender=self._bus_name, path=OBJECT_PATH,
                          interface=_PROPERTIES_INTERFACE, member="PropertiesChanged")
        props.add_arg_condition(0, PLAYER_INTERFACE)
        seeked = MatchRule(type="signal", sender=self._bus_name, path=OBJECT_PATH,
                           interface=PLAYER_INTERFACE, member="Seeked")
        owner = MatchRule(type="signal", sender=_DBUS_NAME, path=_DBUS_PATH,
                          interface=_DBUS_NAME, member="NameOwnerChanged")
        owner.add_arg_condition(0, self._bus_name)

        bus = Proxy(message_bus, self._router, timeout=_CALL_TIMEOUT)
        for rule in (props, seeked, owner):
            bus.AddMatch(rule)

        # Locally, signals carry Spotify's unique name, not the well-known one
        # the bus matched on: route by path and member instead, and check the
        # sender against the owner in _handle().
        for rule in (MatchRule(type="signal", path=OBJECT_PATH),
                     MatchRule(type="signal", interface=_DBUS_NAME, member="NameOwnerChanged")):
            self._exit.enter_context(self._router.filter(rule, queue=self._signals))

    # --- what the engine reads -----------------------------------------------

    def get_playback(self) -> Optional[Dict]:
        with self._lock:
            if not self._owner or self._status == "Stopped":
                return None
            meta = dict(self._metadata)
            playing = self._status == "Playing"
            position_us = self._position_now(time.monotonic())

        track_id = _track_id(meta)
        if not track_id:
            return None

        length_us = _int(meta.get("mpris:length"))
        if length_us:
            position_us = min(position_us, length_us)

        return make_playback(
            is_playing=playing,
            progress_ms=position_us // 1000,
            track_id=track_id,
            name=meta.get("xesam:title"),
            duration_ms=length_us // 1000,
            track_number=meta.get("xesam:trackNumber"),
            artists=_strings(meta.get("xesam:artist")),
            album_name=meta.get("xesam:album"),
            release_date=None,  # MPRIS carries no release date
            art_url=_art_url(meta.get("mpris:artUrl")),
        )

    def wait(self, timeout: float) -> None:
        """Returns when the track or playback status changes, or after `timeout`."""
        if self._changed.wait(timeout):
            self._changed.clear()

    # --- signals -------------------------------------------------------------

    def _listen(self) -> None:
        while not self._stop.is_set():
            try:
                msg = self._signals.get(timeout=0.5)
            except queue.Empty:
                continue
            if msg is None:
                break
            try:
                self._handle(msg)
            except Exception as e:
                logging.debug(f"MPRIS signal not applied: {e}")

    def _handle(self, msg) -> None:
        """Applies one signal to the snapshot."""
        received_at = time.monotonic()
        fields = msg.header.fields
        member = fields.get(HeaderFields.member)

        if member == "NameOwnerChanged":
            name, _, new_owner = msg.body
            if name == self._bus_name:
                self._owner_changed(new_owner or None)
            return

        sender = fields.get(HeaderFields.sender)
        if self._owner is not None and sender != self._owner:
            return  # another player on the same object path

        if member == "PropertiesChanged":
            interface, changed, _ = msg.body
            if interface == PLAYER_INTERFACE:
                self._apply(changed, received_at)
        elif member == "Seeked":
            # Only the position moves: Spotify also sends this near a track's end
            with self._lock:
                self._set_position(msg.body[0], received_at)

    def _owner_changed(self, owner: Optional[str]) -> None:
        if owner:
            logging.info("Spotify appeared on the session bus")
        else:
            logging.info("Spotify left the session bus")

        with self._lock:
            self._owner = owner
            self._metadata = {}
            self._status = "Stopped"
            self._set_position(0, time.monotonic())

        if owner:
            self._load()
        self._changed.set()

    def _apply(self, props: Dict, received_at: float) -> None:
        """Takes changed Player properties (name -> variant)."""
        values = {name: _value(v) for name, v in props.items()}
        read_position = False
        changed = False

        with self._lock:
            if "Metadata" in values:
                meta = {key: _value(v) for key, v in (values["Metadata"] or {}).items()}
                if _track_id(meta) != _track_id(self._metadata):
                    # A new track: from its start until the position is read
                    changed = True
                    read_position = True
                    self._set_position(0, received_at)
                self._metadata = meta

            if "PlaybackStatus" in values and values["PlaybackStatus"] != self._status:
                changed = True
                read_position = True
                # The clock stops or starts here: settle the position first
                self._set_position(self._position_now(received_at), received_at)
                self._status = values["PlaybackStatus"]

            if "Position" in values:
                read_position = False
                self._set_position(values["Position"], received_at)

        if read_position:
            self._read_position()
        if changed:
            self._changed.set()

    # --- D-Bus calls ---------------------------------------------------------

    def _call(self, msg):
        return unwrap_msg(self._router.send_and_get_reply(msg, timeout=_CALL_TIMEOUT))

    def _name_owner(self) -> Optional[str]:
        try:
            return Proxy(message_bus, self._router, timeout=_CALL_TIMEOUT) \
                .GetNameOwner(self._bus_name)[0] or None
        except Exception as e:
            logging.debug(f"Spotify has no MPRIS owner: {e}")
            return None

    def _load(self) -> None:
        """Reads the whole player state, on start or when Spotify appears."""
        try:
            props = self._call(Properties(self._player).get_all())[0]
        except Exception as e:
            logging.debug(f"MPRIS GetAll failed: {e}")
            return
        self._apply(props, time.monotonic())

    def _read_position(self) -> None:
        try:
            position = _value(self._call(Properties(self._player).get("Position"))[0])
        except Exception as e:
            logging.debug(f"MPRIS Position read failed: {e}")
            return

        now = time.monotonic()
        with self._lock:
            length_us = _int(self._metadata.get("mpris:length"))
            if length_us and _int(position) > length_us:
                return  # still the previous track's position
            self._set_position(position, now)

    # --- position clock (call with _lock held) -------------------------------

    def _set_position(self, position_us, at: float) -> None:
        self._position_us = max(0, _int(position_us))
        self._position_at = at

    def _position_now(self, now: float) -> int:
        if self._status != "Playing":
            return self._position_us
        return self._position_us + int((now - self._position_at) * 1_000_000)


def _value(variant):
    """Unwraps a D-Bus variant, which jeepney hands over as (signature, value)."""
    if isinstance(variant, tuple) and len(variant) == 2 and isinstance(variant[0], str):
        return variant[1]
    return variant


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _strings(value) -> List[str]:
    if isinstance(value, str):
        return [value]
    return [str(v) for v in (value or []) if v]


def _track_id(meta: Dict) -> str:
    """Spotify's track id from mpris:trackid, or one made from artist and title."""
    raw = str(meta.get("mpris:trackid") or "").rstrip("/")
    if raw and raw != _NO_TRACK:
        # "/com/spotify/track/<id>", or "spotify:track:<id>" from older clients
        return re.split(r"[/:]", raw)[-1]

    title = meta.get("xesam:title")
    if not title:
        return ""
    artist = ", ".join(_strings(meta.get("xesam:artist")))
    digest = hashlib.sha1(f"{artist}\x1f{title}".encode("utf-8", "ignore")).hexdigest()[:16]
    return "local:" + digest


def _art_url(url) -> Optional[str]:
    if not url:
        return None
    url = str(url)
    if url.startswith(_OLD_ART_PREFIX):
        return _ART_PREFIX + url[len(_OLD_ART_PREFIX):]
    return url
