"""Names and paths a recording is saved under."""

import configparser
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import soundfile

from spytorec import recording
from spytorec.recording import fit_path, get_final_path, finalize, find_recording, next_index
from spytorec.utils import clean_field, clean_filename, unreserved


def track(artist='Artist', album='Album', title='Title'):
    return {'artists': [{'name': artist}], 'album': {'name': album, 'release_date': '2020'},
            'name': title, 'track_number': 4}


def config(organize_by='artist/album'):
    cfg = configparser.ConfigParser()
    cfg['Naming'] = {'organize_by': organize_by}
    cfg['Recording'] = {'overwrite_existing': 'false'}
    cfg['SafetyChecks'] = {'validate_file_integrity': 'false'}
    return cfg


class UnreservedTests(unittest.TestCase):

    def test_reserved_device_names_are_renamed(self):
        for name, cleaned in [('CON', 'CON_'), ('nul', 'nul_'), ('Com1.flac', 'Com1_.flac'),
                              ('LPT9', 'LPT9_'), ('Aux .mp3', 'Aux _.mp3'), ('Aux. Mix', 'Aux_. Mix')]:
            self.assertEqual(unreserved(name), cleaned)

    def test_names_that_only_start_like_a_device_are_kept(self):
        for name in ['Console', 'Nullify', 'COM10', 'Con Te Partirò', '02. CON - Aux']:
            self.assertEqual(unreserved(name), name)

    def test_only_whole_path_parts_are_renamed(self):
        _, path = get_final_path(Path('/Music'), track('CON', 'Nul', 'Aux'),
                                 '{artist} - {title}', 'flac', config())
        self.assertEqual(path, Path('/Music/CON_/Nul_/CON - Aux.flac'))


class CleanFilenameTests(unittest.TestCase):

    def test_control_characters_are_stripped(self):
        self.assertEqual(clean_filename('Ti\x00t\x01le\x1f\t\n'), 'Title')

    def test_a_cut_leaves_no_trailing_dot(self):
        self.assertEqual(clean_filename('A' * 199 + '. B'), 'A' * 199)


class CleanFieldTests(unittest.TestCase):

    def test_dots_and_colons_become_dashes(self):
        self.assertEqual(clean_field('Kapitel 1.1'), 'Kapitel 1-1')
        self.assertEqual(clean_field('Teil 2: Ende'), 'Teil 2- Ende')
        self.assertEqual(clean_field('Dr. Who...'), 'Dr- Who---')

    def test_other_illegal_characters_are_still_stripped(self):
        self.assertEqual(clean_field('A/B?C*'), 'ABC')

    def test_empty_values_fall_back(self):
        self.assertEqual(clean_field(''), 'unknown')
        self.assertEqual(clean_field(None), 'unknown')

    def test_title_and_folders_are_cleaned_but_the_format_keeps_its_dot(self):
        _, path = get_final_path(Path('/Music'), track('Mr. X', 'Vol. 2: Live', 'Kapitel 1.1'),
                                 '{track_no}. {artist} - {title}', 'flac', config())
        self.assertEqual(path, Path('/Music/Mr- X/Vol- 2- Live/04. Mr- X - Kapitel 1-1.flac'))


class FolderAndIndexTests(unittest.TestCase):
    """organize_by = folder and the {index} field, for recording a playlist."""

    FORMAT = '{index} - {artist} - {title}'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def cfg(self, folder='Weihnachtslieder für Kinder'):
        cfg = config('folder')
        cfg['Naming']['folder'] = folder
        return cfg

    def save(self, name):
        path = self.root / 'Weihnachtslieder für Kinder' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'')
        return path

    def test_a_folder_holds_the_numbered_tracks(self):
        song = dict(track('Rolf Zuckowski', 'In der Weihnachtsbäckerei', 'In der Weihnachtsbäckerei'), index=3)
        _, path = get_final_path(self.root, song, self.FORMAT, 'flac', self.cfg())
        self.assertEqual(path, self.root / 'Weihnachtslieder für Kinder'
                         / '03 - Rolf Zuckowski - In der Weihnachtsbäckerei.flac')

    def test_the_folder_name_is_cleaned_like_a_title(self):
        _, path = get_final_path(self.root, track(), self.FORMAT, 'flac', self.cfg('Vol. 2: Advent'))
        self.assertEqual(path.parent.name, 'Vol- 2- Advent')

    def test_no_folder_name_saves_into_the_output_directory(self):
        _, path = get_final_path(self.root, track(), self.FORMAT, 'flac', self.cfg(''))
        self.assertEqual(path.parent, self.root)

    def test_numbering_starts_at_one(self):
        self.assertEqual(next_index(self.root, track(), self.FORMAT, 'flac', self.cfg()), 1)

    def test_numbering_continues_after_the_highest_number_there(self):
        self.save('01 - A - One.flac')
        self.save('07 - B - Seven.flac')
        self.save('03 - C - Three_1764000000.flac')   # a clash copy still counts
        self.save('99 - not a recording.txt')
        self.save('Notes.flac')
        self.assertEqual(next_index(self.root, track(), self.FORMAT, 'flac', self.cfg()), 8)

    def test_numbering_past_99_keeps_counting(self):
        self.save('104 - A - One.flac')
        self.assertEqual(next_index(self.root, track(), self.FORMAT, 'flac', self.cfg()), 105)

    def test_a_format_without_index_does_not_number(self):
        self.assertEqual(next_index(self.root, track(), '{artist} - {title}', 'flac', self.cfg()), 0)

    def test_a_recording_is_found_under_any_number(self):
        saved = self.save('05 - Artist - Title.flac')
        self.assertEqual(find_recording(self.root, track(), self.FORMAT, 'flac', self.cfg()), (saved, 5))

    def test_another_title_is_not_a_duplicate(self):
        self.save('05 - Artist - Title Reprise.flac')
        self.assertEqual(find_recording(self.root, track(), self.FORMAT, 'flac', self.cfg()), (None, None))

    def test_dots_in_a_title_do_not_break_the_match(self):
        saved = self.save('02 - Artist - Kapitel 1-1.flac')
        found, index = find_recording(self.root, track(title='Kapitel 1.1'), self.FORMAT, 'flac', self.cfg())
        self.assertEqual((found, index), (saved, 2))

    def test_without_index_the_exact_path_decides(self):
        cfg = config('artist/album')
        self.assertEqual(find_recording(self.root, track(), '{artist} - {title}', 'flac', cfg), (None, None))
        _, path = get_final_path(self.root, track(), '{artist} - {title}', 'flac', cfg)
        path.parent.mkdir(parents=True)
        path.write_bytes(b'')
        self.assertEqual(find_recording(self.root, track(), '{artist} - {title}', 'flac', cfg), (path, None))

    def test_an_unknown_field_falls_back(self):
        with self.assertLogs(level='WARNING'):
            _, path = get_final_path(self.root, track(), '{playlist} - {title}', 'flac', self.cfg())
        self.assertEqual(path.name, '04. Artist - Title.flac')


