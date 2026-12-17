# Changelog

## 0.6.6

- `isoplay --fullscreen <file-or-url>` starts in full screen for launchers such as ES-DE and LaunchBox:
  Esc, or a film's end, quits back to the launcher, and no update prompt covers the film
- Blu-ray Java menus that seek onto a playmark draw again: Avatar's top menu after the film showed only
  its backdrop
- DVD games play properly: no buffering spinner on an answer screen, skipping in a clip no longer jumps
  back to its start or loses A/V sync, and a screen waiting for Enter says so after 5 seconds
- UHD Blu-ray menus and image subtitles are no longer dim next to the HDR video

## 0.6.5

- Statistics overlay (Shift+I, or Video > Statistics): playback state, A/V sync and dropped frames, the
  video and audio formats with their bitrates, hardware or software decoding, what is buffered, the
  download speed and connections, CPU and memory, and a graph of bitrate against download speed
- A remote host remembers how many connections it settled on, so the next file from it starts at that
  speed instead of working up to it again
- Blu-ray playback uses libbluray 1.5.2

## 0.6.4

- HD DVD menus show their keyboard highlight on discs that send the button picture early: the arrow keys
  moved the focus but nothing was drawn
- An HD DVD warning that the disc marks unskippable says so instead of the seek bar snapping back
- HD DVD menus whose video files skip a number (a menu in HV000M02.EVO only) play instead of a black screen
- HD DVDs that load a second playlist after their logo no longer stay paused, discs with more than 64
  applications in a title and discs with an untrusted streaming buffer open, and disc scripts that
  replace XMLParser work

## 0.6.3

- Remote HD DVDs open without freezing the window, and a slow one is waited for instead of failing
  as "Nothing played from this"; an HD DVD that stops working mid-session says so
- A folder holding disc images (.iso, .img, .udf) offers them as discs, opening the largest
- A folder of videos in subfolders plays them all in turn, and macOS ._ files are skipped
- A zip of loose videos or songs plays them in turn; a renamed .cue.txt sheet in a zip works
- Music with cover art gets the visualizer, and a folder of songs shows each song's name
- Remote discs start sooner, and a dead host fails faster instead of retrying three times over

## 0.6.2

- Improved HD DVD menu navigation: the arrow keys move through menus and the highlight follows the focus
- HD DVD audio in LPCM no longer crackles
- Pause works on HD DVDs whose menu answers the pause key itself
- DVD button highlights show even with subtitles off, and after an HD DVD has been played
- Clicking a disc menu presses only the button under the pointer, the highlight follows the pointer
  without lag, and a double click on a button no longer toggles full screen
- HD DVD menus that take no mouse leave clicks to the player (play, pause, full screen)
- Esc closes playback (in full screen it leaves full screen first), the back button comes back when
  the mouse moves over a disc menu, and the cursor hides again in full screen
- CVD and Super VCD subtitles show, for discs opened from local disk
- MP3+G karaoke: an .mp3 with its .cdg beside it plays with its pictures, from a folder or a zip
- A CUE sheet over FLAC or WAV files plays as an album, and a folder of loose videos plays them in turn
- SACD images play their DSD track

## 0.6.1

- DVD games play: arrows, Enter and clicks reach the buttons on a game's screens, the highlight shows
  as soon as a screen appears, a seek restarts the screen instead of losing its buttons, and the
  control bar stays out of the way unless the mouse is at the bottom edge
- A DVD that forbids skipping (a warning, a game) says so instead of jumping the seek bar
- DVD images with only an ISO 9660 file system open, menus and all
- CD+G karaoke discs show their pictures and lyrics, from a CloneCD rip's .sub beside its .img, and an
  .img with its CUE sheet opens as a CD
- CVDs play each song whole, with the right length and chapters: they ran into each other and the seek
  bar showed hours. Their CUE sheets open even when they name the .bin in Chinese (GBK)
- Super VCD chapters land where they play, even where the bitrate varies
- CD-i karaoke discs play each song in turn
- A release folder of CD rips (CD1, CD2, a sample) offers its discs, not its trailer, and .cue.txt
  sheets open like .cue
- Photo CD Portfolio discs play their music under the slideshow, its pictures spread over it
- Audio and subtitle tracks with no name or language are listed as Audio 1, Audio 2 instead of their
  codec alone
- After an update, See Changelog opens the new version's notes
- The saved-parts bar works for a video played straight off a share

## 0.6.0

- CD images: Video CD and Super Video CD play every MPEG track with the disc's entry points as
  chapters, audio CDs play every track under a visualizer with the album name and track number,
  and Photo CDs play as a slideshow. They open from a folder, a `.cue`, a `.bin` or an uncompressed
  zip, and a folder of several CUE sheets opens the disc chooser
