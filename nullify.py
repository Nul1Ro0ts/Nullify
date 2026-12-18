#!/usr/bin/env python3
# language: Python 3.10+, file: nullify.py, target: Linux terminal (Arch / Omarchy)
# Nullify — ad-free YouTube music for the terminal (CLIAMP-style TUI).
# Search: yt-dlp · Playback: mpv (JSON IPC) · Visualizer: nullify_vis · Downloads: nullify_dl
from __future__ import annotations

import argparse
import json
import math
import os
import queue
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

VERSION = "1.0.0"
APP_NAME = "Nullify"


# ---------------------------------------------------------------------------
# Sibling modules (nullify_vis.py / nullify_dl.py) — repo, install dir, cwd
# ---------------------------------------------------------------------------
def _bootstrap_modules() -> bool:
    here = Path(__file__).resolve().parent
    cands = [here, Path.home() / ".local/share/nullify", Path("/usr/share/nullify"),
             Path.home() / "Projects/nullify", Path.cwd()]
    for c in cands:
        try:
            if (c / "nullify_vis.py").is_file() and (c / "nullify_dl.py").is_file():
                if str(c) not in sys.path:
                    sys.path.insert(0, str(c))
                return True
        except OSError:
            pass
    return False


_HAVE_MODULES = _bootstrap_modules()
if _HAVE_MODULES:
    import nullify_vis as _vis_mod  # noqa: E402
    import nullify_dl as _dl_mod    # noqa: E402
else:  # pragma: no cover — only if installed without its modules
    _vis_mod = None
    _dl_mod = None

MUSIC_DIR = Path(os.environ.get("NULLIFY_DEST") or (Path.home() / "Music" / "Nullify"))


# ---------------------------------------------------------------------------
# Minimal built-in fallbacks (used only when the sibling modules are missing)
# ---------------------------------------------------------------------------
class _MiniJob:
    def __init__(self, key: str, video_id: str, title: str) -> None:
        self.key = key
        self.video_id = video_id
        self.title = title
        self.status = "queued"
        self.percent = 0.0
        self.speed = ""
        self.eta = ""
        self.path: str | None = None
        self.error: str | None = None


class _MiniDownloader:
    def __init__(self, dest_dir: str) -> None:
        self.dest = Path(dest_dir).expanduser()
        self.dest.mkdir(parents=True, exist_ok=True)
        self._q: queue.Queue = queue.Queue()
        self._jobs: dict[str, _MiniJob] = {}
        self._notices: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        threading.Thread(target=self._loop, daemon=True).start()

    def enqueue(self, video_id: str, title: str) -> str:
        with self._lock:
            old = self._jobs.get(video_id)
            if old and old.status == "done":
                self._notices.append(("done", f"Already downloaded: {old.path or ''}"))
                return video_id
            if old and old.status in ("queued", "downloading"):
                return video_id
            job = _MiniJob(video_id, video_id, title)
            self._jobs[video_id] = job
            self._q.put(job)
        return video_id

    def status(self, key: str):
        return self._jobs.get(key)

    def current(self):
        for j in self._jobs.values():
            if j.status == "downloading":
                return j
        return None

    def queued_count(self) -> int:
        return sum(1 for j in self._jobs.values() if j.status == "queued")

    def pop_notices(self):
        with self._lock:
            out = self._notices[:]
            self._notices.clear()
            return out

    def cancel_all(self) -> None:
        with self._lock:
            for j in list(self._q.queue):
                if isinstance(j, _MiniJob):
                    j.status = "error"
                    j.error = "cancelled"
            while not self._q.empty():
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break

    def shutdown(self) -> None:
        self.cancel_all()
        p = self._proc
        if p is not None:
            try:
                p.terminate()
            except Exception:
                pass
        self._q.put(None)

    def _loop(self) -> None:
        while True:
            job = self._q.get()
            if job is None:
                return
            job.status = "downloading"
            cmd = ["yt-dlp", "-f", "bestaudio[ext=m4a]/bestaudio/best", "--no-playlist",
                   "--embed-metadata", "--newline", "--progress", "--trim-filenames", "120",
                   "--print", "after_move:filepath", "-o", str(self.dest / "%(title)s.%(ext)s"),
                   f"https://www.youtube.com/watch?v={job.video_id}"]
            path = None
            err = ""
            try:
                self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                              stdin=subprocess.DEVNULL, text=True)
                for line in self._proc.stdout:
                    line = line.rstrip("\n")
                    m = re.match(r"^\[download\]\s+(\d+(?:\.\d+)?)%", line)
                    if m:
                        job.percent = float(m.group(1))
                        ms = re.search(r"\bat\s+(\S+)", line)
                        job.speed = ms.group(1) if ms else ""
                        me = re.search(r"ETA\s+(\S+)", line)
                        job.eta = me.group(1) if me else ""
                    elif line.startswith("/"):
                        path = line
                rc = self._proc.wait()
            except Exception as exc:
                rc = 1
                err = str(exc)
            self._proc = None
            if rc == 0:
                job.status = "done"
                job.percent = 100.0
                job.path = path
                with self._lock:
                    self._notices.append(("done", f"Saved {path or job.title}"))
            else:
                job.status = "error"
                job.error = err or "yt-dlp failed"
                with self._lock:
                    self._notices.append(("error", f"Download failed: {job.title} — {job.error}"))


class _MiniVisualizer:
    MODES = ("bars", "led", "mirror")

    def __init__(self, width: int, height: int, mode: str = "bars") -> None:
        self.w = width
        self.h = height
        self.mode = mode
        self.active = False
        self.t0 = time.monotonic()

    def resize(self, width: int, height: int) -> None:
        self.w, self.h = width, height

    def set_mode(self, mode: str) -> None:
        if mode in self.MODES:
            self.mode = mode

    def next_mode(self) -> str:
        self.mode = self.MODES[(self.MODES.index(self.mode) + 1) % len(self.MODES)]
        return self.mode

    def set_active(self, active: bool) -> None:
        self.active = active

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def render(self) -> list[str]:
        w = max(40, self.w)
        h = max(4, self.h)
        t = time.monotonic() - self.t0
        ramp = " ▁▂▃▄▅▆▇█"
        n = 8 if self.mode == "bars" else (24 if self.mode == "led" else 16)
        levels = []
        for b in range(n):
            if self.active:
                x = 0.36 + 0.26 * math.sin(t * 2.3 + b * 0.7) + 0.18 * math.sin(t * 1.1 + b * 1.9)
                levels.append(max(0.05, min(1.0, x)))
            else:
                levels.append(0.0)
        if self.mode == "mirror":
            half = [levels[i] for i in range(8)]
            levels = half + half[::-1]
        ramp_vals = [0.125 * i for i in range(1, 9)]
        bw = max(1, (w - (n - 1)) // n)
        out: list[str] = []
        for row in range(h):
            frac_lo = (h - 1 - row) / h
            frac_hi = (h - row) / h
            line = []
            for b in range(n):
                lv = levels[b]
                if lv <= frac_lo:
                    ch = " "
                elif lv >= frac_hi:
                    ch = "█"
                else:
                    idx = max(1, min(8, int(round((lv - frac_lo) / (frac_hi - frac_lo) * 8))))
                    ch = ramp[idx]
                line.append(ch * bw)
            out.append(" ".join(line)[:w].ljust(w))
        return out


def _make_visualizer(w: int, h: int, mode: str = "bars"):
    if _vis_mod is not None:
        return _vis_mod.Visualizer(w, h, mode)
    return _MiniVisualizer(w, h, mode)


def _make_downloader(dest_dir: Path):
    if _dl_mod is not None:
        return _dl_mod.DownloadManager(str(dest_dir))
    return _MiniDownloader(str(dest_dir))


# ---------------------------------------------------------------------------
# Palette — Archstore (github.com/Mayzam-exe/Archstore, src/ui.rs)
# ---------------------------------------------------------------------------
ACCENT = (0x37, 0xF4, 0x99)       # #37f499
AURY = (0xE9, 0xF9, 0x41)         # #e9f941
PURPLE = (0x90, 0x71, 0xF4)       # #9071f4
ORANGE = (0xF0, 0x8D, 0x49)       # #f08d49
CYAN = (0x61, 0xAF, 0xEF)         # #61afef
DANGER = (0xF9, 0x51, 0x5D)       # #f9515d
FAINT = (0x74, 0x77, 0x8C)        # #74778c
DIM = (0x9A, 0x9E, 0xB8)          # #9a9eb8
GREYCHIP = (0x8B, 0x93, 0xA7)     # #8b93a7
SEL = (0x35, 0x39, 0x5E)          # #35395e
STRIPE = (0x21, 0x22, 0x34)       # #212234
PANEL = (0x1A, 0x1B, 0x26)        # #1a1b26
HEADER = (0x26, 0x21, 0x40)       # #262140
FIELD = (0x14, 0x15, 0x1D)        # #14151d
EDGE = (0x4B, 0x46, 0x74)         # #4b4674
EDGE2 = (0x2F, 0x5F, 0x7A)        # #2f5f7a
RULE = (0x3A, 0x3C, 0x52)         # #3a3c52
INK = (0x00, 0x00, 0x00)          # #000000

# Semantic aliases used across the TUI
C_GREEN = ACCENT
C_GREEN_HI = ACCENT
C_YELLOW = AURY
C_RED = DANGER
C_TEXT = (0xFF, 0xFF, 0xFF)       # Color::White — primary text
C_TEXT2 = DIM
C_DIM = DIM
C_DIM2 = FAINT
C_CHIP_BG = GREYCHIP
C_CHIP_FG = INK
C_TAB_ON_BG = ACCENT
C_TAB_ON_FG = INK
C_SEL_BG = SEL
C_VOL_EMPTY = RULE
C_BOX = EDGE

RESET = "\x1b[0m"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _sgr(fg=None, bg=None, bold: bool = False) -> str:
    parts = ["0"]
    if bold:
        parts.append("1")
    if fg:
        parts.append(f"38;2;{fg[0]};{fg[1]};{fg[2]}")
    if bg:
        parts.append(f"48;2;{bg[0]};{bg[1]};{bg[2]}")
    return "\x1b[" + ";".join(parts) + "m"


def paint(s: str, fg=None, bold: bool = False, bg=None) -> str:
    return _sgr(fg, bg, bold) + s + RESET


def chip(key: str, bg=C_CHIP_BG, fg=C_CHIP_FG) -> str:
    return _sgr(fg, bg, True) + " " + key + " " + RESET


def vis_w(s: str) -> int:
    return sum(_cw(c) for c in ANSI_RE.sub("", s))


def _cw(ch: str) -> int:
    o = ord(ch)
    if o < 32 or 0x7F <= o < 0xA0:
        return 0
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def clip(s: str, width: int) -> str:
    """Plain-text clip with ellipsis; visible width <= width."""
    if width <= 0:
        return ""
    if vis_w(s) <= width:
        return s
    out: list[str] = []
    used = 0
    for ch in s:
        w = _cw(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def pad_plain(s: str, width: int) -> str:
    w = vis_w(s)
    if w >= width:
        return clip(s, width)
    return s + " " * (width - w)


def fit(s: str, width: int) -> str:
    """ANSI-aware truncate to width and pad with spaces to exactly width."""
    out: list[str] = []
    used = 0
    i = 0
    n = len(s)
    truncated = False
    while i < n:
        c = s[i]
        if c == "\x1b":
            m = ANSI_RE.match(s, i)
            if m:
                out.append(m.group(0))
                i = m.end()
                continue
        w = _cw(c)
        if used + w > width:
            truncated = True
            break
        out.append(c)
        used += w
        i += 1
    res = "".join(out)
    if truncated:
        res += RESET
    if used < width:
        res += " " * (width - used)
    return res


def fmt_time(sec) -> str:
    try:
        sec = max(0.0, float(sec))
    except (TypeError, ValueError):
        sec = 0.0
    t = int(sec)
    h, m, s = t // 3600, (t % 3600) // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_dur(sec) -> str:
    try:
        sec = max(0.0, float(sec))
    except (TypeError, ValueError):
        return "--:--"
    t = int(sec)
    h, m, s = t // 3600, (t % 3600) // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ---------------------------------------------------------------------------
# Data + YouTube (yt-dlp)
# ---------------------------------------------------------------------------
@dataclass
class Result:
    video_id: str
    title: str
    channel: str = ""
    duration: float | None = None
    url: str = ""
    local: bool = False
    mtime: float = 0.0

    def watch_url(self) -> str:
        return self.url if self.url else f"https://www.youtube.com/watch?v={self.video_id}"


EQ_FREQS = ["70", "180", "320", "600", "1k", "3k", "6k", "12k", "14k", "16k"]
_EQ_CENTERS = [70, 180, 320, 600, 1000, 3000, 6000, 12000, 14000, 16000]
EQ_PRESETS = [
    ("Flat",       [0, 0, 0, 0, 0, 0, 0, 0, 0, 0]),
    ("Bass",       [6, 5, 4, 2, 0, 0, 0, 0, 0, 0]),
    ("Vocal",      [-2, -1, 0, 2, 4, 3, 1, 0, 0, 0]),
    ("Treble",     [0, 0, 0, 0, 0, 1, 3, 4, 5, 5]),
    ("Loudness",   [5, 4, 2, 0, -1, 0, 2, 3, 4, 3]),
    ("Electronic", [6, 5, 2, 0, -1, 1, 2, 4, 5, 4]),
]


def eq_filter(gains: list[int]) -> str:
    parts = [f"equalizer=f={f}:t=q:w=1:g={g}" for f, g in zip(_EQ_CENTERS, gains) if g]
    return ("lavfi=[" + ",".join(parts) + "]") if parts else ""


_URL_RE = re.compile(r"^https?://", re.I)
_BARE_URL_RE = re.compile(r"^(www\.)?(youtube\.com|youtu\.be|music\.youtube\.com)/", re.I)
_YTDLP_FMT = "bestaudio[ext=m4a]/bestaudio/best"


def is_url(s: str) -> bool:
    s = s.strip()
    return bool(_URL_RE.match(s) or _BARE_URL_RE.match(s))


def video_id_from_url(s: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{11})", s)
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------
# Local library — downloaded files in the music dir
# ---------------------------------------------------------------------------
AUDIO_EXTS = {".m4a", ".mp3", ".opus", ".ogg", ".oga", ".flac", ".wav",
              ".aac", ".weba", ".webm", ".mp4"}


def scan_local_files(dest: Path) -> list[Result]:
    """Walk `dest` for playable audio files, newest-name sorted A→Z."""
    dest = Path(dest).expanduser()
    found: list[Result] = []
    try:
        for root, dirs, files in os.walk(dest):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for fname in files:
                if fname.startswith("."):
                    continue
                if os.path.splitext(fname)[1].lower() not in AUDIO_EXTS:
                    continue
                p = Path(root) / fname
                try:
                    st = p.stat()
                except OSError:
                    continue
                if not p.is_file():
                    continue
                # artist fallback: immediate parent folder under dest (e.g. Nullify/Artist/title.m4a)
                artist = ""
                try:
                    if p.parent != dest and p.parent.parent == dest:
                        artist = p.parent.name
                except OSError:
                    artist = ""
                found.append(Result(
                    video_id="local:" + str(p),
                    title=p.stem,
                    channel=artist,
                    duration=None,
                    url=str(p),
                    local=True,
                    mtime=st.st_mtime,
                ))
    except OSError:
        pass
    found.sort(key=lambda r: (r.title.casefold(), r.url))
    return found


def probe_local_meta(path: str, timeout: float = 6.0) -> dict:
    """ffprobe duration + title/artist tags. Returns {} when unavailable."""
    cmd = ["ffprobe", "-v", "error", "-show_entries",
           "format=duration:format_tags=title,artist", "-of", "json", path]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, text=True)
    except (FileNotFoundError, OSError):
        return {}
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            p.kill()
            p.communicate()
        except Exception:
            pass
        return {}
    if p.returncode != 0:
        return {}
    try:
        j = json.loads(out)
    except Exception:
        return {}
    fmt = j.get("format") or {}
    tags = fmt.get("tags") or {}
    dur = fmt.get("duration")
    try:
        dur = float(dur) if dur is not None else None
    except (TypeError, ValueError):
        dur = None
    def clean_tag(v) -> str:
        s = str(v or "").strip()
        return "" if s.lower() in ("none", "null") else s

    return {
        "duration": dur,
        "title": clean_tag(tags.get("title")),
        "artist": clean_tag(tags.get("artist")),
    }



def search_youtube(query: str, limit: int = 20, proc_holder: dict | None = None) -> tuple[list[Result], str | None]:
    cmd = ["yt-dlp", "--flat-playlist", "--dump-single-json", "--no-warnings", f"ytsearch{limit}:{query}"]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL, text=True)
    except FileNotFoundError:
        return [], "yt-dlp not found on PATH"
    if proc_holder is not None:
        proc_holder["p"] = p
    try:
        out, err = p.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate()
        return [], "search timed out"
    finally:
        if proc_holder is not None and proc_holder.get("p") is p:
            proc_holder["p"] = None
    if p.returncode != 0 and not (out or "").strip():
        lines = [ln for ln in (err or "").strip().splitlines() if ln.strip()]
        return [], (lines[-1] if lines else "yt-dlp search failed")[:140]
    try:
        data = json.loads(out)
    except Exception:
        return [], "could not parse yt-dlp output"
    results: list[Result] = []
    for e in data.get("entries") or []:
        if not isinstance(e, dict):
            continue
        vid = str(e.get("id") or "")
        if not vid:
            continue
        dur = e.get("duration")
        try:
            dur = float(dur) if dur is not None else None
        except (TypeError, ValueError):
            dur = None
        results.append(Result(
            video_id=vid,
            title=(e.get("title") or "(untitled)"),
            channel=(e.get("channel") or e.get("uploader") or ""),
            duration=dur,
        ))
    if not results:
        return [], f"no results for \"{query}\""
    return results, None


_STREAM_PREFLIGHT_TIMEOUT = 5.0
_STREAM_PREFLIGHT_INTERVAL = 0.25
_DEFAULT_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def stream_preflight(url: str, headers: dict | None = None,
                     timeout: float = _STREAM_PREFLIGHT_TIMEOUT,
                     cancel_check=None) -> bool:
    """Poll the resolved googlevideo URL with Range: bytes=0-0 until it stops
    answering 403. Freshly resolved URLs are not immediately fetchable by
    mpv/curl (~0.5-1.5s readiness delay on the edge), so waiting here avoids
    the instant end-file error + skip cascade."""
    hdrs: dict[str, str] = {}
    for k, v in (headers or {}).items():
        ks = str(k).strip()
        if not ks or ks.lower() in ("range", "content-length"):
            continue
        vs = str(v).replace("\r", " ").replace("\n", " ").strip()
        if vs:
            hdrs[ks] = vs
    if not any(k.lower() == "user-agent" for k in hdrs):
        hdrs["User-Agent"] = _DEFAULT_UA
    hdrs["Range"] = "bytes=0-0"
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if cancel_check is not None and cancel_check():
            return False
        try:
            req = urllib.request.Request(url, headers=hdrs, method="GET")
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                if resp.status in (200, 206):
                    return True
        except urllib.error.HTTPError:
            pass
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(_STREAM_PREFLIGHT_INTERVAL)


def resolve_stream(url: str, proc_holder: dict | None = None,
                   cancel_check=None) -> tuple[dict | None, str | None]:
    cmd = ["yt-dlp", "-j", "--no-warnings", "--no-playlist", "-f", _YTDLP_FMT, url]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL, text=True)
    except FileNotFoundError:
        return None, "yt-dlp not found on PATH"
    if proc_holder is not None:
        proc_holder["p"] = p
    try:
        out, err = p.communicate(timeout=75)
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate()
        return None, "resolve timed out"
    finally:
        if proc_holder is not None and proc_holder.get("p") is p:
            proc_holder["p"] = None
    if p.returncode != 0:
        lines = [ln for ln in (err or "").strip().splitlines() if ln.strip()]
        return None, (lines[-1] if lines else "yt-dlp resolve failed")[:160]
    try:
        j = json.loads(out)
    except Exception:
        return None, "could not parse yt-dlp output"
    stream = j.get("url")
    if not stream:
        return None, "no audio stream found"
    headers = j.get("http_headers") or {}
    if cancel_check is not None and cancel_check():
        return None, "cancelled"
    # wait until the edge serves the stream (403 -> 206 readiness window)
    stream_preflight(stream, headers, cancel_check=cancel_check)
    if cancel_check is not None and cancel_check():
        return None, "cancelled"
    return {
        "url": stream,
        "headers": headers,
        "title": j.get("title") or "",
        "duration": j.get("duration"),
        "uploader": j.get("uploader") or j.get("channel") or "",
    }, None


def cli_download(target: str, dest_dir: Path) -> int:
    dest = dest_dir.expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    target = target.strip()
    if is_url(target):
        url = target if target.startswith("http") else "https://" + target
    elif re.fullmatch(r"[A-Za-z0-9_-]{11}", target):
        url = f"https://www.youtube.com/watch?v={target}"
    else:
        print(f"Searching YouTube for \"{target}\"…", flush=True)
        results, err = search_youtube(target, limit=5)
        if err or not results:
            print(f"nullify: search failed: {err or 'no results'}", file=sys.stderr)
            return 1
        top = results[0]
        url = top.watch_url()
        print(f"→ {top.title}" + (f"  ({top.channel})" if top.channel else ""), flush=True)
    cmd = ["yt-dlp", "-f", _YTDLP_FMT, "--no-playlist", "--embed-metadata", "--newline", "--progress",
           "--trim-filenames", "120", "--print", "after_move:filepath",
           "-o", str(dest / "%(title)s.%(ext)s"), url]
    print(f"Saving to {dest}", flush=True)
    return 0 if subprocess.call(cmd) == 0 else 1


# ---------------------------------------------------------------------------
# mpv — one persistent idle process driven over JSON IPC
# ---------------------------------------------------------------------------
class Mpv:
    def __init__(self, events: queue.Queue) -> None:
        self.events = events
        self.lock = threading.Lock()
        self.props: dict[str, object] = {"time-pos": 0.0, "duration": None, "pause": False, "volume": 100.0}
        self.tmpdir = tempfile.mkdtemp(prefix="nullify-")
        self.sock_path = os.path.join(self.tmpdir, "mpv.sock")
        self.proc: subprocess.Popen | None = None
        self.sock: socket.socket | None = None
        self.rfile = None
        self._reader: threading.Thread | None = None
        self.closed = False
        self._req_seq = 0
        self._load_req_id = 0
        self._entry_id: int | None = None
        self._start()

    def _start(self) -> None:
        cmd = [
            "mpv", "--no-config", "--no-video", "--force-window=no", "--audio-display=no",
            "--really-quiet", "--term-osd=no", "--term-status-msg=", "--osd-level=0",
            "--keep-open=no", "--idle=yes", "--ytdl=no",
            "--input-ipc-server=" + self.sock_path,
            "--volume=100", "--volume-max=130", "--audio-client-name=nullify",
        ]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if os.path.exists(self.sock_path):
                break
            if self.proc.poll() is not None:
                raise RuntimeError("mpv exited early")
            time.sleep(0.05)
        else:
            raise RuntimeError("mpv IPC socket did not appear")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self.sock_path)
        self.sock = s
        self.rfile = s.makefile("rb")
        self._reader = threading.Thread(target=self._read_loop, name="nullify-mpv", daemon=True)
        self._reader.start()
        for idx, name in enumerate(("time-pos", "duration", "pause", "volume"), 1):
            self.send(["observe_property", idx, name])

    def _read_loop(self) -> None:
        try:
            for raw in self.rfile:
                try:
                    obj = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    continue
                ev = obj.get("event")
                if ev == "property-change":
                    name = obj.get("name")
                    if name in ("time-pos", "duration", "pause", "volume"):
                        data = obj.get("data")
                        with self.lock:
                            self.props[name] = data
                        self.events.put(("prop", name, data))
                elif ev == "end-file":
                    eid = obj.get("playlist_entry_id")
                    with self.lock:
                        cur = self._entry_id
                    if cur is not None and eid is not None and eid != cur:
                        continue
                    self.events.put(("end", obj.get("reason") or "", bool(obj.get("file_error"))))
                elif ev == "start-file":
                    eid = obj.get("playlist_entry_id")
                    with self.lock:
                        cur = self._entry_id
                    if cur is not None and eid is not None and eid != cur:
                        continue
                    self.events.put(("start",))
                elif ev is None:
                    rid = obj.get("request_id")
                    data = obj.get("data")
                    if rid is not None and isinstance(data, dict) and "playlist_entry_id" in data:
                        with self.lock:
                            if rid == self._load_req_id:
                                self._entry_id = data.get("playlist_entry_id")
        except Exception:
            pass

    def send(self, command: list, request_id: int | None = None) -> None:
        if self.closed:
            return
        try:
            msg: dict = {"command": command}
            if request_id is not None:
                msg["request_id"] = request_id
            data = (json.dumps(msg) + "\n").encode()
        except (TypeError, ValueError):
            return
        with self.lock:
            try:
                if self.sock:
                    self.sock.sendall(data)
            except OSError:
                pass

    def load(self, url: str, headers: dict | None = None, af: str = "") -> None:
        hdr = headers or {}
        ua = str(hdr.get("User-Agent") or _DEFAULT_UA)
        fields: list[str] = []
        for k, v in hdr.items():
            if str(k).lower() == "user-agent":
                continue
            vs = str(v).replace("\r", " ").replace("\n", " ").strip()
            if vs:
                fields.append(f"{k}: {vs}")
        with self.lock:
            self._req_seq += 1
            rid = self._req_seq
            self._load_req_id = rid
            self._entry_id = None
        # http-header-fields is a string-list property: pass an array so header
        # values containing commas (Accept, Accept-Language) survive intact
        self.send(["set_property", "user-agent", ua])
        self.send(["set_property", "http-header-fields", fields])
        self.send(["set_property", "af", af or ""])
        self.send(["set_property", "pause", False])
        self.send(["loadfile", url, "replace"], request_id=rid)

    def load_local(self, path: str, af: str = "") -> None:
        # local files take no UA/header props; clear any left over from a stream
        with self.lock:
            self._req_seq += 1
            rid = self._req_seq
            self._load_req_id = rid
            self._entry_id = None
        self.send(["set_property", "http-header-fields", []])
        self.send(["set_property", "af", af or ""])
        self.send(["set_property", "pause", False])
        self.send(["loadfile", path, "replace"], request_id=rid)

    def cycle_pause(self) -> None:
        self.send(["cycle", "pause"])

    def seek_abs(self, pos: float) -> None:
        self.send(["seek", float(max(0.0, pos)), "absolute"])

    def set_volume(self, v: float) -> None:
        self.send(["set_property", "volume", float(max(0.0, min(130.0, v)))])

    def stop(self) -> None:
        self.send(["stop"])

    def set_af(self, filt: str) -> None:
        self.send(["set_property", "af", filt or ""])

    def quit(self) -> None:
        if self.closed:
            return
        self.closed = True
        with self.lock:
            try:
                if self.sock:
                    self.sock.sendall((json.dumps({"command": ["quit"]}) + "\n").encode())
            except OSError:
                pass
            try:
                if self.sock:
                    self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for obj in (self.rfile, self.sock):
            try:
                if obj:
                    obj.close()
            except Exception:
                pass
        if self.proc is not None:
            try:
                self.proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    try:
                        self.proc.wait(timeout=0.5)
                    except Exception:
                        pass
        try:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Key parsing
# ---------------------------------------------------------------------------
_KEYMAP = {
    b"\x1b[A": "up", b"\x1b[B": "down", b"\x1b[C": "right", b"\x1b[D": "left",
    b"\x1bOA": "up", b"\x1bOB": "down", b"\x1bOC": "right", b"\x1bOD": "left",
    b"\x1b[H": "home", b"\x1b[F": "end", b"\x1b[1~": "home", b"\x1b[4~": "end",
    b"\x1b[5~": "pgup", b"\x1b[6~": "pgdn", b"\x1b[Z": "shift-tab", b"\x1b[3~": "delete",
}
_KEY_SEQS = sorted(_KEYMAP, key=len, reverse=True)
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
class App:
    def __init__(self, initial_query: str = "", dest_dir: Path | None = None) -> None:
        self.width = 0
        self.height = 0
        self.msgq: queue.Queue = queue.Queue()

        self.query = ""
        self.results: list[Result] = []
        self.selected = 0
        self.scroll_top = 0
        self.searching = False
        self.search_gen = 0
        self.search_started = 0.0
        self.search_error: str | None = None
        self._search_proc: dict = {"p": None}

        self.input_active = False
        self.input_buf = ""

        self.now: Result | None = None
        self.resolve_gen = 0
        self.resolving = False
        self.loaded = False
        self.paused = False
        self.state = "idle"          # idle | resolving | playing | paused | stopped | error
        self.volume = 100.0
        self.time_pos = 0.0
        self.duration: float | None = None
        self.eq_idx = 0
        self.play_retries = 0
        self.max_play_retries = 2
        self.consecutive_errors = 0
        self.fullscreen_vis = False
        self.overlay: str | None = None  # None | "help" | "info"

        # local library view
        self.view = "search"          # search | library
        self.search_results: list[Result] = []
        self.search_selected = 0
        self.search_scroll = 0
        self.library: list[Result] = []
        self.lib_selected = 0
        self.lib_scroll = 0
        self.lib_gen = 0
        self.lib_scanning = False

        self.status_msg = ""
        self.status_kind = "info"
        self.status_until = 0.0

        self.dest_dir = Path(dest_dir).expanduser() if dest_dir else MUSIC_DIR
        self.dl = None
        self.vis = None
        self.mpv: Mpv | None = None
        self.running = True
        self.prev_lines: list[str] = []
        self._vis_dims = (0, 0)
        self._vis_started = False
        self._results_area_rows = 1
        self._resolve_holder: dict = {"p": None, "cancelled": False}
        self._self_stop = False
        self._inbuf = b""
        self._esc_deadline = 0.0
        self._old_termios = None
        self.initial_query = initial_query

    # -- lifecycle -----------------------------------------------------------
    def run(self) -> int:
        self._enter_terminal()
        try:
            self._init_services()
            if self.initial_query:
                self.query = self.initial_query
                self.start_search(self.initial_query)
            self._loop()
        finally:
            self._shutdown()
        return 0

    def _enter_terminal(self) -> None:
        fd = sys.stdin.fileno()
        self._old_termios = termios.tcgetattr(fd)
        tty.setraw(fd)
        os.write(sys.stdout.fileno(), b"\x1b[?1049h\x1b[?7l\x1b[?25l\x1b[2J\x1b[H")

    def _init_services(self) -> None:
        size = shutil.get_terminal_size((120, 36))
        self.width, self.height = size.columns, size.lines
        self.dl = _make_downloader(self.dest_dir)
        self.refresh_library()
        _, vis_h, _ = self._layout_dims(self.width, self.height)
        self.vis = _make_visualizer(self.width, max(2, vis_h), "bars")
        self._vis_dims = (self.width, max(2, vis_h))
        try:
            self.mpv = Mpv(self.msgq)
        except Exception as exc:
            self.mpv = None
            self._set_status(f"mpv failed to start: {exc}", "error", 10)

    def _shutdown(self) -> None:
        self.running = False
        for fn in (self._kill_resolve, self._kill_search):
            try:
                fn()
            except Exception:
                pass
        try:
            if self.vis is not None:
                self.vis.stop()
        except Exception:
            pass
        try:
            if self.mpv is not None:
                self.mpv.quit()
        except Exception:
            pass
        try:
            if self.dl is not None:
                self.dl.shutdown()
        except Exception:
            pass
        try:
            os.write(sys.stdout.fileno(), b"\x1b[0m\x1b[?7h\x1b[?25h\x1b[?1049l")
        except OSError:
            pass
        if self._old_termios is not None:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old_termios)
            except Exception:
                pass

    def _set_status(self, text: str, kind: str = "info", ttl: float = 3.0) -> None:
        self.status_msg = text
        self.status_kind = kind
        self.status_until = time.monotonic() + ttl

    # -- worker cancellation -------------------------------------------------
    def _kill_search(self) -> None:
        p = self._search_proc.get("p")
        self._search_proc["p"] = None
        if p is not None:
            try:
                p.terminate()
            except Exception:
                pass

    def _kill_resolve(self) -> None:
        holder = self._resolve_holder
        holder["cancelled"] = True
        p = holder.get("p")
        holder["p"] = None
        if p is not None:
            try:
                p.terminate()
            except Exception:
                pass

    # -- local library -------------------------------------------------------
    def refresh_library(self) -> None:
        self.lib_gen += 1
        gen = self.lib_gen
        self.lib_scanning = True

        def work() -> None:
            tracks = scan_local_files(self.dest_dir)
            self.msgq.put(("lib", gen, tracks))

        threading.Thread(target=work, name="nullify-lib", daemon=True).start()

    def _enrich_library(self, gen: int, tracks: list[Result]) -> None:
        def work() -> None:
            for tr in tracks:
                if gen != self.lib_gen or not self.running:
                    return
                meta = probe_local_meta(tr.url)
                if gen != self.lib_gen:
                    return
                if not meta:
                    continue
                title = str(meta.get("title") or "").strip()
                artist = str(meta.get("artist") or "").strip()
                if title:
                    tr.title = title
                if artist:
                    tr.channel = artist
                dur = meta.get("duration")
                if dur:
                    try:
                        tr.duration = float(dur)
                    except (TypeError, ValueError):
                        pass

        threading.Thread(target=work, name="nullify-libmeta", daemon=True).start()

    def _set_view(self, view: str) -> None:
        if view == self.view:
            return
        if self.view == "search":
            self.search_results = self.results
            self.search_selected = self.selected
            self.search_scroll = self.scroll_top
        else:
            self.library = self.results
            self.lib_selected = self.selected
            self.lib_scroll = self.scroll_top
        self.view = view
        if view == "library":
            self.results = self.library
            self.selected = self.lib_selected
            self.scroll_top = self.lib_scroll
            self.refresh_library()
        else:
            self.results = self.search_results
            self.selected = self.search_selected
            self.scroll_top = self.search_scroll
        self.prev_lines = []

    # -- search --------------------------------------------------------------
    def start_search(self, query: str) -> None:
        q = query.strip()
        if not q:
            return
        if self.view != "search":
            self._set_view("search")
        self.query = q
        self.search_gen += 1
        gen = self.search_gen
        self.searching = True
        self.search_error = None
        self.search_started = time.monotonic()
        self._kill_search()
        self.results = []
        self.selected = 0
        self.scroll_top = 0
        if is_url(q):
            url = q if q.lower().startswith("http") else "https://" + q
            vid = video_id_from_url(url) or url
            res = Result(video_id=vid, title=url, channel="YouTube URL", duration=None, url=url)
            self.results = [res]
            self.searching = False
            self._set_status("URL added — press Enter to play or d to download", "ok", 5)
            return
        holder = self._search_proc
        holder["p"] = None

        def work() -> None:
            results, err = search_youtube(q, limit=20, proc_holder=holder)
            self.msgq.put(("search", gen, results, err, q))

        threading.Thread(target=work, name="nullify-search", daemon=True).start()

    # -- playback ------------------------------------------------------------
    def _selected_result(self) -> Result | None:
        if 0 <= self.selected < len(self.results):
            return self.results[self.selected]
        return None

    def _ensure_selected_visible(self) -> None:
        rows = max(1, self._results_area_rows)
        if self.selected < self.scroll_top:
            self.scroll_top = self.selected
        elif self.selected >= self.scroll_top + rows:
            self.scroll_top = self.selected - rows + 1
        self.scroll_top = max(0, min(self.scroll_top, max(0, len(self.results) - rows)))

    def _move_selection(self, delta: int) -> None:
        if not self.results:
            return
        self.selected = max(0, min(len(self.results) - 1, self.selected + delta))
        self._ensure_selected_visible()

    def play_result(self, res: Result, auto: bool = False, retry: bool = False,
                    delay: float = 0.0) -> None:
        if self.mpv is None:
            self._set_status("mpv is not available", "error", 5)
            return
        if retry:
            self.play_retries += 1
        else:
            self.play_retries = 0
            if not auto:
                self.consecutive_errors = 0
        if res.local:
            self._play_local(res, auto=auto)
            return
        self._kill_resolve()
        self.now = res
        self.resolve_gen += 1
        gen = self.resolve_gen
        self.resolving = True
        self.loaded = False
        self.state = "resolving"
        self.paused = False
        self.time_pos = 0.0
        self.duration = res.duration
        if retry:
            self._set_status(
                f"Reconnecting: {res.title} ({self.play_retries}/{self.max_play_retries})…",
                "info", 4)
        else:
            self._set_status(("Up next: " if auto else "Playing: ") + res.title, "info", 3)
        holder = {"p": None, "cancelled": False}
        self._resolve_holder = holder
        url = res.watch_url()

        def cancelled() -> bool:
            return bool(holder.get("cancelled"))

        def work() -> None:
            if delay > 0:
                end = time.monotonic() + delay
                while time.monotonic() < end and not cancelled():
                    time.sleep(0.05)
            if cancelled():
                self.msgq.put(("resolve", gen, None, "cancelled", res))
                return
            info, err = resolve_stream(url, proc_holder=holder, cancel_check=cancelled)
            self.msgq.put(("resolve", gen, info, err, res))

        threading.Thread(target=work, name="nullify-resolve", daemon=True).start()

    def _play_local(self, res: Result, auto: bool = False) -> None:
        """Play a downloaded file straight through mpv — no yt-dlp resolve."""
        if self.mpv is None:
            return
        self._kill_resolve()
        self.resolve_gen += 1
        self.now = res
        self.resolving = False
        self.loaded = True
        self.paused = False
        self.state = "playing"
        self.time_pos = 0.0
        self.duration = res.duration
        _, gains = EQ_PRESETS[self.eq_idx]
        try:
            self.mpv.load_local(res.url, af=eq_filter(gains))
        except Exception as exc:
            self.state = "error"
            self.loaded = False
            self._set_status(f"Play failed: {exc}", "error", 6)
            return
        self._set_status(("Up next: " if auto else "Playing: ") + res.title, "info", 3)

    def _on_end_file(self, reason: str, file_error: bool) -> None:
        if not self.loaded:
            return
        if reason == "eof":
            self.loaded = False
            self.play_retries = 0
            self._advance(auto=True)
        elif reason == "error":
            self.loaded = False
            if (self.now is not None and not self.now.local
                    and self.play_retries < self.max_play_retries):
                n = self.play_retries + 1
                self._set_status(
                    f"Stream error — reconnecting ({n}/{self.max_play_retries})…",
                    "info", 4)
                self.play_result(self.now, auto=False, retry=True, delay=0.35)
                return
            self.state = "error"
            self.consecutive_errors += 1
            if self.consecutive_errors >= 3:
                self._set_status("Playback error — stopping after repeated failures", "error", 6)
                return
            self._set_status("Playback error — skipping", "error", 5)
            self._advance(auto=True)

    def _advance(self, auto: bool = False) -> None:
        if not self.results:
            self.state = "stopped"
            return
        cur_idx = None
        if self.now is not None:
            for i, r in enumerate(self.results):
                if r is self.now or r.video_id == self.now.video_id:
                    cur_idx = i
                    break
        nxt = (cur_idx + 1) if cur_idx is not None else (self.selected if 0 <= self.selected < len(self.results) else 0)
        if nxt >= len(self.results):
            self.state = "stopped"
            self.loaded = False
            if self.duration:
                self.time_pos = self.duration
            if auto:
                self._set_status("Queue finished", "info", 3)
            return
        self.selected = nxt
        self._ensure_selected_visible()
        self.play_result(self.results[nxt], auto=auto)

    def _toggle_pause(self) -> None:
        if self.mpv is None or not self.loaded or self.state not in ("playing", "paused"):
            return
        self.paused = not self.paused
        self.state = "paused" if self.paused else "playing"
        self.mpv.cycle_pause()
        self._set_status("Paused" if self.paused else "Resumed", "info", 1.2)

    def _seek(self, delta: float) -> None:
        if self.mpv is None or not self.loaded or self.state not in ("playing", "paused"):
            return
        new = self.time_pos + delta
        dur = self.duration or 0.0
        if dur > 0:
            new = max(0.0, min(dur - 0.5, new))
        else:
            new = max(0.0, new)
        self.time_pos = new
        self.mpv.seek_abs(new)
        self._set_status(f"Seek {fmt_time(new)} / {fmt_time(dur) if dur else '--:--'}", "info", 1.2)

    def _nudge_volume(self, delta: float) -> None:
        v = max(0.0, min(130.0, self.volume + delta))
        self.volume = v
        if self.mpv is not None:
            self.mpv.set_volume(v)
        self._set_status(f"Volume {v:.0f}%", "info", 1.2)

    def _stop_playback(self) -> None:
        if self.mpv is None:
            return
        self._kill_resolve()
        self.resolve_gen += 1
        self.resolving = False
        self.loaded = False
        self.paused = False
        self.play_retries = 0
        self.consecutive_errors = 0
        self.state = "stopped"
        self.time_pos = 0.0
        self.mpv.stop()
        self._set_status("Stopped", "info", 1.5)

    def _apply_eq(self) -> None:
        name, gains = EQ_PRESETS[self.eq_idx]
        if self.mpv is not None:
            self.mpv.set_af(eq_filter(gains))
        self._set_status(f"EQ: {name}", "ok", 2.0)

    def _cycle_vis(self) -> None:
        if self.vis is None:
            return
        try:
            mode = self.vis.next_mode()
        except Exception:
            return
        self._set_status(f"Visualizer: {mode}", "ok", 2.0)

    def _download_selected(self) -> None:
        res = self._selected_result()
        if res is None:
            self._set_status("Nothing selected to download", "info", 3)
            return
        if res.local:
            self._set_status("Already in your local library", "info", 3)
            return
        if self.dl is None:
            self._set_status("Download manager unavailable", "error", 4)
            return
        prior = None
        try:
            prior = self.dl.status(res.video_id)
        except Exception:
            prior = None
        try:
            self.dl.enqueue(res.video_id, res.title)
        except Exception as exc:
            self._set_status(f"Download failed to start: {exc}", "error", 5)
            return
        if prior is not None and getattr(prior, "status", "") in ("queued", "downloading", "done"):
            return
        self._set_status(f"Queued download: {res.title}", "ok", 4)

    # -- message pump --------------------------------------------------------
    def _pump(self) -> None:
        while True:
            try:
                msg = self.msgq.get_nowait()
            except queue.Empty:
                break
            kind = msg[0]
            if kind == "search":
                _, gen, results, err, query = msg
                if gen != self.search_gen:
                    continue
                self.searching = False
                if err:
                    self.search_error = err
                    if self.view == "search":
                        self.results = []
                    else:
                        self.search_results = []
                    self._set_status(f"Search failed: {err}", "error", 6)
                else:
                    self.search_error = None
                    if self.view == "search":
                        self.results = results
                        self.selected = 0
                        self.scroll_top = 0
                    else:
                        self.search_results = results
                        self.search_selected = 0
                        self.search_scroll = 0
                    self._set_status(f"Found {len(results)} result{'s' if len(results) != 1 else ''}", "ok", 3)
            elif kind == "lib":
                _, gen, tracks = msg
                if gen != self.lib_gen:
                    continue
                self.lib_scanning = False
                prev = self._selected_result() if self.view == "library" else None
                self.library = tracks
                if self.view == "library":
                    self.results = self.library
                    keep = 0
                    if prev is not None and getattr(prev, "local", False):
                        for i, t in enumerate(tracks):
                            if t.url == prev.url:
                                keep = i
                                break
                    self.selected = min(keep, max(0, len(tracks) - 1))
                    self._ensure_selected_visible()
                    self.lib_selected = self.selected
                    self.lib_scroll = self.scroll_top
                n = len(tracks)
                self._set_status(f"Library: {n} track{'s' if n != 1 else ''}", "ok", 3)
                if tracks:
                    self._enrich_library(gen, tracks)
            elif kind == "resolve":
                _, gen, info, err, res = msg
                if gen != self.resolve_gen:
                    continue
                if err == "cancelled":
                    continue
                self.resolving = False
                if err or not info:
                    self.state = "error"
                    self.loaded = False
                    if (not res.local
                            and self.play_retries < self.max_play_retries):
                        n = self.play_retries + 1
                        self._set_status(
                            f"Resolve failed — retrying ({n}/{self.max_play_retries})…",
                            "info", 4)
                        self.play_result(res, auto=False, retry=True, delay=0.5)
                        continue
                    self.consecutive_errors += 1
                    self._set_status(f"Play failed: {err or 'resolve error'}", "error", 7)
                    continue
                if self.now is res:
                    if info.get("title") and (is_url(self.now.title) or not self.now.title):
                        self.now.title = info["title"]
                    if info.get("uploader") and not self.now.channel:
                        self.now.channel = info["uploader"]
                    if info.get("duration") and not self.now.duration:
                        try:
                            self.now.duration = float(info["duration"])
                        except (TypeError, ValueError):
                            pass
                if self.mpv is None:
                    self.state = "error"
                    continue
                _, gains = EQ_PRESETS[self.eq_idx]
                self.mpv.load(info["url"], info.get("headers") or {}, af=eq_filter(gains))
                self.loaded = True
                self.paused = False
                self.time_pos = 0.0
                self.duration = self.now.duration if self.now is res else info.get("duration")
                self.state = "playing"
            elif kind == "prop":
                _, name, data = msg
                if name == "time-pos":
                    if data is not None:
                        try:
                            self.time_pos = float(data)
                            if self.time_pos > 0.2 and self.loaded:
                                self.play_retries = 0
                                self.consecutive_errors = 0
                        except (TypeError, ValueError):
                            pass
                elif name == "duration":
                    if data is not None:
                        try:
                            self.duration = float(data)
                        except (TypeError, ValueError):
                            pass
                elif name == "pause":
                    if data is not None:
                        self.paused = bool(data)
                        if self.loaded and self.state in ("playing", "paused"):
                            self.state = "paused" if self.paused else "playing"
                elif name == "volume":
                    if data is not None:
                        try:
                            self.volume = float(data)
                        except (TypeError, ValueError):
                            pass
            elif kind == "end":
                _, reason, file_error = msg
                self._on_end_file(reason, file_error)

    def _poll_downloads(self) -> None:
        if self.dl is None:
            return
        try:
            notices = self.dl.pop_notices()
        except Exception:
            notices = []
        for kind, text in notices:
            if kind == "done":
                self._set_status(text, "ok", 6.0)
                self.refresh_library()
            else:
                self._set_status(text, "error", 8.0)

    # -- input ---------------------------------------------------------------
    def _open_input(self) -> None:
        self.input_active = True
        self.input_buf = self.query

    def _handle_input_key(self, key: str) -> None:
        if key == "esc":
            self.input_active = False
            self.input_buf = ""
            return
        if key == "enter":
            q = self.input_buf.strip()
            self.input_active = False
            if q:
                self.start_search(q)
            return
        if key == "backspace":
            self.input_buf = self.input_buf[:-1]
            return
        if key == "ctrl-u":
            self.input_buf = ""
            return
        if key == "ctrl-w":
            self.input_buf = re.sub(r"\S*\s*$", "", self.input_buf)
            return
        if key == "delete":
            return
        if len(key) == 1 and key >= " ":
            if len(self.input_buf) < 240:
                self.input_buf += key

    def _handle_key(self, key: str) -> None:
        if key == "ctrl-c":
            self.running = False
            return
        if key == "ctrl-l":
            self.prev_lines = []
            return
        if self.overlay:
            if key == "ctrl-k":
                self.overlay = None
                self._set_view("library" if self.view == "search" else "search")
            elif key in ("esc", "q", "?", "enter", "i"):
                self.overlay = None
            return
        if self.input_active:
            self._handle_input_key(key)
            return
        if key == "q":
            self.running = False
            return
        if key in ("/", "ctrl-f"):
            self._open_input()
            return
        if key == "?":
            self.overlay = "help"
            return
        if key == "i":
            self.overlay = "info"
            return
        if key == "up":
            self._move_selection(-1)
            return
        if key == "down":
            self._move_selection(1)
            return
        if key == "pgup":
            self._move_selection(-max(1, self._results_area_rows - 1))
            return
        if key == "pgdn":
            self._move_selection(max(1, self._results_area_rows - 1))
            return
        if key == "home":
            if self.results:
                self.selected = 0
                self._ensure_selected_visible()
            return
        if key == "end":
            if self.results:
                self.selected = len(self.results) - 1
                self._ensure_selected_visible()
            return
        if key == "enter":
            res = self._selected_result()
            if res is not None:
                self.play_result(res)
            elif not self.results and not self.searching and self.view == "search":
                self._open_input()
            return
        if key == "d":
            self._download_selected()
            return
        if key == "l" or key == "ctrl-k":
            self._set_view("library" if self.view == "search" else "search")
            return
        if key == "r":
            if self.view == "library":
                self.refresh_library()
                self._set_status("Rescanning library…", "info", 2)
            return
        if key == " ":
            self._toggle_pause()
            return
        if key == "left":
            self._seek(-5.0)
            return
        if key == "right":
            self._seek(5.0)
            return
        if key in ("+", "="):
            self._nudge_volume(5.0)
            return
        if key in ("-", "_"):
            self._nudge_volume(-5.0)
            return
        if key == "s":
            self._stop_playback()
            return
        if key == "v":
            self._cycle_vis()
            return
        if key == "f":
            self.fullscreen_vis = not self.fullscreen_vis
            self.prev_lines = []
            return
        if key == "e":
            self.eq_idx = (self.eq_idx + 1) % len(EQ_PRESETS)
            self._apply_eq()
            return
        if key == "esc":
            if self.fullscreen_vis:
                self.fullscreen_vis = False
                self.prev_lines = []
            return

    # -- terminal input ------------------------------------------------------
    def _parse_keys(self) -> list[str]:
        keys: list[str] = []
        while self._inbuf:
            b = self._inbuf
            if b[0] == 0x1B:
                matched = False
                for seq in _KEY_SEQS:
                    if b.startswith(seq):
                        keys.append(_KEYMAP[seq])
                        self._inbuf = b[len(seq):]
                        self._esc_deadline = 0.0
                        matched = True
                        break
                if matched:
                    continue
                if any(seq.startswith(b) for seq in _KEY_SEQS):
                    now = time.monotonic()
                    if self._esc_deadline == 0.0:
                        self._esc_deadline = now + 0.05
                    if now < self._esc_deadline:
                        break
                    keys.append("esc")
                    self._inbuf = b[1:]
                    self._esc_deadline = 0.0
                    continue
                keys.append("esc")
                self._inbuf = b[1:]
                self._esc_deadline = 0.0
                continue
            c = b[0]
            if c == 0x03:
                keys.append("ctrl-c"); self._inbuf = b[1:]; continue
            if c == 0x06:
                keys.append("ctrl-f"); self._inbuf = b[1:]; continue
            if c == 0x0B:
                keys.append("ctrl-k"); self._inbuf = b[1:]; continue
            if c == 0x09:
                keys.append("tab"); self._inbuf = b[1:]; continue
            if c in (0x0D, 0x0A):
                keys.append("enter"); self._inbuf = b[1:]; continue
            if c in (0x7F, 0x08):
                keys.append("backspace"); self._inbuf = b[1:]; continue
            if c == 0x15:
                keys.append("ctrl-u"); self._inbuf = b[1:]; continue
            if c == 0x17:
                keys.append("ctrl-w"); self._inbuf = b[1:]; continue
            if c == 0x0C:
                keys.append("ctrl-l"); self._inbuf = b[1:]; continue
            if c == 0x01:
                keys.append("home"); self._inbuf = b[1:]; continue
            if c == 0x05:
                keys.append("end"); self._inbuf = b[1:]; continue
            if c < 0x20:
                self._inbuf = b[1:]; continue
            n = 1
            if c & 0xE0 == 0xC0:
                n = 2
            elif c & 0xF0 == 0xE0:
                n = 3
            elif c & 0xF8 == 0xF0:
                n = 4
            chunk = b[:n]
            if len(chunk) < n:
                break
            try:
                ch = chunk.decode("utf-8")
            except UnicodeDecodeError:
                self._inbuf = b[1:]
                continue
            keys.append(ch)
            self._inbuf = b[n:]
        return keys

    def _drain_input(self, wait: float) -> list[str]:
        fd = sys.stdin.fileno()
        try:
            r, _, _ = select.select([fd], [], [], max(0.0, wait))
        except (OSError, ValueError):
            return []
        if r:
            try:
                data = os.read(fd, 4096)
            except OSError:
                data = b""
            if not data:
                self.running = False
                return []
            self._inbuf += data
        return self._parse_keys()

    def _sync_vis(self) -> None:
        if self.vis is None:
            return
        active = bool(self.loaded and self.state == "playing" and not self.paused)
        if active and not self._vis_started:
            try:
                self.vis.start()
                self._vis_started = True
            except Exception:
                pass
        try:
            self.vis.set_active(active)
        except Exception:
            pass

    # -- main loop -----------------------------------------------------------
    def _loop(self) -> None:
        frame = 1.0 / 30.0
        while self.running:
            size = shutil.get_terminal_size((120, 36))
            if (size.columns, size.lines) != (self.width, self.height):
                self.width, self.height = size.columns, size.lines
                self.prev_lines = []
            self._pump()
            self._poll_downloads()
            self._sync_vis()
            wait = frame
            if self._esc_deadline:
                wait = min(wait, max(0.0, self._esc_deadline - time.monotonic()))
            keys = self._drain_input(wait)
            for k in keys:
                if not self.running:
                    break
                self._handle_key(k)
            if not self.running:
                break
            self._pump()
            self._sync_vis()
            lines = self._render()
            self._draw(lines, self.width, self.height)

    # -- layout --------------------------------------------------------------
    def _layout_dims(self, W: int, H: int) -> tuple[int, int, int]:
        top = 5
        bottom = 2
        if self.fullscreen_vis:
            vis_h = max(2, H - top - 4 - bottom)
            results_h = 0
        else:
            avail = max(2, H - top - 4 - 1 - bottom)
            vis_h = max(2, min(8, avail // 3))
            if vis_h > avail - 1:
                vis_h = max(1, avail - 1)
            results_h = max(0, avail - vis_h)
        return top, vis_h, results_h

    def _state_badge(self) -> tuple[str, tuple[int, int, int]]:
        st = self.state
        if st == "resolving":
            spin = SPINNER[int(time.monotonic() * 10) % len(SPINNER)]
            return f"{spin} Resolving stream…", C_YELLOW
        if st == "playing":
            kind = "Playing" if (self.now is not None and self.now.local) else "Streaming"
            return f"● {kind}", C_GREEN_HI
        if st == "paused":
            return "❚❚ Paused", C_YELLOW
        if st == "stopped":
            return "■ Stopped", C_DIM
        if st == "error":
            return "✕ Error", C_RED
        return "", C_DIM

    def _state_bracket(self) -> tuple[str, tuple[int, int, int]]:
        st = self.state
        if st == "resolving":
            return "[Resolving]", C_YELLOW
        if st == "playing":
            kind = "Playing" if (self.now is not None and self.now.local) else "Streaming"
            return f"[{kind}]", C_GREEN_HI
        if st == "paused":
            return "[Paused]", C_YELLOW
        if st == "stopped":
            return "[Stopped]", C_DIM
        if st == "error":
            return "[Error]", C_RED
        return "[Idle]", C_DIM

    def _result_row(self, res: Result, idx: int, sel: bool, W: int) -> str:
        dur = fmt_dur(res.duration) if res.duration else "--:--"
        ch = clip(res.channel, 24) if res.channel else ""
        if W >= 108 and ch:
            right = ch + "  " + dur
        else:
            right = dur
        rw = vis_w(right)
        tmax = max(8, W - 10 - rw)
        t = clip(res.title, tmax)
        tpad = t + " " * max(0, tmax - vis_w(t))
        rpad = " " * max(0, rw - vis_w(right)) + right
        if sel:
            bg = C_SEL_BG
            return (
                paint(" ▶ ", C_GREEN_HI, True, bg)
                + paint(f"{idx+1:2d}. ", C_GREEN_HI, True, bg)
                + paint(tpad, C_TEXT, True, bg)
                + paint("  ", bg=bg)
                + paint(rpad, C_TEXT2, False, bg)
                + paint(" ", bg=bg)
            )
        return (
            "   "
            + paint(f"{idx+1:2d}. ", C_DIM)
            + paint(tpad, C_TEXT2)
            + "  "
            + paint(rpad, C_DIM)
            + " "
        )

    # -- overlays ------------------------------------------------------------
    @staticmethod
    def _box_top(title: str, box_w: int) -> str:
        k = max(0, box_w - 5 - vis_w(title))
        return paint("╭─ ", C_BOX) + paint(title, C_GREEN_HI, True) + paint(" " + "─" * k + "╮", C_BOX)

    @staticmethod
    def _box_bottom(box_w: int) -> str:
        return paint("╰" + "─" * (box_w - 2) + "╯", C_BOX)

    @staticmethod
    def _box_row(styled: str, plain_w: int, inner: int) -> str:
        pad = max(0, inner - plain_w)
        return paint("│ ", C_BOX) + styled + " " * pad + paint(" │", C_BOX)

    def _help_box(self, W: int, H: int) -> list[str]:
        rows = [
            ("/  ·  Ctrl+F", "Search YouTube (or paste a URL)"),
            ("↑ ↓", "Select result"),
            ("Enter", "Play selected (stream or local file)"),
            ("d", "Download audio → ~/Music/Nullify"),
            ("Ctrl+K  ·  l", "Toggle local library"),
            ("r", "Rescan library (Library view)"),
            ("Space", "Pause / resume"),
            ("← →", "Seek −5s / +5s"),
            ("+  ·  −", "Volume up / down"),
            ("s", "Stop playback"),
            ("v", "Visualizer: bars / led / mirror"),
            ("f", "Fullscreen visualizer"),
            ("e", "Cycle EQ preset"),
            ("i", "Track info"),
            ("?", "Toggle this help"),
            ("Esc", "Back / close overlay"),
            ("q  ·  Ctrl+C", "Quit"),
        ]
        box_w = min(max(50, W - 8), 64)
        inner = box_w - 4
        kcol = 14
        desc_w = max(10, inner - kcol - 2)
        out = [self._box_top("Help — Nullify", box_w)]
        for key, desc in rows:
            kplain = key + " " * max(0, kcol - vis_w(key))
            d = clip(desc, desc_w)
            styled = paint(kplain, C_GREEN_HI, True) + "  " + paint(d, C_TEXT2)
            out.append(self._box_row(styled, kcol + 2 + vis_w(d), inner))
        out.append(self._box_bottom(box_w))
        return out

    def _info_box(self, W: int, H: int) -> list[str]:
        state_lbl = {"idle": "Idle", "resolving": "Resolving…",
                     "playing": "Playing" if (self.now is not None and self.now.local) else "Streaming",
                     "paused": "Paused", "stopped": "Stopped", "error": "Error"}.get(self.state, self.state)
        res = self.now
        kv: list[tuple[str, str]] = []
        if res is None:
            kv = [("Track", "Nothing playing"), ("State", state_lbl)]
        elif res.local:
            kv = [
                ("Title", res.title),
                ("Artist", res.channel or "—"),
                ("Duration", fmt_time(res.duration) if res.duration else "—"),
                ("File", res.url),
                ("State", state_lbl + (f"   {fmt_time(self.time_pos)} / {fmt_time(self.duration)}" if self.duration else "")),
            ]
        else:
            kv = [
                ("Title", res.title),
                ("Channel", res.channel or "—"),
                ("Duration", fmt_time(res.duration) if res.duration else "—"),
                ("Video ID", res.video_id),
                ("URL", res.watch_url()),
                ("State", state_lbl + (f"   {fmt_time(self.time_pos)} / {fmt_time(self.duration)}" if self.duration else "")),
            ]
            job = None
            try:
                job = self.dl.status(res.video_id) if self.dl else None
            except Exception:
                job = None
            if job is not None:
                if job.status == "done":
                    kv.append(("Download", "done"))
                    if job.path:
                        kv.append(("Saved", str(job.path)))
                elif job.status == "downloading":
                    kv.append(("Download", f"{job.percent:.0f}%  {job.speed}  ETA {job.eta}".strip()))
                else:
                    kv.append(("Download", str(job.status)))
        box_w = min(max(60, W - 8), 96)
        inner = box_w - 4
        kcol = 9
        val_w = max(10, inner - kcol - 2)
        out = [self._box_top("Track info", box_w)]
        for k, v in kv:
            kplain = k + " " * max(0, kcol - vis_w(k))
            v = str(v)
            chunks: list[str] = []
            guard = 0
            while vis_w(v) > val_w and guard < 6:
                guard += 1
                c = clip(v, val_w)
                cut = c[:-1] if c.endswith("…") else c
                if not cut:
                    break
                chunks.append(cut)
                v = v[len(cut):]
            chunks.append(v)
            for i, chunk in enumerate(chunks[:4]):
                cpad = chunk + " " * max(0, val_w - vis_w(chunk))
                if i == 0:
                    styled = paint(kplain, C_GREEN_HI, True) + "  " + paint(cpad, C_TEXT2)
                else:
                    styled = " " * kcol + "  " + paint(cpad, C_TEXT2)
                out.append(self._box_row(styled, kcol + 2 + val_w, inner))
        out.append(self._box_bottom(box_w))
        return out

    def _splice(self, lines: list[str], box_lines: list[str], W: int) -> None:
        H = len(lines)
        if not box_lines:
            return
        bh = len(box_lines)
        bw = max(vis_w(b) for b in box_lines)
        top = max(0, (H - bh) // 2)
        left = max(0, (W - bw) // 2)
        for i, bl in enumerate(box_lines):
            r = top + i
            if 0 <= r < H:
                right = max(0, W - left - vis_w(bl))
                lines[r] = " " * left + bl + " " * right

    # -- render --------------------------------------------------------------
    def _render(self) -> list[str]:
        W, H = self.width, self.height
        if W < 50 or H < 14:
            msg = "Terminal too small — need at least 50 × 14"
            lines = [" " * W for _ in range(max(1, H))]
            lines[min(H - 1, max(0, H // 2))] = fit(paint(clip(msg, max(1, W - 2)), C_YELLOW, True), W)
            return lines

        top, vis_h, results_h = self._layout_dims(W, H)
        lines = [""] * H
        now_m = time.monotonic()

        # row 0 — header
        logo = paint("N U L L I F Y", C_GREEN, bold=True)
        left = " " + logo
        on_search = self.view == "search"
        search_active = on_search and (self.input_active or (not self.results and not self.searching))
        results_active = on_search and not search_active
        lib_active = self.view == "library"

        def _tab(label: str, on: bool) -> str:
            return (paint(f" {label} ", C_TAB_ON_FG, True, C_TAB_ON_BG) if on
                    else paint(f" {label} ", C_DIM, bg=C_CHIP_BG))

        right = (" " + _tab("Search", search_active) + " " + _tab("Library", lib_active)
                 + " " + _tab("Results", results_active) + " ")
        gap = W - vis_w(left) - vis_w(right)
        lines[0] = fit(left + (" " * gap if gap > 0 else " ") + right, W)

        # row 1 — search input / spinner / tagline
        if self.input_active:
            pref = " " + paint("/", C_GREEN_HI, True) + " "
            hint = paint("  Enter search · Esc cancel · URL ok", C_DIM2)
            avail = max(8, W - vis_w(pref) - 2 - 2)
            text = self.input_buf
            if vis_w(text) > avail:
                while vis_w(text) > avail and text:
                    text = text[1:]
            cur = paint("█", C_GREEN_HI, True)
            lines[1] = fit(pref + paint(text, C_TEXT, True) + cur + hint, W)
        elif self.searching:
            spin = SPINNER[int(now_m * 10) % len(SPINNER)]
            dt = now_m - self.search_started
            lines[1] = fit(
                " " + paint(spin, C_YELLOW, True) + " "
                + paint("Searching YouTube for ", C_TEXT2)
                + paint("“" + clip(self.query, 60) + "”", C_TEXT, True)
                + paint("…", C_TEXT2)
                + paint(f"  {dt:.1f}s", C_DIM), W)
        else:
            tag = paint("ad-free  ·  no account  ·  yt-dlp + mpv", C_DIM2)
            lines[1] = fit("", W - vis_w(tag) - 1) + tag + " "

        # row 2 — now playing title
        if self.now is not None:
            t = clip(self.now.title, max(10, W - 8))
            parts = ["  ", paint("♫", C_GREEN_HI, True), "  ", paint(t, C_TEXT, True)]
            if self.now.channel and W >= 96:
                tvis = vis_w(t)
                room = W - 7 - tvis - 4
                if room > 12:
                    parts += ["   ", paint("· " + clip(self.now.channel, room), C_DIM)]
            lines[2] = fit("".join(parts), W)
        else:
            lines[2] = fit("  " + paint("♫", C_DIM) + "  " + paint("Nothing playing", C_DIM)
                           + paint("  —  press / and search YouTube, or paste a URL", C_DIM2), W)

        # row 3 — time + state badge
        elapsed = self.time_pos if (self.loaded or self.state in ("stopped", "paused")) else 0.0
        total = self.duration or (self.now.duration if self.now else None) or 0.0
        ttext = f"{fmt_time(elapsed)} / {fmt_time(total) if total else '00:00'}"
        badge, bcol = self._state_badge()
        r3 = ["  ", paint(ttext, C_TEXT2, True)]
        if badge:
            r3 += ["   ", paint(badge, bcol, True)]
        if self.now is not None and self.now.channel:
            room = W - vis_w("".join(r3)) - 12
            if room > 14:
                r3 += ["   ", paint("· " + clip(self.now.channel, room), C_DIM2)]
        lines[3] = fit("".join(r3), W)
        lines[4] = fit("", W)

        # rows 5.. — visualizer
        vis_h_eff = max(2, vis_h)
        if self.vis is not None:
            if self._vis_dims != (W, vis_h_eff):
                try:
                    self.vis.resize(W, vis_h_eff)
                except Exception:
                    pass
                self._vis_dims = (W, vis_h_eff)
            try:
                vlines = self.vis.render()
            except Exception:
                vlines = []
            for i in range(vis_h):
                src = vlines[i] if i < len(vlines) else ""
                lines[top + i] = fit(src, W)
        else:
            for i in range(vis_h):
                lines[top + i] = fit("", W)

        seek_y = top + vis_h
        eq_y = seek_y + 1
        vol_y = eq_y + 1
        src_y = vol_y + 1

        # seek bar
        bw = max(10, W - 4)
        ratio = min(1.0, max(0.0, (self.time_pos / total) if total and total > 0 else 0.0))
        head = int(ratio * (bw - 1))
        if self.loaded and self.state in ("playing", "paused", "resolving"):
            bar = (paint("─" * head, C_GREEN, True) + paint("●", C_GREEN_HI, True)
                   + paint("─" * (bw - 1 - head), C_DIM2))
        else:
            bar = paint("●", C_DIM) + paint("─" * (bw - 1), C_DIM2)
        lines[seek_y] = fit("  " + bar, W)

        # EQ line
        eq_name = EQ_PRESETS[self.eq_idx][0]
        labels = "  ".join(EQ_FREQS)
        lines[eq_y] = fit(
            " " + paint("EQ", C_DIM, True) + "  " + paint(f"{eq_name:<10}", C_GREEN_HI, True)
            + " " + paint(labels, C_DIM), W)

        # VOL line
        cells = 20
        fill = int(round(cells * max(0.0, min(1.0, self.volume / 100.0))))
        volbar = paint("█" * fill, C_GREEN, True) + paint("░" * (cells - fill), C_VOL_EMPTY)
        vol = self.volume
        db = (20.0 * math.log10(vol / 100.0)) if vol > 0 else float("-inf")
        dbstr = "-inf dB" if db == float("-inf") else f"{db:+.1f} dB"
        lines[vol_y] = fit(
            " " + paint("VOL", C_DIM, True) + "  " + volbar + "  "
            + paint(f"{vol:3.0f}%", C_TEXT, True) + "  " + paint(dbstr, C_DIM), W)

        # SRC line
        pos = f"{self.selected + 1:02d}/{len(self.results):02d}" if self.results else "00/00"
        btxt, bcol2 = self._state_bracket()
        lsrc = (" " + paint("SRC", C_DIM, True) + "  "
                + paint("Library" if self.view == "library" else "YouTube", C_TEXT2) + "  "
                + paint(pos, C_TEXT, True) + "  " + paint(btxt, bcol2, True))
        cur_job = None
        try:
            cur_job = self.dl.current() if self.dl else None
        except Exception:
            cur_job = None
        dl_txt = ""
        if cur_job is not None and getattr(cur_job, "status", "") in ("queued", "downloading"):
            dl_txt = f"↓ {clip(cur_job.title, 26)}  {cur_job.percent:3.0f}%"
            if cur_job.speed:
                dl_txt += f"  {cur_job.speed}"
            if cur_job.eta:
                dl_txt += f"  ETA {cur_job.eta}"
        else:
            qn = 0
            try:
                qn = self.dl.queued_count() if self.dl else 0
            except Exception:
                qn = 0
            if qn > 0:
                dl_txt = f"↓ {qn} queued"
        if dl_txt:
            rsrc = paint(dl_txt, C_YELLOW, True) + " "
        elif self.state == "playing":
            kind = "Playing" if (self.now is not None and self.now.local) else "Streaming"
            rsrc = paint(f"● {kind}", C_GREEN_HI, True) + " "
        elif self.state == "paused":
            rsrc = paint("❚❚ Paused", C_YELLOW, True) + " "
        else:
            rsrc = ""
        gap = W - vis_w(lsrc) - vis_w(rsrc)
        lines[src_y] = fit(lsrc + (" " * gap if gap >= 2 else "") + (rsrc if gap >= 2 else ""), W)

        # results separator + list
        sep_y = src_y + 1
        results_y = sep_y + 1
        rows = max(0, (H - 2) - results_y)
        self._results_area_rows = max(1, rows)
        if not self.fullscreen_vis:
            if self.view == "library":
                lsep = (paint("── ", C_DIM2) + paint("Local library", C_DIM)
                        + paint("  " + clip(str(self.dest_dir), max(8, W - 46)), C_DIM2)
                        + (paint("  scanning…", C_DIM2) if self.lib_scanning else ""))
            else:
                q = clip(self.query or "", max(8, W - 30))
                lsep = (paint("── ", C_DIM2) + paint("Results for", C_DIM)
                        + (paint(f' "{q}" ', C_TEXT2, True) if self.query else " ")
                        + (paint("  " + "searching…", C_DIM2) if self.searching and not self.results else ""))
            rsep = paint(f" {len(self.results)} ──", C_GREEN_HI, True)
            dash = max(0, W - vis_w(lsep) - vis_w(rsep))
            lines[sep_y] = fit(lsep + paint("─" * dash, C_DIM2) + rsep, W)

            if not self.results:
                if self.view == "library":
                    if self.lib_scanning:
                        spin = SPINNER[int(now_m * 10) % len(SPINNER)]
                        hint = ["", "  " + paint(spin, C_YELLOW, True) + "  "
                                + paint("Scanning ", C_TEXT2) + paint(str(self.dest_dir), C_TEXT, True) + "…"]
                    else:
                        hint = [
                            "",
                            "  " + paint("No local tracks yet.", C_TEXT2),
                            "",
                            "  " + paint("Download tracks from search with ", C_DIM) + chip("d")
                            + paint(" — they land in ", C_DIM) + paint(str(self.dest_dir), C_TEXT2),
                            "  " + paint("Press ", C_DIM) + chip("r") + paint(" to rescan   ·   ", C_DIM)
                            + chip("l") + paint(" back to search", C_DIM),
                        ]
                elif self.searching:
                    spin = SPINNER[int(now_m * 10) % len(SPINNER)]
                    hint = ["", "  " + paint(spin, C_YELLOW, True) + "  "
                            + paint("Searching YouTube for ", C_TEXT2)
                            + paint("“" + clip(self.query, 48) + "”", C_TEXT, True) + "…"]
                elif self.search_error:
                    hint = ["", "  " + paint("✕ " + self.search_error, C_RED, True),
                            "", "  " + paint("Press / to try again", C_DIM)]
                else:
                    hint = [
                        "",
                        "  " + paint("Search YouTube from the terminal — free, no ads, no account.", C_TEXT2),
                        "",
                        "  " + chip("/") + " " + paint("or", C_DIM) + " " + chip("Ctrl+F") + "  "
                        + paint("search   ·   paste a YouTube URL works too", C_DIM),
                        "  " + chip("Enter") + "  " + paint("play selected      ", C_DIM) + chip("d") + "  "
                        + paint("download audio (m4a)", C_DIM),
                        "  " + chip("Space") + "  " + paint("pause / resume     ", C_DIM) + chip("← →") + "  "
                        + paint("seek 5 seconds", C_DIM),
                        "  " + chip("+") + " " + chip("-") + "  " + paint("volume             ", C_DIM) + chip("v") + "  "
                        + paint("visualizer mode", C_DIM),
                        "  " + chip("f") + "      " + paint("fullscreen visuals ", C_DIM) + chip("e") + "  "
                        + paint("EQ preset", C_DIM),
                        "  " + chip("i") + "      " + paint("track info         ", C_DIM) + chip("Ctrl+K") + " "
                        + paint("library   ", C_DIM) + chip("?") + " " + paint("help", C_DIM),
                        "  " + chip("s") + "      " + paint("stop playback      ", C_DIM) + chip("q") + "  "
                        + paint("quit", C_DIM),
                    ]
                for i in range(rows):
                    lines[results_y + i] = fit(hint[i] if i < len(hint) else "", W)
            else:
                self._ensure_selected_visible()
                for i in range(rows):
                    idx = self.scroll_top + i
                    if idx < len(self.results):
                        lines[results_y + i] = fit(
                            self._result_row(self.results[idx], idx, idx == self.selected, W), W)
                    else:
                        lines[results_y + i] = fit("", W)

        # chips bar — Library first, drop trailing chips that don't fit
        chips = [("Ctrl+K", "Library"), ("Space", "Pause"), ("/", "Search"), ("Enter", "Play"),
                 ("d", "Download"), ("v", "Visualizer"), ("e", "EQ"), ("i", "Info"), ("?", "Help"),
                 ("q", "Quit")]
        segs: list[str] = []
        used = 1
        for k, label in chips:
            seg = chip(k) + " " + paint(label, C_TEXT2) + "  "
            wseg = vis_w(seg)
            if used + wseg > W:
                break
            segs.append(seg)
            used += wseg
        lines[H - 2] = fit(" " + "".join(segs), W)

        # footer
        if self.status_msg and now_m < self.status_until:
            col = {"ok": C_GREEN_HI, "error": C_RED, "info": C_YELLOW}.get(self.status_kind, C_TEXT2)
            lfoot = " " + paint(clip(self.status_msg, max(10, W - 24)), col, True)
        else:
            mode = getattr(self.vis, "mode", "bars") if self.vis else "bars"
            lfoot = " " + paint(f"Nullify v{VERSION} · vis:{mode} · EQ {eq_name}", C_DIM2)
        rfoot = paint("SPD ", C_DIM) + paint("[1x]", C_TEXT, True) + " "
        gap = W - vis_w(lfoot) - vis_w(rfoot)
        lines[H - 1] = fit(lfoot + (" " * gap if gap > 0 else " ") + rfoot, W)

        # overlays
        if self.overlay == "help":
            self._splice(lines, self._help_box(W, H), W)
        elif self.overlay == "info":
            self._splice(lines, self._info_box(W, H), W)
        return lines

    # -- output --------------------------------------------------------------
    def _draw(self, lines: list[str], W: int, H: int) -> None:
        out: list[str] = []
        if len(self.prev_lines) != H:
            out.append("\x1b[2J")
            self.prev_lines = [None] * H  # type: ignore[list-item]
        for i, line in enumerate(lines):
            if self.prev_lines[i] != line:
                out.append(f"\x1b[{i + 1};1H")
                out.append(line)
                out.append("\x1b[0m\x1b[K")
                self.prev_lines[i] = line
        if not out:
            return
        data = "".join(out).encode("utf-8", "replace")
        try:
            fd = sys.stdout.fileno()
            while data:
                n = os.write(fd, data)
                if n <= 0:
                    break
                data = data[n:]
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            self.running = False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nullify",
        description="Nullify — ad-free YouTube music for the terminal (CLIAMP-style TUI: search, stream, download).",
        epilog="Keys: / search · ↑/↓ select · Enter play · d download · Space pause · ←/→ seek · +/- volume · "
               "s stop · v visualizer · f fullscreen · e EQ · i info · Ctrl+K/l library · ? help · q quit",
    )
    p.add_argument("query", nargs="*", help="optional search query or YouTube URL to start with")
    p.add_argument("-d", "--download", metavar="TARGET",
                   help="headless: download audio for a query, YouTube URL or video id, then exit")
    p.add_argument("--dest", metavar="DIR", default=None,
                   help="download directory (default: ~/Music/Nullify)")
    p.add_argument("-v", "--version", action="version", version=f"Nullify {VERSION}")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dest = Path(args.dest).expanduser() if args.dest else MUSIC_DIR
    if args.download:
        return cli_download(args.download, dest)
    missing = [x for x in ("yt-dlp", "mpv") if not shutil.which(x)]
    if missing:
        print("nullify: missing dependency: " + ", ".join(missing), file=sys.stderr)
        return 1
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print('nullify: interactive mode needs a terminal (try: nullify --download "<query|url>")',
              file=sys.stderr)
        return 1
    query = " ".join(args.query).strip()
    app = App(initial_query=query, dest_dir=dest)

    def _on_signal(signum, frame):  # noqa: ARG001
        app.running = False

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        try:
            signal.signal(sig, _on_signal)
        except Exception:
            pass
    try:
        return app.run()
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # terminal already restored by App.run's finally
        print(f"nullify: fatal: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