class FitPathTests(unittest.TestCase):

    base = 'C:\\Users\\someone\\Music\\Recordings'

    def length(self, dirs, name, suffix='.flac'):
        return len(self.base) + sum(len(d) + 1 for d in dirs) + 1 + len(name) + len(suffix)

    def test_a_short_path_is_kept(self):
        self.assertEqual(fit_path(self.base, ['Artist', 'Album'], '01. Title', '.flac'),
                         (['Artist', 'Album'], '01. Title'))

    def test_a_long_path_fits(self):
        dirs, name = fit_path(self.base, ['A' * 150, 'B' * 150], 'C' * 150, '.flac')

        self.assertEqual(self.length(dirs, name), 259)
        self.assertLessEqual(self.length(dirs, '') - 2 - len('.flac'), 247)
        self.assertTrue(dirs[0].startswith('A') and dirs[1].startswith('B') and name.startswith('C'))

    def test_an_album_folder_is_the_same_for_every_track(self):
        dirs = ['Ludwig van Beethoven', 'Symphony No. 9 in D Minor, Op. 125 "Choral" ' * 4]
        short = fit_path(self.base, dirs, '01. Short', '.flac')[0]
        long = fit_path(self.base, dirs, '04. ' + 'Presto - Allegro assai ' * 8, '.flac')[0]

        self.assertEqual(short, long)

    def test_a_cut_leaves_no_trailing_dot_or_space(self):
        dirs, name = fit_path(self.base, [], 'A' * 200 + '. ' * 30, '.flac')
        self.assertFalse(name.endswith(('.', ' ')))


class FinalPathTests(unittest.TestCase):

    def test_windows_paths_are_fitted(self):
        out_dir = Path('C:/Users/someone/Music/Recordings')
        with mock.patch.object(recording, '_ON_WINDOWS', True):
            _, path = get_final_path(out_dir, track('A' * 150, 'B' * 150, 'C' * 150),
                                     '{track_no}. {artist} - {title}', 'flac', config())

        self.assertLessEqual(len(str(out_dir)) + len(str(path.relative_to(out_dir))) + 1, 259)
        self.assertEqual(path.suffix, '.flac')

    def test_other_platforms_are_left_alone(self):
        out_dir = Path('/Users/someone/Music/Recordings')
        with mock.patch.object(recording, '_ON_WINDOWS', False):
            target_dir, _ = get_final_path(out_dir, track('A' * 150, 'B' * 150),
                                           '{title}', 'flac', config())

        self.assertEqual(target_dir, out_dir / ('A' * 150) / ('B' * 150))


class FinaliseClashTests(unittest.TestCase):

    def test_a_clashing_long_name_fits_in_the_same_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            info = track('A' * 100, 'B' * 100, 'C' * 300)
            temp_file = out_dir / '.tmp_1.flac'
            soundfile.write(temp_file, [0.0] * 4800, 48000)

            with mock.patch.object(recording, '_ON_WINDOWS', True):
                target_dir, first = get_final_path(out_dir, info, '{title}', 'flac', config())
                target_dir.mkdir(parents=True)
                first.write_bytes(b'earlier take')
                result = finalize(temp_file, out_dir, info, '{title}', 'flac', config())

            self.assertTrue(result['ok'])
            saved = [p for p in target_dir.iterdir() if p != first]
            self.assertEqual(len(saved), 1)
            self.assertLessEqual(len(str(saved[0])), 259)
            self.assertEqual(len(str(first)), 259)


class FinaliseFailureTests(unittest.TestCase):

    def test_a_recording_that_cannot_be_saved_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            temp_file = out_dir / '.tmp_1760000000000000000.flac'
            temp_file.write_bytes(b'audio')

            with mock.patch.object(recording, 'get_final_path', side_effect=OSError('invalid name')), \
                    self.assertLogs(level='WARNING'):
                result = finalize(temp_file, out_dir, track(), '{title}', 'flac', config())

            self.assertFalse(result['ok'])
            self.assertEqual([p.name for p in out_dir.iterdir()], ['Unsaved_1760000000000000000.flac'])


if __name__ == '__main__':
    unittest.main()
