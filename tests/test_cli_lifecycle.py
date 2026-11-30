"""Drive the CLI through track changes without opening hardware or Spotify."""

import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf
from mutagen.flac import FLAC
from rich.console import Console
from rich.panel import Panel

from spytorec import cli, state
from tests.test_recording import TRACK, config


class CliLifecycleTests(unittest.TestCase):
    def _patch_cli(self, cfg, source, output):
        """Stands in for hardware, Spotify, the keyboard and the audio process."""
        keyboard = mock.Mock()
        keyboard.kbhit.return_value = False
        for name, value in [('current_state', state.STATE_INIT), ('last_error_msg', ''),
                            ('stop_event', threading.Event()),
                            ('is_recording', False), ('watchdog_file_ref', None),
                            ('current_track_id_ref', None)]:
            self.enterContext(mock.patch.object(state, name, value))
        self.enterContext(mock.patch.object(cli, 'console', Console(file=output, force_terminal=False)))
        self.enterContext(mock.patch.object(cli, 'load_config', return_value=cfg))
        self.enterContext(mock.patch.object(cli, 'setup_logging'))
        self.enterContext(mock.patch.object(cli, 'load_blocklist', return_value=[]))
        self.enterContext(mock.patch.object(cli, 'discover_hardware', return_value=('Fake', 'fake', 48000, 2)))
        # Never the real audio server: the defaults turn the own device on under Linux
        self.enterContext(mock.patch.object(cli, 'open_linux_sink', return_value=None))
        self.enterContext(mock.patch.object(cli, 'get_source', return_value=source))
        self.enterContext(mock.patch.object(cli, 'KBHit', return_value=keyboard))
        self.enterContext(mock.patch.object(cli, 'send_webhook'))
        self.enterContext(mock.patch.object(cli, 'watchdog_worker',
                                           side_effect=lambda cfg: state.stop_event.wait()))
        self.enterContext(mock.patch.object(cli, 'Live'))
        self.enterContext(mock.patch.object(cli.signal, 'signal'))
        self.enterContext(mock.patch.object(cli.atexit, 'register'))
        self.enterContext(mock.patch.object(cli.time, 'sleep'))
        self.enterContext(mock.patch('sys.argv', ['spytorec']))
        self.enterContext(mock.patch('spytorec.session.audio.shutdown_audio_process'))
        self.enterContext(mock.patch.object(cli, 'check_audio_health'))
        self.enterContext(mock.patch.object(cli, 'read_events', return_value=[]))
        self.enterContext(mock.patch.object(cli, 'read_meters', return_value=None))
        self.enterContext(mock.patch('spytorec.session.audio.start_recording', side_effect=lambda path, *_: sf.write(
            path, np.random.default_rng(7).uniform(-0.5, 0.5, (24000, 2)), 48000, subtype='PCM_24')))
        return {
            'keyboard': keyboard,
            'dashboard': self.enterContext(mock.patch.object(cli, 'build_dashboard', return_value=Panel('Test'))),
            'pipeline': self.enterContext(mock.patch('spytorec.session.audio.start_audio_process')),
            'stop': self.enterContext(mock.patch('spytorec.session.audio.stop_recording')),
            'pause': self.enterContext(mock.patch('spytorec.session.audio.pause_recording')),
            'resume': self.enterContext(mock.patch('spytorec.session.audio.resume_recording')),
        }

    @staticmethod
    def _source(playbacks):
        """A track source serving `playbacks` in turn, then stopping the session."""
        source = mock.Mock()
        source.name = 'Test source'
        source.capture_delay_ms = 600
        feed = iter(playbacks)
        def poll():
            try:
                return next(feed)
            except StopIteration:
                state.stop_event.set()
                return None
        source.get_playback.side_effect = poll
        return source

    def test_mp3_request_saves_two_flacs_and_uses_flac_for_display_and_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = config(root)
            cfg['Recording']['output_format'] = 'mp3'
            cfg['Recording']['force_unity_gain'] = 'false'
            cfg['Debug']['watchdog_enabled'] = 'false'
            output = io.StringIO()
            tracks = [TRACK, dict(TRACK, id='two', name='Second')]
            source = mock.Mock()
            source.name = 'Test source'
            source.capture_delay_ms = 600
            saved_first = threading.Event()
            playback = iter([
                {'is_playing': True, 'item': track, 'progress_ms': 1000}
                for track in tracks + [TRACK]
            ] + [None])
            polls = 0
            def poll():
                nonlocal polls
                polls += 1
                if polls > 4:
                    state.stop_event.set()
                    return None
                if polls == 3:
                    self.assertTrue(saved_first.wait(2))
                return next(playback)
            source.get_playback.side_effect = poll
            mocks = self._patch_cli(cfg, source, output)
            keyboard = mocks['keyboard']
            keyboard.kbhit.side_effect = [False, False, True]
            keyboard.getch.return_value = 'q'
            real_finalize = cli.finalize
            def save(*args):
                result = real_finalize(*args)
                if args[2]['id'] == 'one':
                    saved_first.set()
                return result
            self.enterContext(mock.patch.object(cli, 'finalize', side_effect=save))
            with self.assertLogs(level='WARNING'):
                cli.main()
            mocks['pipeline'].assert_called_once()
            saved = list(root.rglob('*.flac'))
            self.assertEqual(len(saved), 2)
            self.assertEqual({FLAC(path)['title'][0] for path in saved}, {'Song', 'Second'})
            self.assertFalse(list(root.rglob('*.mp3')))
            self.assertFalse(list(root.glob('.tmp_*')))
            self.assertTrue(all(call.args[12] == 'flac' for call in mocks['dashboard'].call_args_list))
            self.assertIn('Saving this session as FLAC', output.getvalue())
            self.assertIn('2 recorded', output.getvalue())
            self.assertIn('Skipping Duplicate', output.getvalue())
            source.close.assert_called_once()

    def test_a_paused_track_is_resumed_in_the_same_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = config(root)
            cfg['Recording']['force_unity_gain'] = 'false'
            cfg['Debug']['watchdog_enabled'] = 'false'
            output = io.StringIO()
            playing = {'is_playing': True, 'item': TRACK, 'progress_ms': 1000}
            paused = dict(playing, is_playing=False, progress_ms=5000)
            source = self._source([playing, paused, paused, dict(playing, progress_ms=5000), playing])
            mocks = self._patch_cli(cfg, source, output)

            cli.main()

            mocks['pause'].assert_called_once_with()
            mocks['resume'].assert_called_once_with()
            # Closed once, at shutdown: the pause neither finished nor restarted it
            mocks['stop'].assert_called_once()
            saved = list(root.rglob('*.flac'))
            self.assertEqual(len(saved), 1)
            self.assertNotIn('Skipping Duplicate', output.getvalue())
            self.assertIn('1 recorded', output.getvalue())
            source.wait.assert_called()

    def test_a_different_track_after_a_pause_finishes_the_paused_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = config(root)
            cfg['Recording']['force_unity_gain'] = 'false'
            cfg['Debug']['watchdog_enabled'] = 'false'
            output = io.StringIO()
            playing = {'is_playing': True, 'item': TRACK, 'progress_ms': 1000}
            paused = dict(playing, is_playing=False)
            second = {'is_playing': True, 'item': dict(TRACK, id='two', name='Second'),
                      'progress_ms': 0}
            source = self._source([playing, paused, second])
            mocks = self._patch_cli(cfg, source, output)

            cli.main()

            mocks['pause'].assert_called_once_with()
            mocks['resume'].assert_not_called()
            self.assertEqual(len(list(root.rglob('*.flac'))), 2)

    def test_stopping_while_paused_finishes_the_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = config(root)
            cfg['Recording']['force_unity_gain'] = 'false'
            cfg['Debug']['watchdog_enabled'] = 'false'
            output = io.StringIO()
            playing = {'is_playing': True, 'item': TRACK, 'progress_ms': 1000}
            source = self._source([playing, dict(playing, is_playing=False), None, None])
            mocks = self._patch_cli(cfg, source, output)

            cli.main()

            mocks['pause'].assert_called_once_with()
            mocks['stop'].assert_called_once_with(0)
            self.assertEqual(len(list(root.rglob('*.flac'))), 1)

    # --- SpytoRec's own Linux audio device replaces the hardware wizard -----

    def test_the_own_device_is_recorded_and_removed_at_the_end(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = config(root)
            cfg['Recording']['force_unity_gain'] = 'false'
            cfg['Debug']['watchdog_enabled'] = 'false'
            sink = mock.Mock(device_name='Monitor of SpytoRec', monitor='spytorec.monitor', rate=48000)
            source = self._source([{'is_playing': True, 'item': TRACK, 'progress_ms': 1000}])
            mocks = self._patch_cli(cfg, source, io.StringIO())
            self.enterContext(mock.patch.object(cli, 'open_linux_sink', return_value=sink))
            wizard = self.enterContext(mock.patch.object(cli, 'select_hardware'))

            cli.main()

            wizard.assert_not_called()
            settings = mocks['pipeline'].call_args.kwargs
            self.assertEqual((settings['mic_id'], settings['mic_name'], settings['sr'], settings['ch']),
                             ('spytorec.monitor', 'Monitor of SpytoRec', 48000, 2))
            sink.close.assert_called()
            self.assertEqual(len(list(root.rglob('*.flac'))), 1)

    def test_the_source_delay_reaches_the_boundary_tracker(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = config(Path(directory))
            cfg['Recording']['force_unity_gain'] = 'false'
            cfg['Recording']['capture_delay_ms'] = 'auto'
            cfg['Debug']['watchdog_enabled'] = 'false'
            source = self._source([])
            source.capture_delay_ms = 2600
            mocks = self._patch_cli(cfg, source, io.StringIO())

            cli.main()

            self.assertEqual(mocks['pipeline'].call_args.kwargs['boundary']['capture_delay_ms'], 2600)

    # --- a playlist into one folder, numbered in recording order -----------

    def _record_playlist(self, root, tracks, argv=('--folder', 'Weihnachtslieder für Kinder'),
                         overwrite='false', naming_format='{track_no}. {artist} - {title}'):
        cfg = config(root)
        cfg['Recording']['force_unity_gain'] = 'false'
        cfg['Recording']['overwrite_existing'] = overwrite
        cfg['Debug']['watchdog_enabled'] = 'false'
        cfg['Naming']['naming_format'] = naming_format
        output = io.StringIO()
        source = self._source([{'is_playing': True, 'item': t, 'progress_ms': 0} for t in tracks])
        self._patch_cli(cfg, source, output)
        with mock.patch('sys.argv', ['spytorec', *argv]):
            cli.main()
        return cfg, output.getvalue()

    def test_a_playlist_is_numbered_on_from_what_the_folder_holds(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'Weihnachtslieder für Kinder'
            folder.mkdir()
            (folder / '04 - Someone - Earlier.flac').write_bytes(b'')
            tracks = [TRACK, dict(TRACK, id='two', name='Second'), dict(TRACK, id='three', name='Third')]

            cfg, _ = self._record_playlist(root, tracks)

            self.assertEqual(sorted(p.name for p in folder.glob('*.flac')), [
                '04 - Someone - Earlier.flac', '05 - Artist - Song.flac',
                '06 - Artist - Second.flac', '07 - Artist - Third.flac'])
            self.assertEqual(FLAC(folder / '06 - Artist - Second.flac')['title'], ['Second'])
            self.assertEqual(cfg['Naming']['organize_by'], 'folder')

    def test_a_track_already_in_the_folder_is_skipped_under_any_number(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'Weihnachtslieder für Kinder'
            folder.mkdir()
            (folder / '02 - Artist - Song.flac').write_bytes(b'')

            _, output = self._record_playlist(root, [TRACK, dict(TRACK, id='two', name='Second')])

            self.assertIn('Skipping Duplicate', output)
            self.assertEqual(sorted(p.name for p in folder.glob('*.flac')),
                             ['02 - Artist - Song.flac', '03 - Artist - Second.flac'])

    def test_an_overwritten_track_keeps_its_number(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'Weihnachtslieder für Kinder'
            folder.mkdir()
            (folder / '02 - Artist - Song.flac').write_bytes(b'')
            (folder / '09 - Artist - Later.flac').write_bytes(b'')

            self._record_playlist(root, [TRACK], overwrite='true')

            self.assertGreater((folder / '02 - Artist - Song.flac').stat().st_size, 0)
            self.assertFalse((folder / '10 - Artist - Song.flac').exists())

    def test_an_incomplete_recording_is_recorded_again_under_its_number(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'Weihnachtslieder für Kinder'
            folder.mkdir()
            # Quit while paused: a stub of a minute-long track
            stub = folder / '02 - Artist - Song.flac'
            sf.write(stub, np.zeros((4800, 2)), 48000, subtype='PCM_24')
            (folder / '09 - Artist - Later.flac').write_bytes(b'')

            _, output = self._record_playlist(root, [dict(TRACK, duration_ms=60000)])

            self.assertNotIn('Skipping Duplicate', output)
            self.assertEqual(sf.info(stub).frames, 24000)
            self.assertEqual(FLAC(stub)['tracknumber'], ['02'])
            self.assertFalse((folder / '10 - Artist - Song.flac').exists())

    def test_a_complete_recording_is_still_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'Weihnachtslieder für Kinder'
            folder.mkdir()
            saved = folder / '02 - Artist - Song.flac'
            sf.write(saved, np.zeros((48000 * 8, 2)), 48000, subtype='PCM_24')

            _, output = self._record_playlist(root, [dict(TRACK, duration_ms=10000)])

            self.assertIn('Skipping Duplicate', output)
            self.assertEqual(sf.info(saved).frames, 48000 * 8)

    def test_replacing_incomplete_recordings_can_be_turned_off(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'Weihnachtslieder für Kinder'
            folder.mkdir()
            stub = folder / '02 - Artist - Song.flac'
            sf.write(stub, np.zeros((4800, 2)), 48000, subtype='PCM_24')
            real_config = config
            def no_replace(out_dir):
                cfg = real_config(out_dir)
                cfg['Recording']['replace_incomplete'] = 'false'
                return cfg

            with mock.patch(f'{__name__}.config', no_replace):
                _, output = self._record_playlist(root, [dict(TRACK, duration_ms=60000)])

            self.assertIn('Skipping Duplicate', output)
            self.assertEqual(sf.info(stub).frames, 4800)

    def test_without_folder_the_config_decides(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._record_playlist(root, [TRACK], argv=(), naming_format='{index} - {artist} - {title}')
            self.assertTrue((root / 'Artist' / 'Album' / '01 - Artist - Song.flac').exists())

    def test_a_folder_in_config_uses_folder_format(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = config(root)
            cfg['Naming']['organize_by'] = 'folder'
            cfg['Naming']['folder'] = 'Advent'
            cfg['Naming']['folder_format'] = '{index}. {title}'
            self.assertEqual(cli.active_naming_format(cfg), '{index}. {title}')
            cfg['Naming']['organize_by'] = 'artist/album'
            self.assertEqual(cli.active_naming_format(cfg), cfg['Naming']['naming_format'])

    def test_an_explicit_sample_rate_wins_over_the_device_rate(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = config(Path(directory))
            cfg['Recording']['force_unity_gain'] = 'false'
            cfg['Recording']['sample_rate'] = '44100'
            cfg['Debug']['watchdog_enabled'] = 'false'
            sink = mock.Mock(device_name='Monitor of SpytoRec', monitor='spytorec.monitor', rate=48000)
            mocks = self._patch_cli(cfg, self._source([]), io.StringIO())
            self.enterContext(mock.patch.object(cli, 'open_linux_sink', return_value=sink))

            cli.main()

            self.assertEqual(mocks['pipeline'].call_args.kwargs['sr'], 44100)


class OpenLinuxSinkTests(unittest.TestCase):

    def cfg(self, virtual_sink='true', listen='true', unity='true'):
        import configparser
        cfg = configparser.ConfigParser()
        cfg['Linux'] = {'virtual_sink': virtual_sink, 'listen': listen}
        cfg['Recording'] = {'force_unity_gain': unity}
        return cfg

    def test_off_on_other_platforms(self):
        with mock.patch.object(cli.platform, 'system', return_value='Darwin'), \
             mock.patch.object(cli, 'SpotifySink') as sink:
            self.assertIsNone(cli.open_linux_sink(self.cfg()))
        sink.assert_not_called()

    def test_off_when_disabled(self):
        with mock.patch.object(cli.platform, 'system', return_value='Linux'), \
             mock.patch.object(cli, 'SpotifySink') as sink:
            self.assertIsNone(cli.open_linux_sink(self.cfg(virtual_sink='false')))
        sink.assert_not_called()

    def test_opened_with_the_configured_options(self):
        with mock.patch.object(cli.platform, 'system', return_value='Linux'), \
             mock.patch.object(cli, 'SpotifySink') as sink, \
             mock.patch.object(cli, 'console'):
            opened = cli.open_linux_sink(self.cfg(listen='false', unity='false'))
        self.assertIs(opened, sink.return_value)
        self.assertEqual((sink.call_args.kwargs['listen'], sink.call_args.kwargs['unity_gain']),
                         (False, False))
        opened.open.assert_called_once()

    def test_a_device_that_cannot_be_set_up_ends_the_session(self):
        with mock.patch.object(cli.platform, 'system', return_value='Linux'), \
             mock.patch.object(cli, 'SpotifySink') as sink, \
             mock.patch.object(cli, 'console'), \
             mock.patch.object(cli.time, 'sleep'), \
             self.assertLogs(level='ERROR'):
            sink.return_value.open.side_effect = RuntimeError('pactl not found')
            with self.assertRaises(SystemExit):
                cli.open_linux_sink(self.cfg())
