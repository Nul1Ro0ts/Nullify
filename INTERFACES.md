# Nullify — module contracts

Stack: **Python 3.10+ stdlib only** (no textual, no rich, no curses). The main app is a
hand-rolled truecolor ANSI renderer (`\x1b[38;2;r;g;bm`, alt screen, raw termios input).
`numpy` is optional and already installed for the spectrum FFT.

Ownership (do not edit outside your slice):

| file | owner | what |
|---|---|---|
| `nullify.py` (+ `README.md`, `install.sh`, `PKGBUILD`, `nullify.desktop`) | nullify-connected | TUI engine, screens, input, search, mpv IPC, install |
| `nullify_vis.py` | uncensored | animated spectrum visualizer |
| `nullify_dl.py` | uncensored | yt-dlp download manager |

Hard rules for both modules:
- Never write to stdout/stderr (the TUI owns the terminal; debug to `/tmp/nullify-vis.log` if needed).
- Import cleanly with `import nullify_vis` / `import nullify_dl` when cwd is `Projects/nullify`.
- No curses. No third-party packages except optional `numpy` in `nullify_vis.py`.
- Clean teardown: no zombie processes, no leaked threads, no leftover files.

---

## 1. `nullify_vis.py` — animated spectrum

Palette (Archstore truecolor theme — https://github.com/Mayzam-exe/Archstore):
- accent green `(0x37, 0xf4, 0x99)` for the lower half of a bar
- aur yellow `(0xe9, 0xf9, 0x41)` for the next quarter
- danger red `(0xf9, 0x51, 0x5d)` for the top quarter
- faint `(0x74, 0x77, 0x8c)` for unused/rest marks if any

```python
class Visualizer:
    MODES = ("bars", "led", "mirror")

    def __init__(self, width: int, height: int, mode: str = "bars") -> None: ...
    def resize(self, width: int, height: int) -> None: ...
    def set_mode(self, mode: str) -> None: ...
    def next_mode(self) -> str: ...          # cycles MODES, returns the new mode name
    def set_active(self, active: bool) -> None: ...  # True = playing & not paused; False = paused/idle/stopped
    def start(self) -> None: ...             # idempotent: start audio capture / animation thread
    def stop(self) -> None: ...              # idempotent: terminate child process(es), join threads
    def render(self) -> list[str]: ...       # exactly `height` lines, each ANSI-styled, visible width == width
```

`render()` must be fast (never blocks on I/O; reading happens in the worker thread) and
callable at ~30 fps. It must never raise on odd sizes: clamp width to >= 40 and height to >= 4
internally, and return exactly the requested number of lines of the requested visible width.

### bars (default — the CLIAMP look in the reference screenshot)
- 8 log-spaced bands across the width; band width `bw = max(1, (width - 7) // 8)`,
  1 space gap between bands; leftover columns go to the last band (or spread — cosmetic).
- For each band level `L` in `[0, 1]`, draw `height` rows using the eighth-block ramp
  `" ▁▂▃▄▅▆▇█"` (U+2581..U+2588). A cell whose vertical span is `[lo, hi]` (rowBottom,
  rowTop, bottom-up fractions) gets: space if `L <= lo`; `█` if `L >= hi`; otherwise the
  partial block for `(L - lo) / (hi - lo)`.
- Row colour is decided by its position from the bottom: bottom half (`rowBottom < 0.25`
  → red; `0.25 <= rowBottom < 0.5` → yellow; `rowBottom >= 0.5` → green). i.e. the
  bottom rows are green, middle yellow, top red — exactly like the reference.
- Silence / rest state: every band shows `▁` on the bottom row (full-width rest line).

### led
- 24 bands, `bw = max(1, (width - 23) // 24)`, 1 space gap, same eighth-block ramp and
  row-colour rule, same rest state. (Looks like 24 narrow Winamp LED columns.)

### mirror
- 16 bands, symmetric: band[i] = band[15-i], `bw = max(1, (width - 15) // 16)`, 1 space
  gap, same ramp/colour rule; mirrors the spectrum around the centre.

### Audio source
1. **Real spectrum** (default): capture the output monitor with
   `ffmpeg -nostdin -loglevel error -f pulse -i <monitor> -ac 1 -ar 16000 -f s16le -`.
   Find `<monitor>` via `pactl get-default-sink` → `<name>.monitor`; confirm it appears in
   `pactl list short sources`; else first `*.monitor` in that list; else `@DEFAULT_MONITOR@`.
   Read PCM from the pipe in a daemon thread, compute band energies (numpy `rfft` over
   2048-sample windows, Hann window, log-spaced bands ~30 Hz..14 kHz, dB scale), and
   smooth: fast attack (~0.55/frame), slow decay (~0.12/frame). Auto-normalise so quiet
   tracks still fill the display. When `not active` (paused/idle) the levels decay to rest.
2. **Synthetic fallback**: if `numpy` is missing, ffmpeg/pactl fails, or env
   `NULLIFY_VIS=synthetic` is set — generate smooth, musical-looking random-walk bars
   (bass bands bigger, 24 band values for aggregation) while `active`; decay to rest when not.
   Never crash on missing audio stack.
3. Start capture lazily in `start()`; do not spawn processes at import time. `stop()` must
   terminate ffmpeg and join threads (use short timeouts; never hang the app on quit).

Aggregation: capture computes up to 24 log bands; `bars`/`mirror` average adjacent bands
down to 8/16, `led` shows all 24.

Self-check you can run: instantiate at (160, 10), `start()`, `set_active(True)`, call
`render()` 30× with 33 ms sleeps, assert 10 lines each, each line's visible width (strip
ANSI CSI sequences) == 160; also at (40, 4) and (237, 12); `stop()` returns < 1 s.