- HD DVD: J rewinds (2× to 16×, Shift+J for slow rewind), T opens the disc's top menu, and video a
  disc resizes or slides (picture-in-picture, menus that shrink the film) now moves smoothly
  instead of jumping
- HD DVD menu text is drawn at the size discs were laid out for, so labels no longer overlap
  their values (Bourne Ultimatum's chapter panel) or spill out of their boxes (The Matrix)
- HD DVDs play the audio track the disc picks instead of a commentary (TMNT, The Matrix), and the
  settings menu shows what is actually playing
- An HD DVD whose menu bar closes keeps playing the film instead of jumping to the next title
- Back (⌘W / Ctrl+W) returns to the start screen at once, even from an HD DVD or a heavy disc
- Waiting for a disc's next clip or title shows the buffering spinner instead of looking paused
- Quick presses of → each skip another 10 seconds, and the time no longer jumps back while a seek
  loads over a slow link
- Space during fast forward, slow motion or rewind goes back to normal speed
- Disc menus redraw only what changed, so they stay smooth on slower machines
- The message in the top left corner always fits its text
- Settings toggles on Windows and Linux are switches, like the rows above them
- A disc script stuck in a loop no longer keeps the old HD DVD running after you close it, and odd
  disc data can no longer crash the app (libhddvd-isoplay 0.4.0)

## 0.5.9

- HD DVD menus work on Windows N editions: the HD DVD library no longer needs Media Foundation
  (libhddvd-isoplay 0.3.5 plays menu sounds through DirectSound)
- BD-J menus that play clips in a panel, such as the PS3 welcome disc's, show the video inside
  the panel instead of full screen behind the menu
- DVD menus with a timeout stay on screen until you choose something, instead of flashing past
  (Tokyo Drift's Bonus menu)
- VC-1 video (every HD DVD, many Blu-rays) is decoded in software, which stops speckled dark
  frames on some Windows graphics drivers
- Toggles in the Windows and Linux settings menu show a tick when they're on
- An HD DVD finds the KEYDB.cfg chosen in isoplay on the Mac too
- Detailed Logging no longer fills the log with encoding errors on Windows

## 0.5.8

- The screen no longer sleeps while a film plays, on macOS, Windows and Linux; it can sleep again
  when you pause or the film ends
- Backspace goes back in DVD and Blu-ray menus (on Blu-ray it presses the popup key), and A–D
  press a Blu-ray remote's red, green, yellow and blue buttons, which BD-J menus such as the PS3's
  use to leave a submenu
- An HD DVD whose menu library can't load (Windows N without Media Foundation) plays its main title
  instead of showing an error
- Detailed Logging in Help (Options on Windows and Linux) records everything after a restart, and
  Save Log… writes it to a file for a bug report, with passwords in links removed. Copy
  Diagnostics also says whether the HD DVD library loaded
- `python dev.py --tests` uses the patched libmpv, like the app

## 0.5.7

- Blu-ray picture-in-picture: the video window and commentary audio a disc turns on (such as
  Cine-Explore) are shown and mixed in; a disc that keeps them in a separate file says so
- A zip offers every disc image and disc folder in it, and one that packs the disc in RAR or 7z
  parts says so instead of playing its sample clip
- Blu-ray images that wouldn't open now play: images without an ISO9660 bridge whose `BDMV` sits
  deep, and images that record their UDF metadata file as a plain file entry (Ratatouille)
- BD-J menus no longer stop playback when they switch to another menu title (Ratatouille's Total
  Menus), and no longer sometimes sit on a loading spinner forever because their images were
  reported as failed after loading
- A BD-J menu that idles with nothing to show falls back to the main title after 30 seconds
- `ISOPLAY_DEBUG=verbose` writes mpv's full log, with libbluray's and the disc's BD-J messages,
  to `isoplay-mpv.log` in the temp folder

## 0.5.6

- Links stream faster from the start: isoplay opens more connections at once as long as the host
  accepts them (up to 32, from 10), and archive.org links start with 8
- HD DVDs played without menus start the film, not the disc's trailer (Advanced Content discs)
- An encrypted Blu-ray or HD DVD with no key shows its disc ID and offers to choose a `KEYDB.cfg`:
  isoplay installs it where libaacs looks and reopens the disc, or says the file has no key for it
- Leaving an HD DVD while it streams no longer crashes the player
- `dev.py` runs the latest native code too: it rebuilds libmpv when its build script or patches
  change, and libhddvd-isoplay from the checkout beside this one
- Uses libhddvd-isoplay 0.3.4

## 0.5.5

- CSS-protected DVDs play, through a bundled libdvdcss
- Encrypted Blu-rays decrypt automatically through bundled libaacs and libbdplus, given your
  `KEYDB.cfg` (and BD+ configuration); a failure says why instead of a generic error
- HD DVDs also find keys from media key and volume ID pairs, numbered title keys, or libaacs's
  local cache
- Uses libhddvd-isoplay 0.3.3

## 0.5.4

- HD DVDs get their own badge in the recent list, instead of the generic disc, and DVDs the DVD logo
- Uses libhddvd-isoplay 0.3.2, libhddvd under a new name

## 0.5.3

- HD DVD remote colour buttons on the plain A, B, C and D keys (were Shift+F1 to F4): A turns
  U-Control on or off, and Return then opens what it offers, such as picture in picture; B adds
  the scene to My Scenes

## 0.5.2

- **Trick play.** `]` fast forwards (2× to 16×), `[` plays in slow motion (½×, ¼×), `\` goes back
  to normal speed, `.` and `,` step a frame forward or back
- The track menu names HD DVD tracks as the disc does ("English DD+ 5.1", "Director
  Commentary"), and picking an audio or subtitle track from it always switches
- HD DVD angle blocks: an Angle section in the track menu while one plays
- HD DVDs played without menus start on the disc's main audio track
- Blu-rays started from their menu list the film's own audio and subtitle tracks, with their
  languages, instead of a trailer's
- DVD menus' button highlights no longer show up as a subtitle track
- Pause works in HD DVD menus too
- The controls appear when you move the mouse, not when you use the keyboard
- Uses libhddvd 0.3.1

## 0.5.1

- HD DVDs whose start-up switches to another playlist (Transformers) reach their menu instead
  of staying on the loading animation
- Picking a scene or skipping in an HD DVD's main title no longer leaves the picture black
- Changing the audio language on an HD DVD keeps the sound, however often you change it, and
  picks the right track after a skip
- → and ← skip from where you are on an HD DVD, even when pressed in quick succession
- HD DVD games and menus remember what they save (scores, settings) between plays
- Uses libhddvd 0.3.0

## 0.5.0

- **HD DVD menus.** HD DVD discs play with their own menus, from a file or a link: the pop-up
  and top menus, buttons by arrow keys, Enter or the mouse, menu sounds, subtitles, picture-in-
  picture and commentary, chapters and every audio track. The remote's A–D buttons are Shift+F1
  to F4, and the number keys go to the disc. Turning menus off plays the main title straight
  away. Powered by [libhddvd](https://github.com/hackerslash/libhddvd)
- Standard Content HD DVDs (no HDi menus) play too, opening at their own menu or, with menus
  off, straight into the main title
- Encrypted HD DVDs need their key in a `KEYDB.cfg`; without it isoplay says which disc ID is
  missing

## 0.4.2

- Clicking the seek bar keeps it at the spot you picked while that part loads, instead of
  jumping back until it plays
- The seek bar shades what is already loaded in green, and on titles lifted out of a disc image
  what the disk cache holds in a dimmer green
- Links whose server can't skip (it always sends the whole file) no longer stall when you seek:
  the seek bar is off, ← → and Home only move within what has loaded, and they start from the
  beginning instead of a remembered spot

## 0.4.1

- ← and → skip 10 s on discs whenever no disc menu is on screen; they used to move the
  menu cursor for the whole disc, so the film could only be skipped with Shift. ↑ and ↓ change
  the volume outside menus too
- Volume goes up to 150%, from the slider, the scroll wheel or ↑ and ↓

## 0.4.0

- **isoplay now plays through libmpv instead of libVLC.** Disc menus take the mouse on every
  platform: hover a button to highlight it, click to choose it. Video is drawn inside the
  window, so the controls, toasts and spinner move with it instead of trailing behind
- Films resume where you left off; press Home to start over. Discs played with menus always
  start at the menu
- Preferred audio and subtitle languages, audio passthrough to a receiver, and **Copy
  Diagnostics**, a report for bug reports with passwords removed
- Without a disc menu, the mouse controls playback: click to pause, double click for full
  screen, scroll for volume, right click for the tracks menu
- Flaky hosts are survived: throttling and server errors are retried with backoff (honouring
  Retry-After), a dropped connection resumes where it stopped, and an error page never
  corrupts the next read. A file that changes on the server while playing stops with a message
  instead of playing garbage
- Opening is faster and says what it is doing ("Checking the link", "Listing the share",
  "Reading the disc"). A reopened share skips its listing, read-ahead requests grow with the
  host's speed, and the start of each menu clip or resume point stays in the disk cache
- Seeks show the buffering spinner while the picture is frozen
- Linux no longer forces X11, so isoplay can run as a native Wayland app

## 0.3.7

- A disc's top menu no longer hides behind a "Buffering 0%" spinner: libVLC reports a menu waiting
  for a choice as buffering, so a disc like Eega looked stuck after its intro. That wait no longer
  counts toward the slow-connection warning either
- A slow host no longer gets an open called off: the 45 s "Nothing played from this" limit now
  only applies while no data is arriving, so a disc that takes a minute to show its first frame
  plays instead of being abandoned

## 0.3.6

- Reopening a disc skips most of its round trips: what a disc was opened with is kept in a disk
  cache, 2 GB by default and sized (or turned off and cleared) under **Options → Disk Cache**.
  Read-ahead of the film itself isn't kept, so it can't flush out the menus
- Read-ahead finds how many connections a host takes, as TCP finds its window: one more per round
  while there is more to fetch, halved on a 429 or a failure, up to 10 for a link
- A Blu-ray whose BD-J menu libbluray can't run, which froze at the end of a feature-length title
  the moment it opened, now plays its main title instead, and says so
- Playback that keeps stalling (three pauses of 3 s or more within 3 minutes) says the connection
  is too slow for the video, and how fast it is arriving; the brief buffering after a seek or a
  menu doesn't count
- Quitting no longer waits up to 30 s for a download in flight; closing wakes it straight away
- Opening a link costs one request fewer: the probe's answer already carries the file's size
- A share's files share one 256 MiB memory budget, instead of each holding up to 192 MiB
- Bundles are ~20 MB smaller: QtPdf, QtQuick, QtQml and the virtual keyboard are left out, and the
  build now starts the window offscreen to prove what's left still draws it

## 0.3.2

- HD DVD, Video CD, DVD-Audio and plain rips of media files now play from an ISO or a `.zip`:
  with no menu format libVLC can navigate, the main title is served as itself, numbered
  `.EVO`/`.VOB`/`.DAT` parts joined back into one stream
- Local `.zip` discs no longer have to be extracted first; they open like a linked one
- A disc image stored inside a `.zip` is opened in turn, so a release that ships `movie.iso`
  in an archive keeps its menus instead of being refused
- Local ISO9660 Blu-rays get their menus too: they are republished as UDF like a linked one
  rather than handed to libbluray, which cannot read ISO9660
- **WebDAV shares play like a folder.** Paste a share URL and the disc folder on it is listed
  with PROPFIND and projected as UDF, so a `BDMV` or `VIDEO_TS` tree streams with its menus
  without being downloaded or mounted. A share with no disc on it plays its largest media file
- Links carrying credentials (`https://user:pass@host/disc.iso`) now authenticate, so WebDAV
  shares and other protected hosts work. The user:pass was previously handed to DNS as part of
  the hostname, so the link failed to resolve at all
- A host that advertises `Accept-Ranges` and then answers with the whole file is now refused
  in seconds. The body read was unbounded, so such a link tried to buffer the entire file into
  memory before anything noticed the range had been ignored
- `ISOPLAY_DEBUG=1` now also reports upstream retries and errors the local server hits, which
  were being swallowed silently
- Transport controls no longer stay pinned over a disc menu: a still menu reports "not playing",
  which the auto-hide rule read as "keep the controls up"
- Java (BD-J) menus that draw text no longer stay black: libbluray looks for the Lucida fonts the
  JDK stopped shipping in 11, so the bundled runtime now carries DejaVu under those names
- Streaming stays within what hosts allow: read-ahead goes out as a few 4 MiB requests, about
  20 s ahead of the player, and backs off on a 429, where a dozen small requests at once got a
  CDN to refuse the connection outright. Discs inside a zip or ISO get read-ahead again
- A multi-disc zip opens in seconds: only the chosen disc's headers are read, merged and in
  parallel, instead of every entry's one round trip at a time (~17 min for a 1007-file season)
- WebDAV discs start about twice as fast: folders are listed in parallel, the disc's small files
  are fetched ahead, and the player never queues behind that speculative traffic
- Known: some studios' BD-J menus (Disney 3D among them) don't run on libbluray at all; use
  **Play Main Title Without Menus** for those

Known: disc menus cannot be clicked on macOS. libVLC embeds through `caopengllayer`, whose view
gets no mouse-moved events from a Qt-owned window, so nothing highlights under the pointer.
`--vout`/`:vout` are ignored when embedding, so the NSView-based output can't be selected.
Arrow keys and Return navigate menus as before.

## 0.3.0

- Discs stored uncompressed in a `.zip` now stream in place, without unpacking
- Links are identified by their first bytes, so extensionless download links work
- Open Disc Folder…, with a chooser when a folder holds several rips
- Fit, fill and stretch modes, and external subtitle files
- Remove a single item from Recent by hovering its row
- A source that won't play returns to the start screen with the reason, instead of a black screen
- Recent only records what actually played
