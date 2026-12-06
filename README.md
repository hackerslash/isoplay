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

- **Blu-ray**, with HDMV and BD-J (Java) menus; a frozen Java menu falls back to the main title.
- **HD DVD**, with HDi menus, through libhddvd-isoplay.
  Encrypted discs need their key in a `KEYDB.cfg`.
- **DVD**, with menus; **Video CD** and **DVD-Audio** play their main title.
- Plain video files and links.

From an `.iso` or `.img` behind a link (extensionless download links too), a `BDMV` or
`VIDEO_TS` folder on a WebDAV share (a link ending in `/`), a Blu-ray or DVD inside an
uncompressed `.zip`, or any of these, HD DVD folders included, on disk. Images holding several
discs open a chooser. The host
must support HTTP `Range` requests; credentials go in the link (`https://user:pass@host/disc.iso`).
Blu-ray and DVD images must already be decrypted (no AACS), so retail UHD discs won't play as
they are.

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
| Page Up / Down | previous or next chapter |
| ] / [ | fast forward / slow motion; \\ normal speed |
| . / , | next / previous frame |
| ↑ ↓, scroll wheel | volume |
| F, double click | full screen |
| M | disc popup menu |
| A | HD DVD: U-Control on or off; when the U lights up, Return turns its feature (e.g. picture in picture) on or off |
| B | HD DVD: add the scene to My Scenes |
| C, D, 0–9 | HD DVD: the remote's other colour and number buttons, as the disc uses them |
| Right click | tracks menu: audio, subtitles, angles, fit, disc options |
| Home | back to the start |

Films resume where you left off; discs with menus start at the menu. **Options** sets menus on
or off, preferred languages, audio passthrough and the disk cache (2 GB by default). **Copy
Diagnostics** puts versions and the recent log on the clipboard for a bug report.

With HD DVD menus enabled, arrows and Return remain disc controller buttons even when the HDi
graphics are hidden. Shift+Left/Right seeks; Space sends Pause/Play through the disc's input
handlers, allowing a game to open its options instead of pausing the movie clock.

## Development

Running from source needs libmpv 0.42+; `tools/build_mpv.py` builds the patched one the bundle
ships (stock mpv opens disc images only from local paths).

```sh
python3 tools/build_mpv.py      # patched libmpv into build/mpv, BD-J jars into build/libbluray
python3 dev.py [path/or/url]    # creates .venv, installs deps, starts the app
python3 dev.py --tests          # run the test suite
```

Pushing a `v*` tag builds every platform and publishes a release. `ISOPLAY_DEBUG=1` logs libmpv
and every upstream retry.

## License

MIT. Bundles include mpv and FFmpeg (GPL) and OpenJDK (GPLv2 with Classpath Exception); see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
