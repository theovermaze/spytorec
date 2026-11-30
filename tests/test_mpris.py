"""Tests for the Linux MPRIS track source, driven by mocked D-Bus traffic.

Signals are real jeepney messages, serialised and parsed back the way they
arrive from the bus, so variants reach the source in jeepney's real shape.
The router is a fake: it answers the source's method calls and hands each
signal to the filters the source registered, as jeepney's router would.
"""

import contextlib
import queue
import threading
import unittest
from unittest import mock

from spytorec.spotify import linux_mpris
from spytorec.spotify.linux_mpris import (
    BUS_NAME, OBJECT_PATH, PLAYER_INTERFACE, MprisSource, _JEEPNEY_AVAILABLE, _art_url, _track_id,
)

if _JEEPNEY_AVAILABLE:
    from jeepney import DBusAddress, HeaderFields, new_error, new_method_return, new_signal
    from jeepney.low_level import Parser

OWNER = ":1.130"
TRACK_US = 173_840_000


def _meta(track="76h4Gjxuev41FTF9NX8xWz", title="Kapitel 1.1", artists=("Mark Forster",),
          album="Giraffenaffen 4 - Winterzeit", length=TRACK_US, number=2,
          art="https://i.scdn.co/image/ab67616d0000b273a59b27f19e3c0fb0935210d7"):
    """Metadata as the Spotify client sends it (a{sv})."""
    return {
        "mpris:trackid": ("o", f"/com/spotify/track/{track}"),
        "mpris:length": ("t", length),
        "mpris:artUrl": ("s", art),
        "xesam:album": ("s", album),
        "xesam:albumArtist": ("as", list(artists)),
        "xesam:artist": ("as", list(artists)),
        "xesam:autoRating": ("d", 0.56),
        "xesam:discNumber": ("i", 1),
        "xesam:title": ("s", title),
        "xesam:trackNumber": ("i", number),
        "xesam:url": ("s", f"https://open.spotify.com/track/{track}"),
    }


def _from_bus(msg, sender):
    """The message as the bus delivers it: stamped with its sender, wire-encoded."""
    msg.header.fields[HeaderFields.sender] = sender
    parser = Parser()
    parser.add_data(msg.serialise(serial=7))
    return parser.get_next_message()


def properties_changed(sender=OWNER, **props):
    """PropertiesChanged on the Player interface; values are (signature, value)."""
    emitter = DBusAddress(OBJECT_PATH, interface="org.freedesktop.DBus.Properties")
    return _from_bus(new_signal(emitter, "PropertiesChanged", "sa{sv}as",
                                (PLAYER_INTERFACE, props, [])), sender)


def seeked(position_us, sender=OWNER):
    emitter = DBusAddress(OBJECT_PATH, interface=PLAYER_INTERFACE)
    return _from_bus(new_signal(emitter, "Seeked", "x", (position_us,)), sender)


def name_owner_changed(old, new, name=BUS_NAME):
    emitter = DBusAddress("/org/freedesktop/DBus", interface="org.freedesktop.DBus")
    return _from_bus(new_signal(emitter, "NameOwnerChanged", "sss", (name, old, new)),
                     "org.freedesktop.DBus")


class FakeRouter:
    """Answers method calls like Spotify and the bus would, and routes signals."""

    def __init__(self, owner=OWNER, metadata=None, status="Playing", position=0):
        self.owner = owner
        self.metadata = _meta() if metadata is None else metadata
        self.status = status
        self.position = position
        self.matches = []
        self.filters = []
        self.calls = []

    def send_and_get_reply(self, msg, timeout=None):
        member = msg.header.fields[HeaderFields.member]
        self.calls.append(member if member != "Get" else f"Get {msg.body[1]}")
        if member == "AddMatch":
            self.matches.append(msg.body[0])
            return new_method_return(msg)
        if member == "GetNameOwner":
            if not self.owner:
                return new_error(msg, "org.freedesktop.DBus.Error.NameHasNoOwner", "s", ("no owner",))
            return new_method_return(msg, "s", (self.owner,))
        if member == "GetAll":
            return new_method_return(msg, "a{sv}", ({
                "Metadata": ("a{sv}", self.metadata),
                "PlaybackStatus": ("s", self.status),
                "Position": ("x", self.position),
            },))
        if member == "Get" and msg.body[1] == "Position":
            return new_method_return(msg, "v", (("x", self.position),))
        raise AssertionError(f"unexpected call {member}")

    def filter(self, rule, *, queue=None, bufsize=1):
        self.filters.append((rule, queue))
        return contextlib.nullcontext(queue)

    def deliver(self, msg):
        """Hands a signal to every filter whose rule matches, as jeepney does."""
        for rule, q in self.filters:
            if rule.matches(msg):
                q.put(msg)


