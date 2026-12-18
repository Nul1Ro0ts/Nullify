"""nullify_dl.py — Nullify download manager (sequential yt-dlp audio queue).

Owner: uncensored.  Contract: Projects/nullify/INTERFACES.md §2.

* Python 3.10+ stdlib only.  Never writes to stdout/stderr.
* One worker thread drains a FIFO queue of :class:`DownloadJob` entries; each
  job is a single ``yt-dlp`` child whose stdout/stderr are pumped on their own
  threads (no pipe deadlock, nothing leaks to the TUI terminal).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass

_YTDLP_FMT = "bestaudio[ext=m4a]/bestaudio/best"
_WATCH_URL = "https://www.youtube.com/watch?v=%s"

# "[download]  42.0% of 302.04KiB at 2.78MiB/s ETA 00:03"
# also the final "[download] 100% of 302.04KiB in 00:00 at 1.82MiB/s"
_PROGRESS_RE = re.compile(r"^\[download\]\s+(\d+(?:\.\d+)?)%\s+of\s+~?\s*\S+(.*)$")
_SPEED_RE = re.compile(r"\bat\s+(.+?)(?:\s+ETA\s+(\S+))?\s*$")


@dataclass
class DownloadJob:
    key: str
    video_id: str
    title: str
    status: str = "queued"        # "queued" | "downloading" | "done" | "error"
    percent: float = 0.0          # 0..100
    speed: str = ""               # e.g. "2.78MiB/s" or ""
    eta: str = ""                 # e.g. "00:03" or ""
    path: str | None = None       # final absolute path when done
    error: str | None = None


class DownloadManager:
    """Sequential yt-dlp audio download queue writing into ``dest_dir``."""

    def __init__(self, dest_dir: str) -> None:
        self.dest_dir = os.path.abspath(os.path.expanduser(str(dest_dir)))
        os.makedirs(self.dest_dir, exist_ok=True)
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._jobs: dict[str, DownloadJob] = {}
        self._order: deque[str] = deque()
        self._current: DownloadJob | None = None
        self._notices: list[tuple[str, str]] = []
        self._stop = False
        self._cancel_current = False
        self._proc: subprocess.Popen | None = None
        self._thread = threading.Thread(target=self._worker, name="nullify-dl", daemon=True)
        self._thread.start()

    # -- public API ----------------------------------------------------------
    def enqueue(self, video_id: str, title: str) -> str:
        vid = str(video_id).strip()
        key = vid
        with self._cv:
            existing = self._jobs.get(key)
            if existing is not None:
                if existing.status == "done":
                    self._notices.append(("done", "Already downloaded: %s" % (existing.path or "")))
                    return key
                if existing.status in ("queued", "downloading"):
                    return key
                if existing.status == "error":
                    # allow a retry of a failed/cancelled job
                    existing.title = str(title) or existing.title
                    existing.status = "queued"
                    existing.percent = 0.0
                    existing.speed = ""
                    existing.eta = ""
                    existing.path = None
                    existing.error = None
                    self._order.append(key)
                    self._cv.notify_all()
                    return key
            job = DownloadJob(key=key, video_id=vid, title=str(title))
            self._jobs[key] = job
            self._order.append(key)
            self._cv.notify_all()
        return key

    def status(self, key: str) -> DownloadJob | None:
        with self._lock:
            return self._jobs.get(key)

    def current(self) -> DownloadJob | None:
        with self._lock:
            return self._current

    def queued_count(self) -> int:
        with self._lock:
            return len(self._order)

    def pop_notices(self) -> list[tuple[str, str]]:
        with self._lock:
            out = self._notices
            self._notices = []
            return out

    def cancel_all(self) -> None:
        with self._cv:
            self._cancel_queued_locked()
            if self._current is not None:
                self._cancel_current = True
            proc = self._proc
            self._cv.notify_all()
        self._terminate_proc(proc)

    def shutdown(self) -> None:
        with self._cv:
            self._stop = True
            self._cancel_queued_locked()
            if self._current is not None:
                self._cancel_current = True
            proc = self._proc
            self._cv.notify_all()
        self._terminate_proc(proc)
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.5)

    # -- internals -----------------------------------------------------------
    def _cancel_queued_locked(self) -> None:
        while self._order:
            k = self._order.popleft()
            j = self._jobs.get(k)
            if j is not None and j.status == "queued":
                j.status = "error"
                j.error = "cancelled"

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen | None) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass

    def _worker(self) -> None:
        while True:
            with self._cv:
                while not self._order and not self._stop:
                    self._cv.wait(timeout=0.5)
                if self._stop:
                    return
                if not self._order:
                    continue
                key = self._order.popleft()
                job = self._jobs.get(key)
                if job is None or job.status != "queued":
                    continue
                self._current = job
                self._cancel_current = False
            try:
                self._run_job(job)
            except Exception as exc:  # never let the worker thread die
                with self._cv:
                    if job.status not in ("done", "error"):
                        job.status = "error"
                        job.error = "%s: %s" % (type(exc).__name__, exc)
                        self._notices.append(
                            ("error", "Download failed: %s — %s" % (job.title, job.error))
                        )
                    self._current = None
                    self._proc = None

    def _run_job(self, job: DownloadJob) -> None:
        ytdlp = shutil.which("yt-dlp") or "yt-dlp"
        out_tmpl = os.path.join(self.dest_dir, "%(title)s.%(ext)s")
        argv = [
            ytdlp,
            "-f", _YTDLP_FMT,
            "--no-playlist",
            "--embed-metadata",
            "--newline",
            "--progress",
            "--trim-filenames", "120",
            "--print", "after_move:filepath",
            "-o", out_tmpl,
            _WATCH_URL % job.video_id,
        ]
        t_start = time.monotonic()
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
        except OSError as exc:
            with self._cv:
                job.status = "error"
                job.error = "yt-dlp could not start: %s" % exc
                self._notices.append(
                    ("error", "Download failed: %s — %s" % (job.title, job.error))
                )
                self._current = None
                self._proc = None
            return

        with self._cv:
            self._proc = proc

        out_tail: list[str] = []
        err_tail: list[str] = []

        def pump_out() -> None:
            try:
                assert proc.stdout is not None
                for raw in proc.stdout:
                    line = raw.rstrip("\r\n")
                    if not line:
                        continue
                    out_tail.append(line)
                    if len(out_tail) > 40:
                        del out_tail[: len(out_tail) - 40]
                    m = _PROGRESS_RE.match(line)
                    if not m:
                        continue
                    try:
                        pct = float(m.group(1))
                    except ValueError:
                        continue
                    if pct < 0.0:
                        pct = 0.0
                    elif pct > 100.0:
                        pct = 100.0
                    rest = m.group(2) or ""
                    speed = ""
                    eta = ""
                    sm = _SPEED_RE.search(rest)
                    if sm:
                        speed = (sm.group(1) or "").strip()
                        eta = (sm.group(2) or "").strip()
                        if speed.lower().startswith("unknown"):
                            speed = ""
                        if eta.lower().startswith("unknown"):
                            eta = ""
                    with self._cv:
                        job.percent = pct
                        job.speed = speed
                        job.eta = eta
                        if job.status == "queued":
                            job.status = "downloading"
            except Exception:
                pass

        def pump_err() -> None:
            try:
                assert proc.stderr is not None
                for raw in proc.stderr:
                    line = raw.rstrip("\r\n").strip()
                    if not line:
                        continue
                    err_tail.append(line)
                    if len(err_tail) > 40:
                        del err_tail[: len(err_tail) - 40]
            except Exception:
                pass

        t_out = threading.Thread(target=pump_out, name="nullify-dl-out", daemon=True)
        t_err = threading.Thread(target=pump_err, name="nullify-dl-err", daemon=True)
        t_out.start()
        t_err.start()
        rc = proc.wait()
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass
        try:
            if proc.stderr is not None:
                proc.stderr.close()
        except Exception:
            pass

        with self._cv:
            cancelled = self._cancel_current
            self._proc = None

        path: str | None = None
        if rc == 0:
            for line in reversed(out_tail):
                cand = line.strip()
                if cand and os.path.isabs(cand) and os.path.isfile(cand):
                    path = cand
                    break
            if path is None:
                path = self._newest_file_since(t_start - 1.0)

        with self._cv:
            if rc == 0:
                if path is not None:
                    job.path = path
                    job.percent = 100.0
                    job.status = "done"
                    self._notices.append(("done", "Saved %s" % path))
                else:
                    job.status = "error"
                    job.error = "no output file found"
                    self._notices.append(
                        ("error", "Download failed: %s — %s" % (job.title, job.error))
                    )
            elif cancelled:
                job.status = "error"
                job.error = "cancelled"
            else:
                why = err_tail[-1] if err_tail else ""
                if not why:
                    for line in reversed(out_tail):
                        if line.strip():
                            why = line.strip()
                            break
                if not why:
                    why = "yt-dlp exited with code %d" % rc
                job.status = "error"
                job.error = why
                self._notices.append(
                    ("error", "Download failed: %s — %s" % (job.title, why))
                )
            self._current = None

    def _newest_file_since(self, since: float) -> str | None:
        best: str | None = None
        best_m = since
        try:
            with os.scandir(self.dest_dir) as it:
                for e in it:
                    try:
                        if not e.is_file():
                            continue
                        if e.name.endswith((".part", ".ytdl")):
                            continue
                        m = e.stat().st_mtime
                    except OSError:
                        continue
                    if m >= best_m:
                        best_m = m
                        best = e.path
        except OSError:
            return None
        return best