---

## 2. `nullify_dl.py` — yt-dlp download manager

Downloads audio to a directory (`~/Music/Nullify`), sequential queue in one worker thread.

```python
class DownloadJob:
    key: str          # video id (or job id)
    video_id: str
    title: str
    status: str       # "queued" | "downloading" | "done" | "error"
    percent: float    # 0..100
    speed: str        # e.g. "2.4MiB/s" or ""
    eta: str          # e.g. "00:03" or ""
    path: str | None  # final absolute path when done
    error: str | None

class DownloadManager:
    def __init__(self, dest_dir: str) -> None: ...   # creates dest_dir if missing; starts worker thread
    def enqueue(self, video_id: str, title: str) -> str: ...  # returns job key; dedupes same video_id
    def status(self, key: str) -> DownloadJob | None: ...
    def current(self) -> DownloadJob | None: ...      # the job being downloaded now (or None)
    def queued_count(self) -> int: ...
    def pop_notices(self) -> list[tuple[str, str]]: ... # ("done"|"error", text); drained on read
    def cancel_all(self) -> None: ...
    def shutdown(self) -> None: ...                   # kill child, join thread, no hang
```

Command (tested, works on this box):

```
yt-dlp -f "bestaudio[ext=m4a]/bestaudio/best" --no-playlist --embed-metadata \
  --newline --progress --trim-filenames 120 --print after_move:filepath \
  -o "<dest_dir>/%(title)s.%(ext)s" "https://www.youtube.com/watch?v=<video_id>"
```

- Parse `--newline` progress lines like `[download]  42.0% of 302.04KiB at 2.78MiB/s ETA 00:03`
  into `percent`, `speed`, `eta`; status → `"downloading"` once the first progress line lands.
- The final `after_move:filepath` line is an absolute path → `job.path`. If yt-dlp's last
  stdout line is not an absolute existing path, scan `dest_dir` for the newest matching
  file, or error out.
- Exit 0 → `status="done"` + notice `("done", "Saved <path>")`. Non-zero → `status="error"`,
  `job.error` = last meaningful stderr line, notice `("error", "Download failed: <title> — <why>")`.
- Dedupe: enqueue of a `done` video → notice `("done", "Already downloaded: <path>")`, no
  second download. Enqueue while queued/downloading → return existing key, no duplicate.
- stderr must be captured too (yt-dlp prints some errors there); never print to our stdout/stderr.
- `shutdown()`/`cancel_all()` terminate the child (`terminate()`, wait 2 s, `kill()`), clear the
  queue, join the worker. Must finish in < 3 s.
- `title` is only for display; yt-dlp decides the real filename. No manual filename
  construction needed.

Self-check you can run (writes to /tmp/nullify-dl-test):
enqueue `jNQXAC9IVRw` ("Me at the zoo"), poll until done; assert `os.path.isfile(job.path)`
and 0 < os.path.getsize(job.path); then enqueue the same id again and assert the
"Already downloaded" notice; then `shutdown()` and time it (< 3 s).