@unittest.skipUnless(_JEEPNEY_AVAILABLE, "jeepney is not installed")
class MprisSourceTest(unittest.TestCase):

    def setUp(self):
        self.now = 1000.0
        clock = mock.Mock(monotonic=lambda: self.now)
        self.enterContext(mock.patch.object(linux_mpris, "time", clock))
        self.router = FakeRouter()

    def connect(self):
        @contextlib.contextmanager
        def open_router(bus="SESSION"):
            yield self.router
        self.enterContext(mock.patch.object(linux_mpris, "open_dbus_router", open_router))
        src = MprisSource({})
        src.connect()
        self.addCleanup(src.close)
        return src

    def signal(self, src, msg):
        """Routes one signal through the router's filters and applies it."""
        self.router.deliver(msg)
        src._handle(src._signals.get_nowait())

    # --- connecting --------------------------------------------------------

    def test_connect_subscribes_to_spotify_and_reads_its_state(self):
        src = self.connect()

        self.assertEqual(len(self.router.matches), 3)
        self.assertTrue(all(f"sender='{BUS_NAME}'" in rule or "NameOwnerChanged" in rule
                            for rule in self.router.matches))
        self.assertTrue(any("arg0='org.mpris.MediaPlayer2.spotify'" in rule
                            for rule in self.router.matches))
        pb = src.get_playback()
        self.assertTrue(pb["is_playing"])
        self.assertEqual(pb["item"]["id"], "76h4Gjxuev41FTF9NX8xWz")

    def test_connect_reads_the_whole_track(self):
        self.router.position = 121_509_003
        pb = self.connect().get_playback()

        item = pb["item"]
        self.assertEqual(pb["progress_ms"], 121_509)
        self.assertEqual(item["name"], "Kapitel 1.1")
        self.assertEqual([a["name"] for a in item["artists"]], ["Mark Forster"])
        self.assertEqual(item["album"]["name"], "Giraffenaffen 4 - Winterzeit")
        self.assertEqual(item["track_number"], 2)
        self.assertEqual(item["duration_ms"], 173_840)
        self.assertEqual(item["album"]["release_date"], "0000")
        self.assertEqual(item["album"]["images"],
                         [{"url": "https://i.scdn.co/image/ab67616d0000b273a59b27f19e3c0fb0935210d7"}])

    def test_connect_without_spotify_running_waits_for_it(self):
        self.router.owner = None
        src = self.connect()

        self.assertIsNone(src.get_playback())
        self.assertNotIn("GetAll", self.router.calls)

    def test_connect_without_a_session_bus_raises(self):
        def no_bus(bus="SESSION"):
            raise OSError("no DBUS_SESSION_BUS_ADDRESS")
        self.enterContext(mock.patch.object(linux_mpris, "open_dbus_router", no_bus))
        with self.assertRaisesRegex(RuntimeError, "session bus"):
            MprisSource({}).connect()

    def test_connect_without_jeepney_raises(self):
        self.enterContext(mock.patch.object(linux_mpris, "_JEEPNEY_AVAILABLE", False))
        with self.assertRaisesRegex(RuntimeError, "jeepney"):
            MprisSource({}).connect()

    def test_connect_does_not_count_as_a_change(self):
        src = self.connect()
        self.assertFalse(src._changed.is_set())

    # --- track changes -----------------------------------------------------

    def test_a_new_track_id_is_a_track_change(self):
        src = self.connect()
        self.now += 5
        self.router.position = 0

        self.signal(src, properties_changed(Metadata=("a{sv}", _meta(
            track="2baPyOY4j9zbpyHUFKrwIK", title="Wir schmücken unseren Weihnachtsbaum",
            artists=("Die YOGINIES",), number=1, length=181_413_000))))

        pb = src.get_playback()
        self.assertEqual(pb["item"]["id"], "2baPyOY4j9zbpyHUFKrwIK")
        self.assertEqual(pb["item"]["name"], "Wir schmücken unseren Weihnachtsbaum")
        self.assertEqual(pb["progress_ms"], 0)
        self.assertTrue(src._changed.is_set(), "the engine was not woken")
        self.assertIn("Get Position", self.router.calls)

    def test_the_position_runs_on_from_the_track_change(self):
        src = self.connect()
        self.signal(src, properties_changed(Metadata=("a{sv}", _meta(track="next"))))

        self.now += 1.25

        self.assertEqual(src.get_playback()["progress_ms"], 1250)

    def test_a_stale_position_from_the_previous_track_is_ignored(self):
        src = self.connect()
        self.router.position = 179_000_000      # past the new track's length
        self.signal(src, properties_changed(Metadata=("a{sv}", _meta(track="short", length=60_000_000))))

        self.assertEqual(src.get_playback()["progress_ms"], 0)

    def test_metadata_for_the_same_track_is_no_track_change(self):
        src = self.connect()
        self.now += 3
        self.signal(src, properties_changed(Metadata=("a{sv}", _meta(art="https://i.scdn.co/image/other"))))

        self.assertFalse(src._changed.is_set())
        pb = src.get_playback()
        self.assertEqual(pb["progress_ms"], 3000, "the position was reset")
        self.assertEqual(pb["item"]["album"]["images"], [{"url": "https://i.scdn.co/image/other"}])

    # --- pause, resume, seek -----------------------------------------------

    def test_pause_and_resume_keep_the_track(self):
        src = self.connect()
        self.now += 2
        self.router.position = 2_000_000
        self.signal(src, properties_changed(PlaybackStatus=("s", "Paused")))

        paused = src.get_playback()
        self.assertFalse(paused["is_playing"])
        self.assertEqual(paused["item"]["id"], "76h4Gjxuev41FTF9NX8xWz")
        self.assertTrue(src._changed.is_set())

        self.now += 30                          # the clock stands still while paused
        self.assertEqual(src.get_playback()["progress_ms"], 2000)

        src._changed.clear()
        self.signal(src, properties_changed(PlaybackStatus=("s", "Playing")))
        self.now += 1
        resumed = src.get_playback()
        self.assertTrue(resumed["is_playing"])
        self.assertEqual(resumed["item"]["id"], "76h4Gjxuev41FTF9NX8xWz")
        self.assertEqual(resumed["progress_ms"], 3000)
        self.assertTrue(src._changed.is_set())

    def test_a_seek_moves_the_position_but_is_no_change(self):
        src = self.connect()
        self.signal(src, seeked(170_940_000))

        pb = src.get_playback()
        self.assertEqual(pb["progress_ms"], 170_940)
        self.assertEqual(pb["item"]["id"], "76h4Gjxuev41FTF9NX8xWz")
        self.assertFalse(src._changed.is_set())

    def test_the_position_never_runs_past_the_track(self):
        src = self.connect()
        self.signal(src, seeked(173_350_000))
        self.now += 5

        self.assertEqual(src.get_playback()["progress_ms"], 173_840)

    def test_stopped_reads_as_nothing_playing(self):
        src = self.connect()
        self.signal(src, properties_changed(PlaybackStatus=("s", "Stopped")))

        self.assertIsNone(src.get_playback())

    # --- other senders and Spotify coming and going ------------------------

    def test_signals_from_another_player_are_ignored(self):
        src = self.connect()
        self.signal(src, properties_changed(sender=":1.99",
                                            Metadata=("a{sv}", _meta(track="intruder"))))

        self.assertEqual(src.get_playback()["item"]["id"], "76h4Gjxuev41FTF9NX8xWz")
        self.assertFalse(src._changed.is_set())

    def test_spotify_quitting_reads_as_nothing_playing(self):
        src = self.connect()
        self.signal(src, name_owner_changed(OWNER, ""))

        self.assertIsNone(src.get_playback())
        self.assertTrue(src._changed.is_set())

    def test_spotify_starting_is_picked_up(self):
        self.router.owner = None
        src = self.connect()

        self.router.metadata = _meta(track="fresh", title="Neu")
        self.signal(src, name_owner_changed("", ":1.200"))

        self.assertEqual(src.get_playback()["item"]["id"], "fresh")
        self.signal(src, properties_changed(sender=":1.200", PlaybackStatus=("s", "Paused")))
        self.assertFalse(src.get_playback()["is_playing"])

    def test_another_names_owner_change_is_ignored(self):
        src = self.connect()
        self.signal(src, name_owner_changed(":1.5", "", name="org.mpris.MediaPlayer2.vlc"))

        self.assertIsNotNone(src.get_playback())

    # --- the listener thread and wait() ------------------------------------

    def test_a_signal_wakes_a_waiting_engine(self):
        src = self.connect()
        woke = threading.Event()

        def engine():
            src.wait(5)
            woke.set()

        waiter = threading.Thread(target=engine)
        waiter.start()
        self.router.deliver(properties_changed(PlaybackStatus=("s", "Paused")))
        self.assertTrue(woke.wait(2), "wait() did not return on the signal")
        waiter.join(2)
        self.assertFalse(src.get_playback()["is_playing"])

    def test_wait_times_out_without_a_change(self):
        src = self.connect()
        with mock.patch.object(src._changed, "wait", return_value=False) as wait:
            src.wait(0.5)
        wait.assert_called_once_with(0.5)

    def test_close_stops_the_listener(self):
        src = self.connect()
        thread = src._thread
        src.close()
        self.assertFalse(thread.is_alive())


class CaptureDelayTest(unittest.TestCase):

    def test_mpris_starts_from_the_measured_spotify_delay(self):
        self.assertEqual(MprisSource.capture_delay_ms, 2600)


class TrackIdTest(unittest.TestCase):

    def test_an_object_path_gives_the_spotify_id(self):
        self.assertEqual(_track_id({"mpris:trackid": "/com/spotify/track/abc123"}), "abc123")

    def test_an_older_uri_gives_the_spotify_id(self):
        self.assertEqual(_track_id({"mpris:trackid": "spotify:track:abc123"}), "abc123")

    def test_no_track_id_falls_back_to_artist_and_title(self):
        meta = {"mpris:trackid": "/org/mpris/MediaPlayer2/TrackList/NoTrack",
                "xesam:title": "Song", "xesam:artist": ["A"]}
        made = _track_id(meta)
        self.assertTrue(made.startswith("local:"))
        self.assertEqual(made, _track_id(dict(meta, **{"mpris:trackid": ""})))

    def test_nothing_to_go_on_gives_no_id(self):
        self.assertEqual(_track_id({}), "")


class ArtUrlTest(unittest.TestCase):

    def test_the_cdn_url_is_kept(self):
        url = "https://i.scdn.co/image/ab67616d0000b273"
        self.assertEqual(_art_url(url), url)

    def test_the_old_open_spotify_url_is_rewritten(self):
        self.assertEqual(_art_url("https://open.spotify.com/image/ab67616d0000b273"),
                         "https://i.scdn.co/image/ab67616d0000b273")

    def test_no_url_gives_none(self):
        self.assertIsNone(_art_url(""))


if __name__ == "__main__":
    unittest.main()
