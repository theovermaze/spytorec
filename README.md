# 🎙️ SpytoRec – Spotify Track Recorder

**SpytoRec** is a powerful, CLI-based tool to record your currently playing Spotify tracks in real-time, automatically split them, embed metadata (title, artist, album, cover art), and organize them in your personal music library.

> ✅ Intended strictly for **personal archival use only**.

---

## ⚠️ Legal Disclaimer

> **This tool is for personal, non-commercial use.**
>  
> Recording copyrighted content from Spotify may violate their [Terms of Service](https://www.spotify.com/legal/end-user-agreement/) or local copyright laws.  
> You are solely responsible for your usage. The developers of this tool assume **no liability**.

---

## ✨ Features

- 🎵 Real-Time Recording (native FLAC)
- 🎯 Zero-API Track Monitoring (via OS Media Events)
- ⏪ Boundary Tracking: opens each recording on the track's first beat, however late the change is reported
- 🔌 Zero-Config Audio Capture (WASAPI Loopback - No Virtual Cables needed!)
- 🎼 Native FLAC Encoding (`soundfile`) — Zero FFmpeg dependency required for FLAC
- 🎼 Metadata Embedding: title, artist, album, and cover art
- ⚙️ Background Finalization for smooth capture
- 📁 File Organization: Automatically sort by Artist/Album
- 🛡️ Duplicate Detection & Auto-Skip via Blocklist
- 💬 Rich Terminal UI with Cross-Platform Keyboard Shortcuts
- 🔔 Webhook Notifications for session monitoring
- 🖥️ Cross-Platform: Windows, macOS, Linux
- 📦 **V8.1.0+**: Installable Python package architecture (`pip install .`)

---

## 💻 Installation Guides

SpytoRec v8.1.0+ is now an installable Python package.

### 🪟 Windows

1. Install **Python 3.10+** from [python.org](https://www.python.org/downloads/windows/)
2. Clone the repo and install the package:
   ```bash
   git clone https://github.com/Danidukiyu/spytorec.git
   cd spytorec
   pip install -e .
   ```
3. Run the tool (It will automatically detect and record from your default audio output!):
   ```bash
   spytorec
   ```

> [!NOTE]
> **Output format:** The current capture pipeline saves FLAC. An `output_format = mp3` setting prints a notice and uses FLAC for filenames, metadata, duplicate detection, and the session display. MP3 encoding is not yet connected to this pipeline.

---

### 🍏 macOS

1. Install **Python 3.10+** (via [Homebrew](https://brew.sh/) or [python.org](https://www.python.org/downloads/macos/))
2. Clone and install the package:
   ```bash
   git clone https://github.com/Danidukiyu/spytorec.git
   cd spytorec
   pip install -e .
   ```
3. Run the tool:
   ```bash
   spytorec
   ```

---

### 🐧 Linux (PulseAudio / PipeWire)

1. Install **Python 3.9+**, `ffmpeg`, and `pactl` (`pulseaudio-utils` on Debian/Ubuntu, `libpulse` on Arch; PipeWire needs `pipewire-pulse`):
   ```bash
   sudo apt update && sudo apt install python3 ffmpeg pulseaudio-utils python3-pip
   ```
2. Clone repo and install:
   ```bash
   git clone https://github.com/Danidukiyu/spytorec.git
   cd spytorec
   pip install -e .
   ```
3. Run the tool:
   ```bash
   spytorec
   ```

SpytoRec records Spotify through an audio device of its own, apart from every other sound on the desktop: on start it creates a sink called **SpytoRec**, moves Spotify's stream into it (and every stream Spotify opens later), and records that sink's monitor. No hardware wizard, no manual routing. You keep hearing Spotify on your current output; set `listen = false` to mute it while recording. On exit Spotify moves back and the sink is removed.

```ini
[Linux]
virtual_sink = true   # false: pick any device in the hardware wizard instead
listen = true         # false: Spotify is silent on your speakers while recording
```

With `force_unity_gain = true` (default) Spotify's stream and the SpytoRec sink are held at 100%: the recording is taken after both volumes, so turn the listening volume down on your speakers instead.

Track changes come from the Spotify desktop app over MPRIS/D-Bus (`org.mpris.MediaPlayer2.spotify`): no Spotify API credentials or Premium needed. Check that Spotify is visible there with `playerctl -p spotify metadata`.

---

## 🎛️ Track Source

`config.ini` picks where "what's playing" comes from:

```ini
[Source]
track_source = mpris
```

| Value   | Source                                                            | Credentials |
|---------|-------------------------------------------------------------------|-------------|
| `mpris` | Spotify desktop app over MPRIS/D-Bus — default on Linux           | none        |
| `api`   | Spotify Web API (any platform)                                    | `[SpotifyAPI]` client id/secret, Premium |
| `auto`  | The platform's own source: AppleScript on macOS, system media controls on Windows, MPRIS elsewhere | none |

MPRIS is signal-driven: SpytoRec reacts to Spotify's `PropertiesChanged` signals instead of polling. Pause and resume keep the track in the same file, and a seek is never taken for a track change. If no D-Bus session bus is reachable and `[SpotifyAPI]` credentials are set, the Web API stands in.

---

## 🛠️ Usage & CLI

With the new package architecture, you can run SpytoRec from anywhere in your terminal.

```bash
spytorec
```

Or run via Python module syntax:

```bash
python -m spytorec
```

On first run, SpytoRec will launch an **Interactive Hardware Discovery Wizard** to help you select your virtual audio cable. It will save this selection to `config.ini`.

### CLI Options

```bash
spytorec --help
  --ffmpeg FFMPEG  Path to ffmpeg executable (default: ffmpeg in PATH)
  --folder NAME    Save this session into the folder NAME, numbered in recording order
```

*(Note: The legacy single-file script is still available as `SpytoRec_v8.0.0.py` in the repository root for backward compatibility.)*

---

## 📁 Output Features

### Where recordings go

```ini
[Naming]
naming_format = {track_no}. {artist} - {title}
organize_by = artist/album
folder =
folder_format = {index} - {artist} - {title}
folder_album_artist = Various Artists
```

| `organize_by`  | Saved as                                                      |
|----------------|---------------------------------------------------------------|
| `artist/album` | `Artist/Album/<naming_format>` (default)                      |
| `artist`       | `Artist/<naming_format>`                                      |
| `folder`       | `<folder>/<folder_format>`: one folder, e.g. a playlist       |
| `none`         | `<naming_format>` directly in the output directory            |

Fields: `{artist}`, `{album}`, `{title}`, `{track_no}` (position on the album), `{year}`, and `{index}`: 01, 02, … in recording order, continuing after the highest number already in the folder. Spotify does not tell other apps which playlist is playing or where a track sits in it, so for a playlist record it in order (shuffle off) into a folder of its own:

```bash
spytorec --folder "Weihnachtslieder für Kinder"
```

gives `Weihnachtslieder für Kinder/01 - Rolf Zuckowski - In der Weihnachtsbäckerei.flac`, `02 - …`. Stopping and starting again carries on numbering. A track already in the folder is skipped whatever its number (or, with `overwrite_existing = true`, recorded again under its old number). A saved recording more than 5 s shorter than its track - quitting while paused, or joining a track part-way - is recorded again the next time the track plays, keeps its number and is replaced once the new one is longer (`replace_incomplete = false` in `[Recording]` turns this off). `--folder` lasts for the session only; set `organize_by = folder` and `folder` in config.ini to keep it.

Recordings in a folder are tagged as one album, so a player shows the playlist in order: album = the folder name, track number = `{index}`, album artist = `folder_album_artist` (empty: none). Artist and title stay the track's own. A release date the source cannot tell is left out rather than tagged `0000`.

- Tracks saved as FLAC in the chosen directory
- FLAC includes embedded album art
- Duplicate checking by track ID and filename
- Metadata includes artist, album, and title
- Dots and colons in titles and artist/album folders become `-` (`Kapitel 1.1` → `Kapitel 1-1`)
- Pausing a track keeps recording it into the same file; the pause itself is left out
- Closes native FLAC files before embedding metadata
- Failed saves retain the temporary audio and print its recovery path

---

## 💡 Troubleshooting

| Issue                        | Solution                                                            |
|-----------------------------|---------------------------------------------------------------------|
| No sound recorded           | Verify Spotify is routed to virtual device (Linux: it should play on **SpytoRec** in your mixer) |
| Other sounds in recording   | Linux: keep `virtual_sink = true`; only Spotify plays into the SpytoRec device |
| "Device not found"          | Re-run and use the Interactive Hardware Wizard to select the correct device |
| Beginning cut off           | Raise `preroll_seconds` in config.ini (default 5) - how much played audio is kept to open a recording with |
| Previous track bleeding in  | `capture_delay_ms` is how long the previous track keeps playing after Spotify reports the change. `auto` (default) starts from the track source's delay (2600 ms over MPRIS on Linux, 600 ms elsewhere) and learns from there; set a number to override it, or narrow `boundary_window_ms` (default 800) |
| Recording is far too quiet  | macOS: the system slider attenuates the loopback itself. SpytoRec pins it to unity gain - set `force_unity_gain = false` in config.ini to opt out |
| Failed save                 | The recovery path is printed; keep that file for manual recovery or retry |
| Ads in recording            | Use Spotify Premium  (eventhough Ads won't recorded in Free Subscriptions)                                              |

---

## 🗺️ Roadmap & Future Architecture

With the v8.1.0 modular package foundation in place, here are the major architectural upgrades planned for the future. Pull requests for any of these are highly encouraged!

### 1. Zero-Latency Track Changes (OS Media APIs)
* **Goal:** Stop depending on the Spotify Web API on Linux (quota limits, latency, and now blocked entirely for non-Premium accounts) and read playback from the OS / local Spotify app instead, like Windows and macOS.
* **Status:** Done on Linux: `track_source = mpris` follows `PropertiesChanged` signals from `org.mpris.MediaPlayer2.spotify` (see [Track Source](#️-track-source)). Windows and macOS still poll their OS sources.

### 2. Standalone Executable
* **Goal:** Allow non-developers to run SpytoRec without installing Python or `pip`.
* **How:** Use `PyInstaller` or `Nuitka` to compile the entire Python package into a single, portable `SpytoRec.exe` executable.

### 3. Interactive TUI
* **Goal:** Upgrade from a static logging UI to a fully interactive terminal application.
* **How:** Migrate from `rich` to `Textual` to add mouse support, clickable tabs, scrolling logs, and a built-in interactive settings menu.

---

## 🤝 Contributing

Pull requests and stars ⭐ are welcome!  
Fork the repo, give it a star, and help build more useful tools for personal music archiving!

Please read our [Code of Conduct](CODE_OF_CONDUCT.md) before contributing to ensure a welcoming environment for everyone.

---

## 🙏 Contributors

| Contributor | Contribution |
|---|---|
| [@electrodics-ship-it](https://github.com/electrodics-ship-it) | V8.1.0 Python Package Architecture — Zero-latency streaming pipes, background watchdog, rich UI, and module refactoring. |
| [@lucuma13](https://github.com/lucuma13) | Zero-Latency OS Media integration (macOS/Windows) and POSIX non-blocking keyboard IO fixes. |

---

## 📜 License

This project is licensed under **MIT License**  
See [LICENSE](LICENSE) for details.

---

### 👤 Author

**@Darkphoenix**   
GitHub: [github.com/Danidukiyu](https://github.com/Danidukiyu)
