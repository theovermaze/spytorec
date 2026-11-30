"""Saving must retain recoverable audio when metadata or destination fails."""

import configparser
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf
from mutagen.flac import FLAC

from spytorec.config import DEFAULT_CONFIG
from spytorec.recording import finalize, is_incomplete


TRACK = {'id': 'one', 'name': 'Song', 'artists': [{'name': 'Artist'}],
         'album': {'name': 'Album', 'release_date': '2024', 'images': []},
         'track_number': 1}


def config(out_dir):
    cfg = configparser.ConfigParser()
    cfg.read_dict(DEFAULT_CONFIG)
    cfg['Recording']['output_directory'] = str(out_dir)
    return cfg


class FinalizeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / '.tmp_audio.flac'
        self.cfg = config(self.root)
        sf.write(self.path, np.random.default_rng(0).uniform(-0.5, 0.5, (24000, 2)),
                 48000, subtype='PCM_24')

    def save(self):
        return finalize(self.path, self.root, TRACK, '{title}', 'flac', self.cfg)

    def test_tagging_failure_preserves_original_audio_and_reports_path(self):
        before = self.path.read_bytes()
        with mock.patch('spytorec.recording.FLAC.save', side_effect=OSError('disk full')), \
             self.assertLogs(level='ERROR'):
            result = self.save()
        self.assertFalse(result['ok'])
        recovery = Path(result['recovery_path'])
        self.assertTrue(recovery.exists())
        self.assertIn('disk full', result['error'])
        self.assertEqual(recovery.read_bytes(), before)

    def test_move_failure_preserves_the_original_readable_audio(self):
        before = self.path.read_bytes()
        with mock.patch.object(Path, 'replace', side_effect=PermissionError('destination locked')), \
             self.assertLogs(level='ERROR'):
            result = self.save()
        self.assertFalse(result['ok'])
        self.assertEqual(result['recovery_path'], str(self.path.resolve()))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(sf.info(self.path).frames, 24000)

    def test_partial_metadata_write_does_not_damage_the_original(self):
        before = self.path.read_bytes()
        def damage_copy(audio):
            Path(audio.filename).write_bytes(b'damaged')
            raise OSError('metadata write failed')
        with mock.patch('spytorec.recording.FLAC.save', autospec=True, side_effect=damage_copy), \
             self.assertLogs(level='ERROR'):
            result = self.save()
        self.assertFalse(result['ok'])
        recovery = Path(result['recovery_path'])
        self.assertEqual(recovery.read_bytes(), before)
        self.assertFalse(list(self.root.glob('.tmp_tag_*')))

    def test_small_recording_is_retained_for_inspection(self):
        sf.write(self.path, np.zeros((1024, 2)), 48000, subtype='PCM_24')
        with self.assertLogs(level='WARNING'):
            result = self.save()
        self.assertFalse(result['ok'])
        self.assertTrue(self.path.exists())
        self.assertEqual(result['recovery_path'], str(self.path.resolve()))

    def test_successful_save_is_tagged_and_moved(self):
        result = self.save()
        saved = self.root / 'Artist' / 'Album' / 'Song.flac'
        self.assertTrue(result['ok'])
        self.assertFalse(self.path.exists())
        self.assertEqual(FLAC(saved)['title'], ['Song'])
        self.assertEqual(sf.info(saved).frames, 24000)

    def test_a_saved_recording_keeps_the_recording_permissions(self):
        for mode in (0o644, 0o640):
            sf.write(self.path, np.random.default_rng(0).uniform(-0.5, 0.5, (24000, 2)),
                     48000, subtype='PCM_24')
            self.path.chmod(mode)
            result = finalize(self.path, self.root, TRACK, f'{{title}} {mode:o}', 'flac', self.cfg)
            saved = self.root / 'Artist' / 'Album' / result['path']
            self.assertEqual(saved.stat().st_mode & 0o777, mode)

    # --- tags ------------------------------------------------------------

    def tags(self, track=TRACK, fmt='{title}'):
        result = finalize(self.path, self.root, track, fmt, 'flac', self.cfg)
        self.assertTrue(result['ok'])
        return FLAC(next(self.root.rglob(result['path'])))

    def test_a_track_keeps_its_own_album(self):
        tags = self.tags()
        self.assertEqual(tags['album'], ['Album'])
        self.assertEqual(tags['tracknumber'], ['01'])
        self.assertEqual(tags['date'], ['2024'])
        self.assertNotIn('albumartist', tags)

    def test_a_folder_is_tagged_as_one_album_in_recording_order(self):
        self.cfg['Naming']['organize_by'] = 'folder'
        self.cfg['Naming']['folder'] = 'Weihnachtslieder für Kinder. Vol. 1'
        tags = self.tags(dict(TRACK, index=7), '{index} - {title}')
        self.assertEqual(tags['album'], ['Weihnachtslieder für Kinder. Vol. 1'], 'the tag keeps the dots')
        self.assertEqual(tags['tracknumber'], ['07'])
        self.assertEqual(tags['albumartist'], ['Various Artists'])
        self.assertEqual(tags['artist'], ['Artist'])

    def test_the_folder_album_artist_can_be_set_or_left_out(self):
        self.cfg['Naming']['organize_by'] = 'folder'
        self.cfg['Naming']['folder'] = 'Advent'
        self.cfg['Naming']['folder_album_artist'] = 'Familie'
        self.assertEqual(self.tags(dict(TRACK, index=1))['albumartist'], ['Familie'])

    def test_no_folder_album_artist_writes_none(self):
        self.cfg['Naming']['organize_by'] = 'folder'
        self.cfg['Naming']['folder'] = 'Advent'
        self.cfg['Naming']['folder_album_artist'] = ''
        self.assertNotIn('albumartist', self.tags(dict(TRACK, index=1)))

    def test_folder_mode_without_a_name_keeps_the_track_album(self):
        self.cfg['Naming']['organize_by'] = 'folder'
        self.assertEqual(self.tags()['album'], ['Album'])

    def test_an_unknown_year_is_left_out(self):
        track = dict(TRACK, album=dict(TRACK['album'], release_date='0000'))
        self.assertNotIn('date', self.tags(track))

    # --- replacing an incomplete recording -------------------------------

    def saved(self, name, frames):
        path = self.root / 'Artist' / 'Album' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        sf.write(path, np.zeros((frames, 2)), 48000, subtype='PCM_24')
        return path

    def test_a_recording_well_short_of_its_track_is_incomplete(self):
        stub = self.saved('Song.flac', 48000 * 2)
        self.assertTrue(is_incomplete(stub, dict(TRACK, duration_ms=60000)))
        self.assertFalse(is_incomplete(stub, dict(TRACK, duration_ms=6000)), 'within 5 s')
        self.assertFalse(is_incomplete(stub, TRACK), 'unknown length')
        self.assertFalse(is_incomplete(stub, dict(TRACK, duration_ms=0)))

    def test_an_unreadable_recording_counts_as_incomplete(self):
        broken = self.saved('Song.flac', 1)
        broken.write_bytes(b'not audio')
        self.assertTrue(is_incomplete(broken, dict(TRACK, duration_ms=60000)))

    def test_a_longer_recording_replaces_the_incomplete_one(self):
        stub = self.saved('Song.flac', 4800)
        result = finalize(self.path, self.root, dict(TRACK, replaces=str(stub)),
                          '{title}', 'flac', self.cfg)
        self.assertTrue(result['ok'])
        self.assertEqual(result['path'], 'Song.flac')
        self.assertEqual(sf.info(stub).frames, 24000)
        self.assertEqual(len(list(stub.parent.glob('*.flac'))), 1)

    def test_a_shorter_recording_keeps_both(self):
        longer = self.saved('Song.flac', 48000)
        result = finalize(self.path, self.root, dict(TRACK, replaces=str(longer)),
                          '{title}', 'flac', self.cfg)
        self.assertTrue(result['ok'])
        self.assertNotEqual(result['path'], 'Song.flac')
        self.assertEqual(sf.info(longer).frames, 48000)

    def test_an_incomplete_recording_under_another_name_is_removed(self):
        stub = self.saved('Old name.flac', 4800)
        result = finalize(self.path, self.root, dict(TRACK, replaces=str(stub)),
                          '{title}', 'flac', self.cfg)
        self.assertTrue(result['ok'])
        self.assertFalse(stub.exists())
        self.assertEqual(sf.info(stub.parent / 'Song.flac').frames, 24000)
