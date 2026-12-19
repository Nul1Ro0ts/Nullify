# Nullify

Ad-free YouTube music for the terminal — a retro, CLIAMP-style TUI: search YouTube,
pick a result with the arrow keys, hit Enter to stream it through `mpv`, or press
`d` to download the audio as `.m4a`. No account, no ads, no browser.

<img width="1280" height="1229" alt="image" src="https://github.com/user-attachments/assets/fdd80ad3-8346-44dc-a5ea-afad7da568f3" />


```
 N U L L I F Y                                              Search   Results
 ⠋ Searching YouTube for "lofi hip hop radio"…  2.0s
  ♫  lofi hip hop radio — beats to relax/study to   · Lofi Girl
  01:12 / 26:34:08   ● Streaming   · Lofi Girl
      ▁▁▁▁ ██████ ▇▇▇▇▇▇ ██████ ▃▃▃▃▃▃ ██████ ▅▅▅▅▅▅ ██████ ▂▂▂▂▂▂
      ██████ ██████ ██████ ██████ ██████ ██████ ██████ ██████ ██████
  ─────────────────●──────────────────────────────────────────────────────
 EQ  Flat       70  180  320  600  1k  3k  6k  12k  14k  16k
 VOL  ████████████████░░░░  100%  +0.0 dB
 SRC  YouTube  03/20  [Streaming]                                  ● Streaming
── Results for "lofi hip hop radio" ───────────────────────────────── 20 ──
 ▶  3. lofi hip hop radio — 24/7 beats to study, relax and code    Afro Lofi  0:00
    4. Best of lofi hip hop 2021 [beats to relax/study to]        Lofi Girl  1:02:11
  Esc Back  Space Pause  / Search  Enter Play  d Download  Ctrl+K Library  v Visualizer  e EQ  ? Help  q Quit
 Nullify v1.0.0 · vis:bars · EQ Flat                                     SPD [1x]
```

## Install

```bash
git clone https://github.com/Nul1Ro0ts/Nullify
cd Nullify
./install.sh
```

Installs `nullify` to `~/.local/bin/nullify` (plus its two helper modules in
`~/.local/share/nullify/`, the icon and a desktop entry). `~/.local/bin` is
already on PATH on Omarchy — type `nullify` to launch.

Runtime dependencies: `python3`, `yt-dlp`, `mpv`, `ffmpeg` (optional: `numpy`
for the real FFT spectrum, a Pulse/PipeWire monitor for audio capture).

```bash
sudo pacman -S python yt-dlp mpv ffmpeg python-numpy
```

## Usage

```bash
nullify                      # open the TUI
nullify "lofi hip hop"       # open the TUI and search immediately
nullify "https://youtu.be/…" # open the TUI with a URL queued
nullify --download "query"   # headless: download top result as m4a and exit
nullify --download <url|videoid>
nullify --dest DIR …         # override download directory (default ~/Music/Nullify)
nullify --version | --help
```

Downloads are written to `~/Music/Nullify/` as `m4a` with embedded metadata.
Set `NULLIFY_DEST=/some/dir` to change the default destination.

## Keys

| key | action |
|---|---|
| `/` or `Ctrl+F` | search YouTube (paste a URL to play/download it directly) |
| `↑` / `↓` (also `PgUp`/`PgDn`, `Home`/`End`) | move selection |
| `Enter` | play selected result (resolve with yt-dlp → stream via mpv; local files play directly) |
| `d` | download selected result's audio to `~/Music/Nullify` |
| `Ctrl+K` or `l` | toggle the local library (downloaded files in `~/Music/Nullify`) |
| `r` | rescan the local library (Library view) |
| `Space` | pause / resume |
| `←` / `→` | seek −5 s / +5 s |
| `+` / `-` | volume up / down (0–130 %) |
| `s` | stop playback |
| `v` | cycle visualizer: bars → led → mirror |
| `f` | toggle fullscreen visualizer |
| `e` | cycle EQ preset: Flat, Bass, Vocal, Treble, Loudness, Electronic |
| `i` | track info overlay |
| `?` | help overlay |
| `Ctrl+L` | full redraw |
| `Esc` | back / close overlay / cancel search input |
| `q` or `Ctrl+C` | quit (stops mpv, ffmpeg, downloads) |
| `l` | load (loads downloaded songs) |

When a track ends, Nullify advances to the next result in the list
automatically (and keeps going until the list ends or you quit).

## How it works

- **Search** — `yt-dlp --flat-playlist --dump-single-json "ytsearch20:<query>"`
  runs in a background thread; the UI stays live with a spinner.
- **Playback** — one persistent `mpv --idle` process is driven over its JSON
  IPC socket. Selecting a result resolves the best audio stream with
  `yt-dlp -j`, then `loadfile` sends the stream URL + headers to mpv. Time,
  duration, pause, volume and end-of-file events come back over the same socket.
- **Visualizer** — `nullify_vis.py` captures the default sink's monitor with
  `ffmpeg` (Pulse/PipeWire), runs an FFT (numpy) over 2048-sample windows into
  24 log bands with fast attack / slow decay, and falls back to a synthetic
  animation when no audio stack or numpy is available
  (`NULLIFY_VIS=synthetic` forces it).
- **Downloads** — `nullify_dl.py` runs a sequential `yt-dlp` queue in a worker
  thread, parses progress lines, dedupes already-downloaded tracks and reports
  completion/failure as footer notices.
- **Local library** — press `Ctrl+K` (or `l`) to flip the list over to the music directory
  (`~/Music/Nullify`, or `--dest`/`NULLIFY_DEST`): `.m4a/.mp3/.opus/.ogg/.flac/.wav/.aac`
  files are scanned in a worker thread, durations/tags filled in via `ffprobe`,
  and `Enter` sends the file path straight to mpv (no yt-dlp resolve). `r` rescans.
- **Rendering** — pure stdlib, hand-rolled truecolor ANSI renderer (alternate
  screen, raw termios input, 30 fps diffed redraws), palette sampled from the
  CLIAMP reference.

## Files

```
nullify.py       TUI engine, screens, input, search, mpv IPC, CLI   (installed as ~/.local/bin/nullify)
nullify_vis.py   animated spectrum visualizer (bars / led / mirror)  (installed to ~/.local/share/nullify/)
nullify_dl.py    yt-dlp download manager (queue, progress, dedupe)   (installed to ~/.local/share/nullify/)
nullify.svg      app icon
nullify.desktop  desktop launcher entry
install.sh       per-user installer (~/.local)
PKGBUILD         Arch package recipe
INTERFACES.md    module contracts (dev notes)
```

## Troubleshooting

- **No bars move / flat rest line** — the visualizer reads the default audio
  sink's monitor. Check `pactl get-default-sink` and that `ffmpeg` is installed;
  `NULLIFY_VIS=synthetic nullify` forces animated synthetic bars.
- **"yt-dlp not found" / search fails** — install/update `yt-dlp`
  (`yt-dlp -U` or `sudo pacman -S yt-dlp`); YouTube changes often, yt-dlp needs
  to be recent.
- **No sound** — Nullify streams to `mpv`, which uses your default PipeWire /
  PulseAudio sink; check `wpctl status`.

  ## Credits & Roles
  
  Nul1Ro0ts - Main Devloper - Build 99% of (Nullify)

  Mayzam-exe - Helped with the theme/colours - https://github.com/Mayzam-exe/Archstore
