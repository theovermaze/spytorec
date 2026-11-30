import os
import re
import time
import queue
import logging
import threading
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Dict

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, TIT2, TPE1, TPE2, TALB, TYER, TRCK, APIC

from spytorec import state
from spytorec.utils import clean_field, clean_filename, unreserved, fetch_image_bytes, sniff_image_mime

# Windows' limit on a path
_MAX_PATH = 259
# Shortest a name is cut to
_MIN_PART = 20
# The `_<timestamp>` a name clash adds, which directories leave room for
_CLASH = len('_1760000000')
# A saved recording this much shorter than its track was cut short
_INCOMPLETE_MS = 5000

_ON_WINDOWS = os.name == 'nt'


def fit_path(base: str, dirs: list, name: str, suffix: str) -> tuple:
    """Cuts each directory, then the name, to fit Windows' path limits."""
    dir_limit = _MAX_PATH - 1 - _MIN_PART - _CLASH - len(suffix)
    used = len(base)
    fitted = []
    for i, part in enumerate(dirs):
        room = dir_limit - used - 1 - (len(dirs) - 1 - i) * (_MIN_PART + 1)
        fitted.append(_cut(part, room))
        used += 1 + len(fitted[-1])
    return fitted, _cut(name, _MAX_PATH - used - 1 - len(suffix))


def _cut(part: str, room: int) -> str:
    if len(part) <= room:
        return part
    return part[:max(_MIN_PART, room)].rstrip('. ')


def _path_tags(track_info: Dict) -> Dict:
    """The naming format's fields for one track, cleaned for a path."""
    return {
        'artist': clean_field(track_info['artists'][0]['name']),
        'album': clean_field(track_info['album']['name']),
        'title': clean_field(track_info['name']),
        'track_no': str(track_info.get('track_number', 0)).zfill(2),
        'year': track_info['album'].get('release_date', '0000')[:4],
        # Position in this folder's recording order (see next_index)
        'index': str(track_info.get('index', 0)).zfill(2),
    }


def _path_dirs(cfg, tags: Dict) -> list:
    organize_by = cfg['Naming'].get('organize_by', 'none').strip().lower()
    if organize_by == 'artist/album':
        return [tags['artist'], tags['album']]
    if organize_by == 'artist':
        return [tags['artist']]
    if organize_by == 'folder':
        folder = cfg['Naming'].get('folder', '').strip()
        return [clean_field(folder)] if folder else []
    return []


def _format_name(naming_format: str, tags: Dict) -> str:
    try:
        return naming_format.format(**tags)
    except (KeyError, IndexError, ValueError) as e:
        logging.warning(f"Unusable naming format ({e}), using fallback")
        return f"{tags['track_no']}. {tags['artist']} - {tags['title']}"


def album_tags(track_info: Dict, cfg) -> Dict:
    """Album, track number and album artist to tag a recording with.

    Saved into one folder (a playlist), the folder is the album: numbered by
    {index} in recording order, under one album artist, so a player shows it
    as one album in playlist order. Otherwise the track's own album.
    """
    naming = cfg['Naming']
    folder = naming.get('folder', '').strip()
    if naming.get('organize_by', '').strip().lower() == 'folder' and folder:
        number = track_info.get('index') or track_info.get('track_number', 0)
        return {'album': folder, 'tracknumber': str(number).zfill(2),
                'albumartist': naming.get('folder_album_artist', 'Various Artists').strip() or None}
    return {'album': track_info['album']['name'],
            'tracknumber': str(track_info.get('track_number', 0)).zfill(2),
            'albumartist': None}


def get_final_path(out_dir: Path, track_info: Dict, naming_format: str,
                   output_format: str, cfg) -> tuple:
    """Generates the target directory and final path for a track based on config rules.
    Returns (target_dir, final_path).
    """
    tags = _path_tags(track_info)
    final_name = unreserved(clean_filename(_format_name(naming_format, tags)))
    dirs = [unreserved(d) for d in _path_dirs(cfg, tags)]
    suffix = f".{output_format}"
    if _ON_WINDOWS:
        dirs, final_name = fit_path(str(out_dir), dirs, final_name, suffix)

    target_dir = out_dir.joinpath(*dirs)
    final_path = target_dir / f"{final_name}{suffix}"

    return target_dir, final_path


