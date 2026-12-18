"""nullify_vis.py — Nullify animated spectrum visualizer (bars / led / mirror).

Owner: uncensored.  Contract: Projects/nullify/INTERFACES.md §1.

* Python 3.10+ stdlib only; ``numpy`` is optional (FFT path).
* Never writes to stdout/stderr (the TUI owns the terminal).
* No curses, no third-party packages besides optional numpy.
* Spawns the ffmpeg monitor capture lazily in :meth:`Visualizer.start`;
  :meth:`Visualizer.stop` reaps the child and joins the worker thread.
"""
from __future__ import annotations

import math
import os
import random
import re
import shutil
import subprocess
import threading
import time

try:  # optional — the synthetic fallback covers a missing numpy
    import numpy as _np
except Exception:  # pragma: no cover
    _np = None

# --- palette (Archstore truecolor palette) ---------------------------------
# Source: https://github.com/Mayzam-exe/Archstore (src/ui.rs)
_GREEN = (0x37, 0xF4, 0x99)    # ACCENT — lower half of a bar
_YELLOW = (0xE9, 0xF9, 0x41)   # AURY — next quarter
_RED = (0xF9, 0x51, 0x5D)      # DANGER — top quarter
_GREY = (0x74, 0x77, 0x8C)     # FAINT — rest / unused marks

_RAMP = " ▁▂▃▄▅▆▇█"  # U+2581..U+2588; index 0 is space
_RESET = "\x1b[0m"

_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# --- audio analysis geometry -------------------------------------------------
_N_BANDS = 24
_SR = 16000
_FFT_N = 2048
_BIN_HZ = _SR / _FFT_N
_F_LO = 30.0
_F_HI = _SR * 0.468  # 7488 Hz — a 16 kHz stream cannot carry 14 kHz (Nyquist 8 kHz)
_EDGES = [_F_LO * (_F_HI / _F_LO) ** (k / _N_BANDS) for k in range(_N_BANDS + 1)]
_NBINS = _FFT_N // 2 + 1
_BAND_BINS: list[tuple[int, int]] = []
for _k in range(_N_BANDS):
    _b0 = max(1, min(_NBINS - 1, int(round(_EDGES[_k] / _BIN_HZ))))
    _b1 = max(_b0 + 1, min(_NBINS, int(round(_EDGES[_k + 1] / _BIN_HZ))))
    _BAND_BINS.append((_b0, _b1))
_HANN = _np.hanning(_FFT_N).astype(_np.float32) if _np is not None else None

_DB_SPAN = 46.0        # dynamic range below the running peak, dB
_DB_DECAY = 0.6        # dB per analysis window the running peak relaxes
_SILENCE_DB = -100.0   # digital silence on the monitor maps to rest
_ATTACK = 0.55         # per-frame smoothing (fast rise)
_DECAY = 0.12          # per-frame smoothing (slow fall)
_SYNTH_HOP = 0.033     # synthetic animator tick, seconds

MODES = ("bars", "led", "mirror")


def _sgr(rgb: tuple[int, int, int]) -> str:
    return "\x1b[38;2;%d;%d;%dm" % rgb


def _visible_width(s: str) -> int:
    return len(_CSI_RE.sub("", s))


def _fit_line(line: str, width: int) -> str:
    """Cut/pad a rendered line to exactly ``width`` visible columns (ANSI aware)."""
    if width <= 0:
        return ""
    if _visible_width(line) == width:
        return line
    out: list[str] = []
    vis = 0
    i = 0
    n = len(line)
    while i < n and vis < width:
        ch = line[i]
        if ch == "\x1b":
            m = _CSI_RE.match(line, i)
            if m:
                out.append(m.group(0))
                i = m.end()
                continue
            i += 1
            continue
        out.append(ch)
        vis += 1
        i += 1
    s = "".join(out)
    if vis < width:
        s += " " * (width - vis)
    if "\x1b[" in s and not s.endswith(_RESET):
        s += _RESET
    return s


