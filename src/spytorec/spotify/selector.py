"""Track source selection.

``[Source] track_source`` picks where "what's playing" comes from:

- ``auto``: this platform's own source, needing no credentials: AppleScript on
  macOS, the system media controls on Windows, MPRIS over D-Bus elsewhere.
- ``mpris``: the Spotify desktop app over MPRIS/D-Bus (Linux and other
  D-Bus desktops).
- ``api``: the Spotify Web API, which needs credentials and Premium.

When MPRIS cannot reach a session bus and Web API credentials are configured,
the Web API stands in for it.
"""

import logging
import platform

from spytorec.spotify.base import TrackSource


def get_source(cfg) -> TrackSource:
    """Build and connect the configured track source."""
    choice = _choice(cfg)
    system = platform.system()

    if choice == "mpris" and system in ("Darwin", "Windows"):
        logging.warning(f"track_source = mpris is not available on {system}; using auto")
        choice = "auto"

    if choice == "api":
        src = _web_api(cfg)
    elif choice == "auto" and system == "Darwin":
        from spytorec.spotify.macos_applescript import AppleScriptSource
        src = AppleScriptSource(cfg)
    elif choice == "auto" and system == "Windows":
        from spytorec.spotify.windows_smtc import SmtcSource
        src = SmtcSource(cfg)
    else:
        return _connect_mpris(cfg)

    src.connect()
    logging.info(f"Track source: {src.name}")
    return src


def _connect_mpris(cfg) -> TrackSource:
    from spytorec.spotify.linux_mpris import MprisSource
    src = MprisSource(cfg)
    try:
        src.connect()
    except Exception as e:
        if not _has_api_credentials(cfg):
            raise
        logging.warning(f"MPRIS unavailable ({e}); falling back to the Spotify Web API")
        src = _web_api(cfg)
        src.connect()

    logging.info(f"Track source: {src.name}")
    return src


def _web_api(cfg) -> TrackSource:
    from spytorec.spotify.web_api import WebApiSource
    return WebApiSource(cfg)


def _choice(cfg) -> str:
    try:
        value = cfg['Source'].get('track_source', 'auto')
    except (KeyError, AttributeError):
        value = 'auto'
    value = (value or 'auto').strip().lower()
    return value if value in ('auto', 'mpris', 'api') else 'auto'


def _has_api_credentials(cfg) -> bool:
    try:
        section = cfg['SpotifyAPI']
    except KeyError:
        return False
    return bool(section.get('spotipy_client_id') and section.get('spotipy_client_secret'))