def _name_pattern(naming_format: str, tags: Dict, any_of: tuple):
    """Matches the names the format gives, with {index} as any number and the
    fields in `any_of` as anything. Group 1 is the index.
    """
    tokens = {key: f"SPYTOREC{key.upper()}TOKEN" for key in ('index', *any_of)}
    name = clean_filename(_format_name(naming_format, {**tags, **tokens}))
    pattern = re.escape(name)
    for key, token in tokens.items():
        escaped = re.escape(token)
        if key == 'index':
            # The first {index} is captured; a repeat only has to be a number
            pattern = pattern.replace(escaped, r'(\d+)', 1).replace(escaped, r'\d+')
        else:
            pattern = pattern.replace(escaped, '.+?')
    # finalize() adds `_<timestamp>` to a name already taken
    return re.compile(rf'^{pattern}(?:_\d+)?$')


def _indexed(target_dir: Path, pattern, output_format: str):
    if not target_dir.is_dir():
        return
    for path in target_dir.glob(f'*.{output_format}'):
        match = pattern.match(path.stem)
        if match:
            yield path, int(match.group(1))


def next_index(out_dir: Path, track_info: Dict, naming_format: str,
               output_format: str, cfg) -> int:
    """One past the highest {index} already in the track's folder, from 1."""
    if '{index}' not in naming_format:
        return 0
    target_dir, _ = get_final_path(out_dir, track_info, naming_format, output_format, cfg)
    pattern = _name_pattern(naming_format, _path_tags(track_info),
                            ('artist', 'album', 'title', 'track_no', 'year'))
    return max((index for _, index in _indexed(target_dir, pattern, output_format)), default=0) + 1


def find_recording(out_dir: Path, track_info: Dict, naming_format: str,
                   output_format: str, cfg):
    """An existing recording of this track, whatever {index} it was given.
    Returns (path, index), or (None, None).
    """
    target_dir, final_path = get_final_path(out_dir, track_info, naming_format, output_format, cfg)
    if '{index}' not in naming_format:
        return (final_path, None) if final_path.exists() else (None, None)

    pattern = _name_pattern(naming_format, _path_tags(track_info), ())
    for path, index in _indexed(target_dir, pattern, output_format):
        return path, index
    return None, None


def recorded_ms(path) -> int:
    """The length of a saved recording in ms, or 0 when it cannot be read."""
    try:
        audio = mutagen.File(path)
        return int(audio.info.length * 1000) if audio is not None else 0
    except Exception as e:
        logging.debug(f"Could not read the length of {path}: {e}")
        return 0


def is_incomplete(path, track_info: Dict) -> bool:
    """True when a saved recording is clearly shorter than its track: playback
    was stopped or paused and quit part-way, or joined after the start.
    A track whose length the source cannot tell is never incomplete.
    """
    duration = track_info.get('duration_ms') or 0
    return duration > _INCOMPLETE_MS and recorded_ms(path) < duration - _INCOMPLETE_MS


