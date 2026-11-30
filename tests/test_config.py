"""Tests for configuration and console setup."""

import io
import sys
import unittest
from unittest import mock

import configparser
import tempfile
from pathlib import Path

from spytorec import config
from spytorec.config import _widen_console_encoding


class WidenConsoleEncodingTests(unittest.TestCase):

    def test_a_narrow_stream_carries_the_ui_glyphs_afterwards(self):
        stream = io.TextIOWrapper(io.BytesIO(), encoding='cp1252')
        with mock.patch.object(sys, 'stdout', stream), \
             mock.patch.object(sys, 'stderr', None):
            _widen_console_encoding()

        self.assertEqual(stream.encoding, 'utf-8')
        stream.write("✓ ✗ ▀█")
        stream.flush()

    def test_a_stream_that_will_not_reconfigure_is_not_fatal(self):
        """A plain buffer has no reconfigure; a detached one refuses."""
        refuses = mock.Mock()
        refuses.reconfigure.side_effect = ValueError("detached")
        with mock.patch.object(sys, 'stdout', io.StringIO()), \
             mock.patch.object(sys, 'stderr', refuses):
            _widen_console_encoding()


if __name__ == "__main__":
    unittest.main()


class TrackSourceConfigTests(unittest.TestCase):

    def load(self, text, system='Linux'):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.ini'
            path.write_text(text, encoding='utf-8')
            defaults = {**config.DEFAULT_CONFIG, 'Source': {
                'track_source': 'mpris' if system == 'Linux' else 'auto'}}
            with mock.patch.object(config, 'CONFIG_FILE_PATH', path), \
                 mock.patch.object(config, 'LOCK_FILE_PATH', Path(directory) / '.lock'), \
                 mock.patch.object(config, 'DEFAULT_CONFIG', defaults):
                cfg = config.load_config()
                saved = configparser.ConfigParser()
                saved.read(path, encoding='utf-8')
            return cfg, saved

    def test_linux_defaults_to_mpris(self):
        cfg, saved = self.load('')
        self.assertEqual(cfg['Source']['track_source'], 'mpris')
        self.assertEqual(saved['Source']['track_source'], 'mpris')

    def test_other_platforms_default_to_auto(self):
        cfg, _ = self.load('', system='Darwin')
        self.assertEqual(cfg['Source']['track_source'], 'auto')

    def test_a_chosen_source_is_kept(self):
        cfg, _ = self.load('[Source]\ntrack_source = api\n')
        self.assertEqual(cfg['Source']['track_source'], 'api')

    def test_an_unknown_source_is_reset_to_the_default(self):
        cfg, saved = self.load('[Source]\ntrack_source = carrier-pigeon\n')
        self.assertEqual(cfg['Source']['track_source'], 'mpris')
        self.assertEqual(saved['Source']['track_source'], 'mpris')

    def test_the_module_default_follows_the_platform(self):
        import platform
        expected = 'mpris' if platform.system() == 'Linux' else 'auto'
        self.assertEqual(config.DEFAULT_CONFIG['Source']['track_source'], expected)

