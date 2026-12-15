<p align="center">
  <img src="isoplay/assets/icon.svg" width="96" alt="isoplay icon">
</p>

<h1 align="center">isoplay</h1>

<p align="center">
  A portable physical media player: Blu-ray, HD DVD, DVD and CD images with their menus,
  from your disk or straight from a link.
</p>

<p align="center">
  <a href="../../releases/latest"><b>Download</b></a> · macOS · Windows · Linux
</p>

![isoplay playing a Blu-ray disc menu](docs/screenshot.png)

## What it plays

| Media | Menus and extras |
|---|---|
| **Blu-ray** | HDMV and BD-J (Java) menus, picture-in-picture and commentary, AACS and BD+ |
| **HD DVD** | HDi menus, U-Control, My Scenes, picture-in-picture, rewind, AACS |
| **DVD** | Menus, CSS; DVD-Audio plays its main title |
| **Video CD / Super Video CD** | Every track in turn, entry points as chapters |
| **Audio CD** | Every track under a visualizer, with album name and track number |
| **Photo CD** | A slideshow |
| **Video files and links** | Anything mpv plays |

Open any of these from:

- an `.iso` or `.img` on disk or behind a link (extensionless download links too);
- a `BDMV`, `VIDEO_TS` or `HVDVD_TS` folder, on disk or on a WebDAV share (a link ending in `/`);
- a CD's `.bin`/`.cue` files or their folder;
- an uncompressed `.zip` holding any of the above.

An image or folder holding several discs opens a chooser. A remote host must support HTTP `Range`
requests; put credentials in the link (`https://user:pass@host/disc.iso`).

## Install

| OS | File | First launch |
|---|---|---|
| macOS (Apple silicon) | `isoplay-macos-arm64.zip` | Unsigned: right-click the app, then Open |
| Windows x64 | `isoplay-windows-amd64.zip` | SmartScreen: More info, then Run anyway |
| Linux x64 | `isoplay-linux-x86_64.tar.gz` | Ubuntu 24.04+ or equivalent |

Everything it needs is bundled. isoplay offers new versions and installs them itself (turn this
off in **Options**).

## Use

Paste a link (⌘V / Ctrl+V), drop a file or link on the window, or run `isoplay <file-or-url>`.
Films resume where you left off; discs start at their menu.

| Key | Action |
|---|---|
| ⌘O / Ctrl+O | Open a file |
| ⌘⇧O / Ctrl+Shift+O | Open a disc folder |
| ⌘L / Ctrl+L | Open a link |
| ⌘W / Ctrl+W, Esc | Back to the start screen (Esc in full screen leaves full screen first) |
| Space, click | Play or pause (from fast forward, slow motion or rewind: normal speed) |
| ← → | Seek 10 s (hold Shift in a disc menu) |
| Home | Back to the start of the film |
| G, click elapsed time | Find a chapter, jump to a time or save a scene |
| Page Up / Page Down | Previous or next chapter (a CD's track, a Photo CD's picture) |
| ] / [ | Fast forward / slow motion (press again for faster or slower) |
| J / Shift+J | HD DVD: rewind / slow rewind |
| \\ | Normal speed |
| . / , | Next / previous frame |
| ↑ ↓, scroll wheel | Volume |
| F, double click | Full screen (also ⌃⌘F / F11; Esc leaves it) |
| Shift+I | Statistics: playback, decoding, cache and download speed |
| Arrows, Return, mouse | Navigate disc menus |
| Backspace | Disc menu: back (Blu-ray: the popup key) |
| M | Disc popup menu |
| T | Disc top menu |
| A–D | Blu-ray and HD DVD: the remote's colour buttons (HD DVD: A toggles U-Control, B adds to My Scenes) |
| 0–9 | HD DVD: the remote's number buttons |
| ⌘⇧S / Ctrl+Shift+S | Add a subtitle file (or drop one on the window) |
| Right click | Audio, subtitles, angles, fit to window, disc options |

**Scenes** opens at the current chapter. Search by name, use ↑ and ↓ to choose a result,
then press Enter. For a time jump, enter seconds, `12:34` or `1:02:03.500`.
Save a scene to mark the moment when you opened the panel. Gold ticks show saved scenes
on the timeline. Hover to preview times and names, or click near a gold tick to jump to the
exact bookmark. Select a saved scene and choose Remove to delete it.

Bookmarks are stored locally for seekable files and main titles. For a disc with interactive
menus, choose **Play Main Title Without Menus** to save scenes. Each disc in a collection
keeps its own marks and resume position.

The seek bar shows chapters and what is already loaded; click the time on its right to switch
between remaining and total.

**Options** (the gear on the start screen; on macOS also the Playback and Help menus): start discs at their menu, audio and subtitle languages, audio
passthrough to a receiver, disk cache size (2 GB by default, keeps disc menus quick over a
network), automatic updates. **Copy Diagnostics** and **Save Log…** collect what a bug report
needs, with passwords removed from links.

## Encrypted discs

isoplay decrypts with the bundled libraries using keys from your own `KEYDB.cfg`, in
`~/Library/Preferences/aacs/` on macOS, `%APPDATA%\aacs\` on Windows or `~/.config/aacs/` on
Linux. A disc with no key shows its disc ID and offers to pick a `KEYDB.cfg`. HD DVD key options
are in [libhddvd-isoplay's README](https://github.com/hackerslash/libhddvd-isoplay/blob/v0.4.0/README.md#encrypted-discs);
BD+ titles may also need libbdplus configuration.

## Development

Needs Python 3, and Zig 0.17.1 for the HD DVD library (Linux also `libasound2-dev`). Encrypted
Blu-rays need libaacs and libbdplus (`brew install libaacs libbdplus` on the Mac).

```sh
python3 tools/build_mpv.py      # the patched libmpv and BD-J jars, into build/
python3 dev.py [path/or/url]    # sets up .venv and starts the app
python3 dev.py --tests          # the test suite
```

`dev.py` rebuilds libmpv when its patches change and builds libhddvd-isoplay from a checkout beside
this one (`../libhddvd-isoplay`). `ISOPLAY_DEBUG=1` logs playback and network retries. Pushing a
`v*` tag builds every platform and publishes a release.

## License

MIT. Bundles include mpv and FFmpeg (GPL) and OpenJDK (GPLv2 with Classpath Exception); see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