def finalize(temp_file: Path, out_dir: Path, track_info: Dict,
             naming_format: str, output_format: str, cfg) -> Dict:
    """Tags and moves the recorded file with integrity checking.
    Returns a dict with 'ok': bool, 'size_mb': float, 'path': str on success.
    """
    if not temp_file or not temp_file.exists():
        return {'ok': False, 'error': 'Recording file is missing'}

    tagged_file = None
    try:
        # Verify file integrity
        if cfg['SafetyChecks'].getboolean('validate_file_integrity'):
            if temp_file.stat().st_size < 8192:
                logging.warning(f"File too small, possible corruption: {temp_file}")
                return {'ok': False, 'error': 'Recording is too small to validate',
                        'recovery_path': str(temp_file.resolve())}

        target_dir, final_path = get_final_path(out_dir, track_info, naming_format, output_format, cfg)
        target_dir.mkdir(parents=True, exist_ok=True)

        # An incomplete recording this one was made to replace. It is only
        # replaced by a longer one: stopping early again keeps both.
        replaces = Path(track_info['replaces']) if track_info.get('replaces') else None
        if replaces is not None and not (replaces.exists()
                                         and recorded_ms(temp_file) > recorded_ms(replaces)):
            replaces = None

        # Handle existing files
        if final_path.exists():
            if replaces is not None and final_path == replaces:
                logging.info(f"Replacing incomplete recording: {final_path.name}")
            elif not cfg['Recording'].getboolean('overwrite_existing'):
                suffix = f"_{int(time.time())}.{output_format}"
                stem = final_path.stem
                if _ON_WINDOWS:
                    _, stem = fit_path(str(target_dir), [], stem, suffix)
                final_path = target_dir / f"{stem}{suffix}"
                logging.info(f"File exists, created: {final_path.name}")
            else:
                logging.info(f"Overwriting existing file: {final_path.name}")

        year = track_info['album'].get('release_date', '0000')[:4]
        # Sources that cannot tell the release date give "0000": leave it out
        year = year if year.strip('0') else None
        album = album_tags(track_info, cfg)

        # Tag a copy: a failed in-place metadata write can damage the source.
        with tempfile.NamedTemporaryFile(prefix='.tmp_tag_', suffix=f'.{output_format}',
                                         dir=temp_file.parent, delete=False) as staged:
            tagged_file = Path(staged.name)
        shutil.copyfile(temp_file, tagged_file)
        # NamedTemporaryFile creates 0600; the recording has the user's umask
        # (usually 0644), which a music server or share needs to read it
        shutil.copymode(temp_file, tagged_file)

        if output_format == 'mp3':
            audio = MP3(tagged_file, ID3=ID3)
            if audio.tags is None:
                audio.add_tags()
            audio.tags.add(TIT2(encoding=3, text=track_info['name']))
            audio.tags.add(TPE1(encoding=3, text=track_info['artists'][0]['name']))
            audio.tags.add(TALB(encoding=3, text=album['album']))
            if album['albumartist']:
                audio.tags.add(TPE2(encoding=3, text=album['albumartist']))
            if year:
                audio.tags.add(TYER(encoding=3, text=year))
            audio.tags.add(TRCK(encoding=3, text=album['tracknumber']))
        else:
            audio = FLAC(tagged_file)
            audio['title'] = track_info['name']
            audio['artist'] = track_info['artists'][0]['name']
            audio['album'] = album['album']
            if album['albumartist']:
                audio['albumartist'] = album['albumartist']
            if year:
                audio['date'] = year
            audio['tracknumber'] = album['tracknumber']

        # Add album art. fetch_image_bytes takes http(s):// and file:// urls
        # alike; MIME is sniffed from the bytes since a local file has no header.
        try:
            images = track_info['album'].get('images', [])
            if images:
                img_url = images[0]['url']
                img_data = fetch_image_bytes(img_url, timeout=3, max_bytes=state.MAX_COVER_ART_BYTES)
                if img_data:
                    mime = sniff_image_mime(img_data)
                    if mime:
                        if output_format == 'mp3':
                            audio.tags.add(
                                APIC(encoding=3, mime=mime, type=3, desc='Cover', data=img_data)
                            )
                        else:
                            picture = Picture()
                            picture.data = img_data
                            picture.type = 3
                            picture.mime = mime
                            picture.desc = "Cover Art"
                            audio.add_picture(picture)
                        logging.debug("Added album art")
                    else:
                        logging.warning("Unrecognised album art format, skipping")
        except Exception as e:
            logging.debug(f"Could not add album art: {e}")

        audio.save()

        # Move to final location
        tagged_file.replace(final_path)
        size_mb = round(final_path.stat().st_size / (1024 ** 2), 2)
        if replaces is not None and replaces != final_path:
            # Saved under a new name (e.g. the naming changed): drop the stub
            try:
                replaces.unlink()
                logging.info(f"Removed incomplete recording: {replaces.name}")
            except OSError as e:
                logging.warning(f"Could not remove incomplete recording {replaces}: {e}")
        try:
            temp_file.unlink()
        except OSError as e:
            logging.warning(f'Saved recording, but could not remove original {temp_file}: {e}')
        logging.info(f"Finalised: {final_path.name}")
        return {'ok': True, 'size_mb': size_mb, 'path': str(final_path.name)}

    except Exception as e:
        logging.exception(f"Finalise Error: {e}")
        try:
            if temp_file and temp_file.exists():
                stem = temp_file.stem
                if stem.startswith('.tmp_'):
                    unsaved_name = f"Unsaved_{stem[5:]}{temp_file.suffix}"
                elif stem.startswith('.tmp'):
                    unsaved_name = f"Unsaved_{stem[4:]}{temp_file.suffix}"
                else:
                    unsaved_name = f"Unsaved_{stem}{temp_file.suffix}"
                kept = out_dir / unsaved_name
                temp_file.replace(kept)
                logging.warning(f"Kept the recording as {kept}")
                return {'ok': False, 'error': str(e), 'recovery_path': str(kept.resolve())}
        except Exception as keep_err:
            logging.warning(f"Could not preserve recording as Unsaved: {keep_err}")
        return {'ok': False, 'error': str(e),
                'recovery_path': str(temp_file.resolve()) if temp_file and temp_file.exists() else None}
    finally:
        if tagged_file is not None:
            try:
                tagged_file.unlink(missing_ok=True)
            except OSError as e:
                logging.warning(f'Could not remove staging file {tagged_file}: {e}')