def _aggregate(levels: list[float], n: int) -> list[float]:
    """Average the 24 source bands down to ``n`` adjacent groups."""
    src = len(levels)
    out: list[float] = []
    for i in range(n):
        a = (i * src) // n
        b = ((i + 1) * src) // n
        if b <= a:
            b = a + 1
        seg = levels[a:b]
        out.append(sum(seg) / len(seg))
    return out


def _layout(bands: int, width: int) -> tuple[int, list[int]]:
    """Columns per band + gap for a line of ``width`` visible cells."""
    gap = 1
    avail = width - gap * (bands - 1)
    if avail < bands:  # tiny width: drop the gaps so every band keeps >= 1 column
        gap = 0
        avail = width
    bw = max(1, avail // bands)
    widths = [bw] * bands
    extra = width - (bw * bands + gap * (bands - 1))
    i = 0
    while extra > 0:
        widths[i % bands] += 1
        extra -= 1
        i += 1
    return gap, widths


def _find_monitor() -> str:
    """Pulse monitor source name: default sink + '.monitor', else first *.monitor."""
    pactl = shutil.which("pactl")
    if not pactl:
        return "@DEFAULT_MONITOR@"

    def run(args: list[str]) -> str:
        try:
            r = subprocess.run(
                [pactl, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            )
            if r.returncode != 0:
                return ""
            return r.stdout.decode("utf-8", "replace")
        except Exception:
            return ""

    sink_lines = [ln.strip() for ln in run(["get-default-sink"]).splitlines() if ln.strip()]
    names: list[str] = []
    for ln in run(["list", "short", "sources"]).splitlines():
        parts = ln.split("\t")
        if len(parts) >= 2 and parts[1].strip():
            names.append(parts[1].strip())
    if sink_lines:
        cand = sink_lines[0]
        if not cand.endswith(".monitor"):
            cand += ".monitor"
        if cand in names:
            return cand
    for n in names:
        if n.endswith(".monitor"):
            return n
    return "@DEFAULT_MONITOR@"


class Visualizer:
    """Animated spectrum strip for the Nullify TUI.

    ``render()`` is pure CPU (never blocks on I/O); the capture runs in a
    daemon thread started lazily by :meth:`start`.
    """

    MODES = MODES

    def __init__(self, width: int, height: int, mode: str = "bars") -> None:
        self._width = int(width)
        self._height = int(height)
        self._mode = mode if mode in MODES else "bars"
        self._active = False

        self._lock = threading.RLock()
        self._target = [0.0] * _N_BANDS   # raw normalised band levels from the worker
        self._levels = [0.0] * _N_BANDS   # smoothed levels (render-side state)
        self._top_db = -120.0             # running peak for auto-normalisation
        self._synth_state = [0.0] * _N_BANDS

        self._running = False
        self._stop_evt: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._source = "idle"  # diagnostics only: idle | pcm | synthetic

    # -- control surface -----------------------------------------------------
    @property
    def mode(self) -> str:
        """Current render mode name (read-only; the TUI footer reads this)."""
        return self._mode

    def resize(self, width: int, height: int) -> None:
        self._width = int(width)
        self._height = int(height)

    def set_mode(self, mode: str) -> None:
        if mode in MODES:
            self._mode = mode

    def next_mode(self) -> str:
        i = MODES.index(self._mode) if self._mode in MODES else 0
        self._mode = MODES[(i + 1) % len(MODES)]
        return self._mode

    def set_active(self, active: bool) -> None:
        self._active = bool(active)

    # -- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            evt = threading.Event()
            self._stop_evt = evt
            t = threading.Thread(target=self._run, args=(evt,), name="nullify-vis", daemon=True)
            self._thread = t
        t.start()

    def stop(self) -> None:
        with self._lock:
            evt = self._stop_evt
            thread = self._thread
            proc = self._proc
            self._running = False
            self._stop_evt = None
            self._thread = None
            self._proc = None
        if evt is not None:
            evt.set()
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.8)
        if proc is not None:
            try:
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=0.4)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=0.4)
                        except Exception:
                            pass
            except Exception:
                pass
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass

    # -- render --------------------------------------------------------------
    def render(self) -> list[str]:
        with self._lock:
            req_w = self._width
            req_h = self._height
            mode = self._mode
            active = self._active
            targets = list(self._target)
            levels = self._levels
        if req_h <= 0:
            return []
        if req_w <= 0:
            return [""] * req_h

        # one smoothing step per frame: fast attack, slow decay
        for i in range(_N_BANDS):
            t = targets[i] if active else 0.0
            cur = levels[i]
            if t > cur:
                cur += (t - cur) * _ATTACK
            else:
                cur -= (cur - t) * _DECAY
            if cur < 0.0:
                cur = 0.0
            elif cur > 1.0:
                cur = 1.0
            levels[i] = cur

        # internal geometry is never smaller than 40x4; the result is fitted
        # back to the requested box so odd sizes still return exact lines.
        W = max(40, req_w)
        H = max(4, req_h)
        if mode == "led":
            bands = list(levels)
        elif mode == "mirror":
            half = _aggregate(levels, 8)
            bands = half + half[::-1]
        else:
            bands = _aggregate(levels, 8)

        gap, widths = _layout(len(bands), W)
        rows: list[str] = []
        for r in range(H - 1, -1, -1):  # top line first
            rows.append(self._row(r, H, bands, widths, gap))
        rows = rows[:req_h]
        return [_fit_line(s, req_w) for s in rows]

    def _row(self, r: int, H: int, bands: list[float], widths: list[int], gap: int) -> str:
        lo = r / H
        hi = (r + 1) / H
        frac = r / H
        if frac < 0.5:
            rgb = _GREEN
        elif frac < 0.75:
            rgb = _YELLOW
        else:
            rgb = _RED
        out: list[str] = []
        cur_rgb: tuple[int, int, int] | None = None
        for i, (level, w) in enumerate(zip(bands, widths)):
            if i and gap:
                out.append(" " * gap)
            cell_rgb: tuple[int, int, int] | None
            if level <= lo:
                if r == 0:
                    ch = _RAMP[1]  # '▁' rest tick on the bottom row
                    cell_rgb = _GREY if level <= 1e-9 else rgb
                else:
                    ch = " "
                    cell_rgb = None
            elif level >= hi:
                ch = _RAMP[8]  # '█'
                cell_rgb = rgb
            else:
                f = (level - lo) / (hi - lo)
                k = int(round(f * 8.0))
                k = 1 if k < 1 else 7 if k > 7 else k
                ch = _RAMP[k]
                cell_rgb = rgb
            if cell_rgb is None:
                if cur_rgb is not None:
                    out.append(_RESET)
                    cur_rgb = None
                out.append(" " * w)
            else:
                if cur_rgb != cell_rgb:
                    out.append(_sgr(cell_rgb))
                    cur_rgb = cell_rgb
                out.append(ch * w)
        if cur_rgb is not None:
            out.append(_RESET)
        return "".join(out)

    # -- worker: capture / synthetic ----------------------------------------
    def _run(self, evt: threading.Event) -> None:
        proc: subprocess.Popen | None = None
        want_synth = os.environ.get("NULLIFY_VIS", "").strip().lower() == "synthetic"
        if _np is not None and not want_synth and not evt.is_set():
            try:
                proc = self._spawn_capture(evt)
            except Exception:
                proc = None
        if proc is not None:
            self._source = "pcm"
            try:
                self._pcm_loop(proc, evt)
            except Exception:
                pass
            finally:
                self._reap(proc)
                with self._lock:
                    if self._proc is proc:
                        self._proc = None
            if evt.is_set():
                return
        # synthetic fallback: numpy missing, ffmpeg/pactl failed, env override,
        # or a capture that died mid-stream
        if evt.is_set():
            return
        self._source = "synthetic"
        self._synth_loop(evt)

    def _spawn_capture(self, evt: threading.Event) -> subprocess.Popen | None:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return None
        monitor = _find_monitor()
        if not monitor:
            return None
        argv = [
            ffmpeg, "-nostdin", "-loglevel", "error",
            "-f", "pulse", "-i", monitor,
            "-ac", "1", "-ar", str(_SR),
            "-f", "s16le", "-",
        ]
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        # ffmpeg dies immediately on a missing/unusable monitor; give it a beat
        # to fail so the synthetic fallback can take over.
        deadline = time.monotonic() + 0.35
        while time.monotonic() < deadline:
            if proc.poll() is not None or evt.is_set():
                break
            time.sleep(0.02)
        if proc.poll() is not None or evt.is_set():
            self._reap(proc)
            return None
        with self._lock:
            self._proc = proc
        return proc

    def _pcm_loop(self, proc: subprocess.Popen, evt: threading.Event) -> None:
        if proc.stdout is None:
            return
        fd = proc.stdout.fileno()
        need = _FFT_N * 2  # s16le mono → 2 bytes per sample
        read_size = 1024   # 32 ms at 16 kHz
        buf = bytearray()
        try:
            while not evt.is_set():
                try:
                    chunk = os.read(fd, read_size)
                except InterruptedError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) >= need:
                    self._analyze(bytes(buf[-need:]))
                    if len(buf) > need * 3:
                        del buf[: len(buf) - need * 2]
        finally:
            with self._lock:
                self._target = [0.0] * _N_BANDS

    def _analyze(self, pcm: bytes) -> None:
        if _np is None or _HANN is None:
            return
        try:
            x = _np.frombuffer(pcm, dtype=_np.int16, count=_FFT_N).astype(_np.float32)
        except Exception:
            return
        if int(x.size) < _FFT_N:
            return
        x *= 1.0 / 32768.0
        spec = _np.fft.rfft(x * _HANN)
        power = (spec.real * spec.real + spec.imag * spec.imag) * (4.0 / (_FFT_N * _FFT_N))
        dbs = [10.0 * math.log10(float(power[b0:b1].mean()) + 1e-12) for b0, b1 in _BAND_BINS]
        top = max(dbs)
        with self._lock:
            if top < _SILENCE_DB:
                self._top_db = max(top, self._top_db - _DB_DECAY)
                self._target = [0.0] * _N_BANDS
                return
            if top > self._top_db:
                self._top_db = top
            else:
                self._top_db = max(top, self._top_db - _DB_DECAY)
            floor = self._top_db - _DB_SPAN
            levels: list[float] = []
            for d in dbs:
                v = (d - floor) / _DB_SPAN
                if v <= 0.0:
                    levels.append(0.0)
                elif v >= 1.0:
                    levels.append(1.0)
                else:
                    levels.append(v ** 0.8)
            self._target = levels

    def _synth_loop(self, evt: threading.Event) -> None:
        rnd = random.Random(0x4E554C4C)  # "NULL"
        state = self._synth_state
        t0 = time.monotonic()
        while not evt.wait(_SYNTH_HOP):
            with self._lock:
                active = self._active
            if not active:
                with self._lock:
                    self._target = [0.0] * _N_BANDS
                continue
            t = time.monotonic() - t0
            beat = 0.5 + 0.5 * math.sin(t * 2.0 * math.pi * 1.7)  # ~102 bpm
            beat = beat ** 3
            out = [0.0] * _N_BANDS
            for k in range(_N_BANDS):
                shape = 0.92 - 0.62 * (k / (_N_BANDS - 1))  # bass-heavy tilt
                target = shape * (0.72 + 0.28 * beat) + 0.10 * beat * (1.0 - k / 30.0)
                drift = rnd.uniform(-0.14, 0.14) * (0.35 + 0.65 * shape)
                cur = state[k] + (target - state[k]) * 0.16 + drift
                if cur < 0.0:
                    cur = 0.0
                elif cur > 1.0:
                    cur = 1.0
                state[k] = cur
                out[k] = cur
            with self._lock:
                self._target = out

    @staticmethod
    def _reap(proc: subprocess.Popen) -> None:
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=0.5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass
