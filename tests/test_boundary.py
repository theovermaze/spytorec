"""Tests for deciding where a track opens in the captured audio."""

import unittest

import numpy as np

import configparser

from spytorec.boundary import BLOCKSIZE, MAX_DELAY_MS, BoundaryTracker, settings_from_config


SR = 48000
CH = 2
BLOCK_MS = BLOCKSIZE / SR * 1000          # ~21.3ms


def _block(level: float) -> np.ndarray:
    """One captured block at a constant amplitude."""
    return np.full((BLOCKSIZE, CH), level, dtype=np.float32)


class BoundaryTest(unittest.TestCase):

    def setUp(self):
        self.tracker = BoundaryTracker(SR, preroll_seconds=5.0,
                                       capture_delay_ms=600, boundary_window_ms=800)

    def _fill(self, count: int, level: float = 0.5) -> None:
        for _ in range(count):
            self.tracker.push(_block(level))

    def _feed_held(self, levels) -> int:
        """Feeds blocks to a holding recording, returning how many were released."""
        return sum(len(self.tracker.push(_block(level))) for level in levels)

    def test_a_gap_far_from_the_estimate_does_not_open_a_held_recording(self):
        """A silence nowhere near the estimate is not the boundary."""
        self.tracker = BoundaryTracker(SR, capture_delay_ms=1800)
        self._fill(40, level=0.4)
        _, holding = self.tracker.begin(0)            # boundary predicted ~1.8s out
        self.assertTrue(holding)

        written = self._feed_held([0.0] * 4 + [0.4] * 4)

        self.assertEqual(written, 0, 'released on a gap nowhere near the estimate')
        self.assertTrue(self.tracker.holding)

    def test_a_gap_running_past_the_window_opens_where_it_ends(self):
        """The window closes mid-gap: no silence is written ahead of the track."""
        self._fill(40, level=0.4)
        self.tracker.begin(0)                         # boundary predicted ~600ms out

        written = []
        for level in [0.0] * 120 + [0.5] * 4:         # a 2.5s gap
            written += self.tracker.push(_block(level))
        written += self.tracker.end()

        self.assertEqual(len(written), 4, 'wrote the gap')
        self.assertGreater(min(np.min(b) for b in written), 0.0)

    def test_a_short_silence_at_the_window_edge_is_not_a_gap(self):
        self._fill(40, level=0.4)
        self.tracker.begin(0)
        edge = round(600 / BLOCK_MS) + round(800 / BLOCK_MS)

        written = self._feed_held([0.4] * edge + [0.0] * 2 + [0.5] * 4)
        written += len(self.tracker.end())

        self.assertGreater(written, 4, 'held past a short silence')

    # --- a quiet fade-in is part of the track -----------------------------

    def test_a_quiet_fade_in_in_the_buffer_is_kept(self):
        """A -90 dBFS opening is the track, not the gap before it."""
        self._fill(10, level=0.4)
        self._fill(6, level=0.0)
        self._fill(3, level=3e-5)
        self._fill(23, level=0.5)

        opening, holding = self.tracker.begin(20 * BLOCK_MS + self.tracker.capture_delay_ms)

        self.assertFalse(holding)
        self.assertEqual(len(opening), 26, 'trimmed the fade-in')

    def test_a_quiet_fade_in_after_a_held_gap_is_kept(self):
        self._fill(40, level=0.4)
        self.tracker.begin(200)

        written = self._feed_held([0.4] * 16 + [0.0] * 4 + [3e-5] * 3 + [0.5] * 4)
        written += len(self.tracker.end())

        self.assertEqual(written, 7, 'trimmed the fade-in')

    # --- a recording ends where the next track opens ----------------------

    def _record(self, levels) -> list:
        """Opens a recording on the buffer, then captures `levels` into it."""
        self._fill(40, level=0.4)
        opening, holding = self.tracker.begin(20 * BLOCK_MS + self.tracker.capture_delay_ms)
        self.assertFalse(holding)
        return opening + [b for level in levels for b in self.tracker.push(_block(level))]

    def test_the_writer_is_kept_behind_the_capture(self):
        written = self._record([0.4] * 30)

        self.assertEqual(len(written), 20, 'wrote the tail before the recording ended')

    def test_the_next_track_opening_after_a_gap_is_left_out(self):
        written = self._record([0.4] * 30 + [0.0] * 5 + [0.8] * 12)
        written += self.tracker.end(12 * BLOCK_MS + self.tracker.capture_delay_ms)

        self.assertEqual(len(written), 20 + 30 + 5)
        self.assertLess(max(np.max(b) for b in written), 0.8, 'kept the next track')

    def test_the_next_track_opening_without_a_gap_is_left_out_by_the_clock(self):
        written = self._record([0.4] * 30 + [0.8] * 12)
        written += self.tracker.end(12 * BLOCK_MS + self.tracker.capture_delay_ms)

        self.assertEqual(len(written), 20 + 30)

    def test_a_recording_with_no_next_track_is_written_whole(self):
        written = self._record([0.4] * 30)
        written += self.tracker.end()

        self.assertEqual(len(written), 20 + 30)

    # --- pause and resume -------------------------------------------------

    def _push(self, levels) -> list:
        return [b for level in levels for b in self.tracker.push(_block(level))]

    def test_a_pause_keeps_the_audio_still_on_its_way_and_drops_the_silence(self):
        written = self._record([0.4] * 30)
        self.tracker.pause()
        written += self._push([0.4] * 10 + [0.0] * 50)
        written += self.tracker.end()

        self.assertEqual(len(written), 20 + 30 + 10)
        self.assertGreater(min(np.max(b) for b in written), 0.0, 'wrote the pause')

    def test_a_resume_continues_from_the_first_sound(self):
        written = self._record([0.4] * 30)
        self.tracker.pause()
        written += self._push([0.4] * 5 + [0.0] * 40)
        self.tracker.resume()
        written += self._push([0.0] * 20 + [0.6] * 15)
        written += self.tracker.end()

        self.assertEqual(len(written), 20 + 30 + 5 + 15)
        self.assertGreater(min(np.max(b) for b in written), 0.0, 'wrote the pause')

    def test_sound_after_the_pause_settled_is_not_recorded(self):
        written = self._record([0.4] * 30)
        self.tracker.pause()
        written += self._push([0.0] * 5 + [0.3] * 10)
        written += self.tracker.end()

        self.assertEqual(len(written), 20 + 30)

    def test_a_pause_that_never_falls_silent_stops_after_the_delay_and_window(self):
        written = self._record([0.4] * 30)
        self.tracker.pause()
        written += self._push([0.4] * 200)
        written += self.tracker.end()

        budget = round((600 + 800) / BLOCK_MS)
        self.assertEqual(len(written), 20 + 30 + budget)

    def test_a_short_silence_before_the_pause_arrives_is_kept(self):
        written = self._record([0.4] * 30)
        self.tracker.pause()
        written += self._push([0.4] * 4 + [0.0] * 2 + [0.4] * 4 + [0.0] * 40)
        written += self.tracker.end()

        self.assertEqual(len(written), 20 + 30 + 10)

    def test_a_track_change_after_a_pause_does_not_trim_the_paused_recording(self):
        """The next track's opening never reached the tail, so nothing comes off it."""
        written = self._record([0.4] * 30)
        self.tracker.pause()
        written += self._push([0.0] * 10 + [0.8] * 12)
        written += self.tracker.end(12 * BLOCK_MS + self.tracker.capture_delay_ms)

        self.assertEqual(len(written), 20 + 30)
        self.assertLess(max(np.max(b) for b in written), 0.8, 'kept the next track')

    def test_a_recording_holding_for_its_boundary_ignores_a_pause(self):
        self._fill(40, level=0.4)
        _, holding = self.tracker.begin(0)
        self.assertTrue(holding)

        self.tracker.pause()

        self.assertFalse(self.tracker.paused)

    def test_a_new_recording_starts_unpaused(self):
        self._record([0.4] * 5)
        self.tracker.pause()
        self.tracker.end()

        self._fill(40, level=0.4)
        self.tracker.begin(20 * BLOCK_MS + self.tracker.capture_delay_ms)

        self.assertFalse(self.tracker.paused)

    # --- the estimate corrects itself -------------------------------------

    def _late_boundary(self, late_blocks: int) -> None:
        """One recording held for a boundary `late_blocks` past the estimate."""
        self._fill(40, level=0.4)
        self.tracker.begin(200)
        target = round((self.tracker.capture_delay_ms - 200) / BLOCK_MS)
        self._feed_held([0.4] * (target + late_blocks - 5) + [0.0] * 5 + [0.5] * 4)
        self.tracker.end()

    def test_boundaries_found_late_move_the_estimate_out(self):
        before = self.tracker.capture_delay_ms

        self._late_boundary(10)
        self._late_boundary(10)

        self.assertGreater(self.tracker.capture_delay_ms, before)

    def test_one_late_boundary_leaves_the_estimate_alone(self):
        """A single outlier is not the delay."""
        before = self.tracker.capture_delay_ms

        self._late_boundary(30)

        self.assertEqual(self.tracker.capture_delay_ms, before)

    def test_a_gap_already_in_the_buffer_leaves_the_estimate_alone(self):
        """Only a boundary waited for measures the delay."""
        self._fill(10, level=0.4)
        self._fill(6, level=0.0)
        self._fill(26, level=0.5)
        before = self.tracker.capture_delay_ms

        opening, holding = self.tracker.begin(20 * BLOCK_MS + before)

        self.assertFalse(holding)
        self.assertEqual(len(opening), 26, 'should have opened on the gap')
        self.assertEqual(self.tracker.capture_delay_ms, before)

    def test_a_gap_past_the_ceiling_does_not_walk_the_estimate_up(self):
        self.tracker = BoundaryTracker(SR, capture_delay_ms=3900)
        self._fill(40, level=0.4)
        self.tracker.begin(1000)                      # boundary predicted ~2.9s out

        self._feed_held([0.4] * 145 + [0.0] * 5 + [0.5] * 4)   # found at ~4.2s

        self.assertLessEqual(self.tracker.capture_delay_ms, 3900)

    def test_a_late_start_after_silence_is_learned_up_to_the_ceiling(self):
        """Spotify resumed from a pause: its audio arrives ~2.3s after the report."""
        for _ in range(3):
            self._fill(40, level=0.0)
            self.tracker.begin(0)
            self._feed_held([0.0] * 108 + [0.5] * 4)
            self.tracker.end()

        self.assertGreater(self.tracker.capture_delay_ms, 2000)

    # --- Spotify over MPRIS: the change is reported ~2.6s ahead of its audio --

    def test_a_change_reported_far_ahead_of_its_audio_is_cut_at_the_gap(self):
        self.tracker = BoundaryTracker(SR, preroll_seconds=5.0,
                                       capture_delay_ms=2600, boundary_window_ms=800)
        self._fill(40, level=0.4)
        opening, holding = self.tracker.begin(20 * BLOCK_MS + 2600)
        self.assertFalse(holding)
        old = opening + self._push([0.4] * 200)

        # Reported 20ms in; the audio process drains what is still on its way
        lead = 20
        drain = round((self.tracker.capture_delay_ms - lead) / BLOCK_MS)
        still_old, gap = round(2000 / BLOCK_MS), 19        # the old track plays 2s on
        new = drain - still_old - gap
        old += self._push([0.4] * still_old + [0.0] * gap + [0.8] * new)
        old += self.tracker.end(lead + drain * BLOCK_MS)

        self.assertEqual(len(old), 20 + 200 + still_old + gap, 'lost or gained audio at the end')
        self.assertLess(max(np.max(b) for b in old), 0.8, 'kept the next track')

        opening, holding = self.tracker.begin(lead + drain * BLOCK_MS + 5)
        self.assertFalse(holding)
        self.assertEqual(len(opening), new)
        self.assertTrue(all(np.max(b) == np.float32(0.8) for b in opening), 'opened on the old track')


class SettingsFromConfigTest(unittest.TestCase):

    def settings(self, delay, source_delay=600):
        cfg = configparser.ConfigParser()
        cfg['Recording'] = {'capture_delay_ms': delay}
        return settings_from_config(cfg, source_delay)

    def test_auto_starts_from_the_source(self):
        self.assertEqual(self.settings('auto', 2600)['capture_delay_ms'], 2600)
        self.assertEqual(self.settings(' AUTO ', 600)['capture_delay_ms'], 600)

    def test_a_number_overrides_the_source(self):
        self.assertEqual(self.settings('1200', 2600)['capture_delay_ms'], 1200)

    def test_nonsense_falls_back_to_the_source(self):
        self.assertEqual(self.settings('soon', 2600)['capture_delay_ms'], 2600)

    def test_the_ceiling_holds(self):
        self.assertEqual(self.settings('9000')['capture_delay_ms'], MAX_DELAY_MS)
        self.assertEqual(self.settings('auto', 9000)['capture_delay_ms'], MAX_DELAY_MS)

    def test_a_missing_key_means_auto(self):
        cfg = configparser.ConfigParser()
        cfg['Recording'] = {}
        self.assertEqual(settings_from_config(cfg, 2600)['capture_delay_ms'], 2600)


if __name__ == '__main__':
    unittest.main()