# safely_stop_ffmpeg removed, handled by writers.py


def watchdog_worker(cfg) -> None:
    """Monitors health of recording threads and FFmpeg."""
    last_sz = 0
    stalled_count = 0
    no_heartbeat_count = 0

    while not state.stop_event.is_set():
        try:
            time.sleep(2.0)

            if not cfg['Debug'].getboolean('watchdog_enabled'):
                continue

            current_state_val = state.get_state()

            # Check heartbeat
            if current_state_val == state.STATE_RECORDING:
                if time.time() - state.last_heartbeat > state.HEARTBEAT_TIMEOUT:
                    no_heartbeat_count += 1
                    if no_heartbeat_count >= 3:
                        logging.error("Audio stream heartbeat lost")
                        state.set_state(state.STATE_ERROR, "Audio stream lost")
                else:
                    no_heartbeat_count = 0

            # Check audio process is alive
            if current_state_val == state.STATE_RECORDING:
                from spytorec.audio_process import is_audio_alive
                if not is_audio_alive():
                    logging.error("Audio process terminated unexpectedly")
                    state.set_state(state.STATE_ERROR, "Audio process terminated unexpectedly")

            # Check file growth
            if current_state_val == state.STATE_RECORDING and state.watchdog_file_ref and state.watchdog_file_ref.exists():
                try:
                    sz = state.watchdog_file_ref.stat().st_size
                    if sz == last_sz and sz > 0:
                        stalled_count += 1
                        if stalled_count >= 3:
                            logging.error("Recording file stalled for 6+ seconds, triggering recovery")
                            state.set_state(state.STATE_ERROR, "Recording stalled")
                            stalled_count = 0
                    else:
                        stalled_count = 0
                        last_sz = sz
                except Exception as e:
                    logging.debug(f"File size check failed: {e}")

        except Exception as e:
            logging.error(f"Watchdog error: {e}")


class BackgroundFinalizer:
    """Finalises recordings on a worker thread; the loop collects the results."""

    def __init__(self, finalize_track):
        self._finalize_track = finalize_track
        self._pending = queue.Queue()
        self._results = queue.Queue()
        self._thread = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._work, daemon=True)
        self._thread.start()

    def submit(self, track: Dict, temp_file: Path) -> None:
        """Queues a finished recording. Returns immediately."""
        self._pending.put((track, temp_file))

    def drain(self):
        """Yields every (track, result) finished since the last call."""
        while True:
            try:
                yield self._results.get_nowait()
            except queue.Empty:
                return

    @property
    def busy(self) -> bool:
        return not self._pending.empty()

    def close(self, timeout: float = 60.0) -> None:
        """Stops the worker once it has finished what it was given."""
        if self._thread is None:
            return

        self._pending.put(None)
        self._thread.join(timeout=timeout)
        self._thread = None

    def _work(self) -> None:
        while True:
            item = self._pending.get()
            if item is None:
                return

            track, temp_file = item
            try:
                result = self._finalize_track(track, temp_file)
            except Exception as e:
                logging.exception(f"Finalise failed for {track.get('name')}: {e}")
                result = {'ok': False, 'size_mb': 0, 'error': str(e),
                          'recovery_path': str(Path(temp_file).resolve())}

            self._results.put((track, result))
