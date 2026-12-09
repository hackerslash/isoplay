<p align="center">
  <img src="isoplay/assets/icon.svg" width="96" alt="isoplay icon">
</p>

<h1 align="center">isoplay</h1>

<p align="center">
  Play Blu-ray, HD DVD and DVD discs straight from a link, menus and all, without downloading
  or mounting anything.
</p>

<p align="center">
  <a href="../../releases/latest"><b>Download</b></a>
</p>

![isoplay playing a Blu-ray disc menu](docs/screenshot.png)

## What it plays

- **Blu-ray**, with HDMV and BD-J (Java) menus and automatic AACS and BD+ decryption through
  bundled libraries. A frozen Java menu falls back to the main title.
- **HD DVD**, with HDi menus, through libhddvd-isoplay. Encrypted discs use keys from
  [`KEYDB.cfg` or the local libaacs cache](https://github.com/hackerslash/libhddvd-isoplay/blob/v0.3.4/README.md#encrypted-discs).
- **DVD**, with menus and CSS decryption through libdvdcss; **DVD-Audio** plays its main title.
- **CD images** kept as `.bin`/`.cue` (one file or one per track):
  - **Video CD** and **Super Video CD**: every MPEG track in turn, with the disc's entry points as chapters.
  - **Audio CD**: every track, one chapter each, under a visualizer with the album name and track number.
  - **Photo CD**: a slideshow, one picture every 5 seconds.
- Plain video files and links.

An encrypted Blu-ray or HD DVD with no key shows its disc ID and offers to pick a `KEYDB.cfg`.

From an `.iso` or `.img` behind a link (extensionless download links too), a `BDMV` or
`VIDEO_TS` folder on a WebDAV share (a link ending in `/`), a Blu-ray or DVD inside an
uncompressed `.zip`, or any of these, HD DVD folders included, on disk. A CD opens from its folder,
its `.cue` or its `.bin`. Images holding several discs, and folders holding several CUE sheets,
open a chooser. The host
must support HTTP `Range` requests; credentials go in the link (`https://user:pass@host/disc.iso`).
IsoPlay uses the decryption libraries automatically. For compatible encrypted Blu-ray and HD DVD
titles, the libraries look up the disc's key automatically in `KEYDB.cfg` under
`~/.config/aacs/` on Linux, `~/Library/Preferences/aacs/` on macOS, or `%APPDATA%\aacs\` on Windows.
HD DVD can also use media key and volume ID pairs, numbered title keys, or keys cached by libaacs.
BD+ titles may also require libbdplus configuration. Release bundles contain the libraries.
The keys and BD+ configuration come from your local setup.

isoplay reads a link in parallel and ahead of playback, adapting to what the host tolerates, and
keeps the blocks disc menus jump to in a disk cache, so menus stay quick over a network.

## Install

| OS | File | First launch |
|---|---|---|
| macOS (Apple silicon) | `isoplay-macos-arm64.zip` | Unsigned: right-click the app, then Open |
| Windows x64 | `isoplay-windows-amd64.zip` | SmartScreen: More info, then Run anyway |
| Linux x64 | `isoplay-linux-x86_64.tar.gz` | Ubuntu 24.04+ or equivalent |

libmpv and a trimmed Java runtime are bundled, so there is nothing else to install. The app
offers new releases and installs them, keeping the old version until the new one starts; turn
the check off in **Options**.

## Use

Paste a link (⌘V / Ctrl+V), type one (⌘L / Ctrl+L), drop a file or link on the window, or run
`isoplay <file-or-url>`.

| Key / mouse | Action |
|---|---|
| Arrows, Return, mouse | disc menus |
| Space, click | play or pause |
| ← → (Shift in disc menus) | seek 10 s |
| Page Up / Down | previous or next chapter (a CD's track, a Photo CD's picture) |
| ] / [ | fast forward / slow motion; \\ normal speed |
| . / , | next / previous frame |
| ↑ ↓, scroll wheel | volume |
| F, double click | full screen |
| M | disc popup menu |
| Backspace | disc menus: back (on Blu-ray, the popup key) |
| A | HD DVD: U-Control on or off; when the U lights up, Return turns its feature (e.g. picture in picture) on or off |
| B | HD DVD: add the scene to My Scenes |
| C, D, 0–9 | HD DVD: the remote's other colour and number buttons, as the disc uses them |
| A–D | Blu-ray: the red, green, yellow and blue buttons, as the disc uses them |
| Right click | tracks menu: audio, subtitles, angles, fit, disc options |
| Home | back to the start |

Films resume where you left off; discs with menus start at the menu. **Options** sets menus on
or off, preferred languages, audio passthrough and the disk cache (2 GB by default). **Copy
Diagnostics** puts versions and the recent log on the clipboard for a bug report. For a disc that
misbehaves, turn on **Detailed Logging**, restart isoplay, reproduce the problem, then **Save Log…**
(passwords in links are removed).

## Development

Running from source needs libmpv 0.42+; `tools/build_mpv.py` builds the patched one the bundle
ships (stock mpv opens disc images only from local paths).
Encrypted Blu-rays need the platform's libaacs and libbdplus packages (on the Mac, `brew install
libaacs libbdplus`; `dev.py` points libbluray at them), and release builds bundle them. Release
builds also need Zig 0.17.1 to build the HD DVD backend. Linux also needs `libasound2-dev`.

```sh
python3 tools/build_mpv.py      # patched libmpv into build/mpv, BD-J jars into build/libbluray
python3 dev.py [path/or/url]    # creates .venv, installs deps, starts the app
python3 dev.py --tests          # run the test suite
```

`dev.py` keeps the native code current: it reruns `tools/build_mpv.py` when that script or a patch
in `tools/` changed, and builds libhddvd-isoplay from a checkout beside this one
(`../libhddvd-isoplay`) on every start.

Pushing a `v*` tag builds every platform and publishes a release. `ISOPLAY_DEBUG=1` logs libmpv
and every upstream retry.

## License

MIT. Bundles include mpv and FFmpeg (GPL) and OpenJDK (GPLv2 with Classpath Exception); see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
