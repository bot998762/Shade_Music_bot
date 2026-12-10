"""
app.infrastructure.diagnostics
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Phase A DIAGNOSTICS ONLY — evidence gathering for the resolver-latency and
idle-memory investigation on Render Free (512 MiB, 0.15 CPU).

This module only READS: /proc, package metadata, one ``deno --version`` call at
startup, and the yt-dlp cache directory's metadata.  It changes no playback
behaviour, no yt-dlp arguments, no Deno flags, no Pyrogram configuration, no
cache setting and no memory-trim behaviour.

What is logged
--------------
``[DIAG][STARTUP]`` (once, bounded in time, never blocks startup)
    * installed versions of yt-dlp, yt-dlp-ejs and Deno;
    * the yt-dlp cache directory path (resolved with yt-dlp's own rule), whether
      it exists, whether it looks writable, and its file count / total size
      (the scan is bounded by entry count AND wall-clock time);
    * a strictly read-only probe of yt-dlp's source for the preprocessed-player
      cache switch: the package-relative file, its SHA-256 and the few source
      lines around the switch.  It NEVER imports a yt-dlp module for this and
      NEVER sets or changes any attribute.

``[DIAG][IDLE]`` (every ``IDLE_INTERVAL_SEC`` = 10 min, first sample at startup)
    * process RSS, selected ``/proc/self/smaps_rollup`` fields, Python thread
      count, OS thread count, asyncio task count.
    * ``tasks`` is ``len(asyncio.all_tasks())`` and INCLUDES the sampler's own
      task (and any other bot task); read it as "at least 1".
    * a sample is skipped while a stream resolve is running (so the sampler never
      adds work at the memory peak); the skipped count appears in the next line.

Privacy
-------
Only integers, version strings, the cache directory path, booleans and yt-dlp
source lines are logged.  No file names from the cache, no cache contents, no
environment values, tokens, cookies, session strings, chat IDs or peer data.
Pyrogram peer caches are deliberately NOT inspected.

Safety
------
Every public function swallows its own failures (one warning line at most).
The sampler waits on events, not on ``asyncio.sleep``, so ``stop()`` and the
lifecycle shutdown event end it immediately, and ``stop()`` never waits more than
``_STOP_JOIN_SEC``.  No full-heap tracing (no ``tracemalloc``) is used.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import importlib.util
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from app.infrastructure.logger import logger

# ── Tunables (all bounded) ─────────────────────────────────────────────────────
IDLE_INTERVAL_SEC: float = 600.0          # 10 minutes
STARTUP_TOTAL_TIMEOUT_SEC: float = 10.0   # hard cap for the whole startup snapshot
CACHE_SCAN_MAX_ENTRIES: int = 5000
CACHE_SCAN_MAX_SEC: float = 1.0
DENO_VERSION_TIMEOUT_SEC: float = 5.0
SOURCE_PROBE_MAX_FILES: int = 200
SOURCE_PROBE_MAX_FILE_BYTES: int = 1_048_576
SOURCE_PROBE_MAX_SEC: float = 1.0
SOURCE_PROBE_CONTEXT_LINES: int = 4
SOURCE_PROBE_MAX_MATCHES: int = 3
SOURCE_PROBE_MAX_LINE_CHARS: int = 200
_STOP_JOIN_SEC: float = 1.0

_SWITCH_NAME = "_ENABLE_PREPROCESSED_PLAYER_CACHE"

_SMAPS_KEYS = (
    "Rss", "Pss", "Pss_Anon", "Pss_File", "Private_Dirty", "Anonymous", "Swap",
)


# ── Small /proc helpers ────────────────────────────────────────────────────────

def read_proc_status(path: str = "/proc/self/status") -> Dict[str, int]:
    """``VmRSS`` (kB) and ``Threads`` from /proc/self/status; empty on failure."""
    out: Dict[str, int] = {}
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    out["VmRSS_kb"] = int(line.split()[1])
                elif line.startswith("Threads:"):
                    out["Threads"] = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return {}
    return out


def read_smaps_rollup(path: str = "/proc/self/smaps_rollup") -> Dict[str, int]:
    """Selected smaps_rollup fields in kB; empty when unavailable."""
    out: Dict[str, int] = {}
    try:
        with open(path) as f:
            for line in f:
                key, _, rest = line.partition(":")
                if key in _SMAPS_KEYS:
                    out[key] = int(rest.split()[0])
    except (OSError, ValueError, IndexError):
        return {}
    return out


def _mb(kb: Optional[int]) -> str:
    return "n/a" if kb is None else f"{kb / 1024.0:.1f}"


# ── Versions ───────────────────────────────────────────────────────────────────

def package_version(dist_name: str) -> str:
    """Installed distribution version, or ``<not installed>`` / ``<unknown>``."""
    try:
        return importlib.metadata.version(dist_name)
    except importlib.metadata.PackageNotFoundError:
        return "<not installed>"
    except Exception:  # pragma: no cover — defensive
        return "<unknown>"


def deno_version(timeout: float = DENO_VERSION_TIMEOUT_SEC) -> str:
    """
    First line of ``deno --version`` (e.g. ``deno 2.x.y (...)``), or a marker.

    Runs with a minimal environment: no DENO_V8_FLAGS, no secrets forwarded.
    """
    exe = shutil.which("deno")
    if not exe:
        return "<deno not found>"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "DENO_NO_UPDATE_CHECK": "1",
    }
    try:
        r = subprocess.run(
            [exe, "--version"], capture_output=True, timeout=timeout, env=env,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return "<timeout>"
    except Exception:
        return "<error>"
    if r.returncode != 0:
        return f"<exit {r.returncode}>"
    first = r.stdout.decode(errors="replace").splitlines()
    return first[0].strip()[:80] if first else "<empty>"


# ── yt-dlp cache directory ─────────────────────────────────────────────────────

def resolve_ytdlp_cache_dir(
    environ: Optional[Dict[str, str]] = None,
    home: Optional[str] = None,
) -> str:
    """
    yt-dlp's default cache directory: ``$XDG_CACHE_HOME/yt-dlp`` or
    ``~/.cache/yt-dlp``.  (UNVERIFIED for the deployed yt-dlp version: it also
    honours ``--cache-dir``, which this bot does not pass.)
    """
    env = os.environ if environ is None else environ
    base = env.get("XDG_CACHE_HOME") or ""
    if not base:
        h = home if home is not None else os.path.expanduser("~")
        base = os.path.join(h, ".cache")
    return os.path.join(base, "yt-dlp")


@dataclass
class CacheScan:
    path: str
    exists: bool
    writable: bool
    files: int = 0
    dirs: int = 0
    total_bytes: int = 0
    truncated: bool = False
    reason: str = ""


def scan_cache_dir(
    path: str,
    max_entries: int = CACHE_SCAN_MAX_ENTRIES,
    max_seconds: float = CACHE_SCAN_MAX_SEC,
    clock: Callable[[], float] = time.monotonic,
) -> CacheScan:
    """
    Count files / bytes under *path* without following symlinks.

    Bounded by *max_entries* and *max_seconds* (``truncated`` + ``reason`` say
    which).  Never records or returns a file name.
    """
    exists = os.path.isdir(path)
    if exists:
        writable = os.access(path, os.W_OK)
    else:
        # Would the directory be creatable?  Check the nearest existing parent.
        parent = os.path.dirname(path.rstrip(os.sep)) or os.sep
        while parent and not os.path.isdir(parent):
            nxt = os.path.dirname(parent)
            if nxt == parent:
                break
            parent = nxt
        writable = os.access(parent, os.W_OK)
    scan = CacheScan(path=path, exists=exists, writable=writable)
    if not exists:
        return scan

    deadline = clock() + max_seconds
    seen = 0
    stack = [path]
    try:
        while stack:
            current = stack.pop()
            try:
                it = os.scandir(current)
            except OSError:
                continue
            with it:
                for entry in it:
                    if clock() > deadline:
                        scan.truncated, scan.reason = True, "time"
                        return scan
                    if seen >= max_entries:
                        scan.truncated, scan.reason = True, "entries"
                        return scan
                    seen += 1
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            scan.dirs += 1
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            scan.files += 1
                            scan.total_bytes += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
    except Exception:  # pragma: no cover — defensive
        scan.truncated, scan.reason = True, "error"
    return scan


# ── Read-only probe: yt-dlp preprocessed-player cache switch ──────────────────

def _find_package_dir(name: str) -> Optional[str]:
    """Locate an installed package's directory WITHOUT importing it."""
    try:
        spec = importlib.util.find_spec(name)
    except Exception:
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    locs = list(spec.submodule_search_locations)
    return locs[0] if locs else None


def probe_preprocessed_cache_switch(
    package_dir: Optional[str] = None,
    switch_name: str = _SWITCH_NAME,
    clock: Callable[[], float] = time.monotonic,
) -> List[str]:
    """
    Report where yt-dlp's source mentions *switch_name*, as log-ready lines.

    STRICTLY READ-ONLY: it opens ``.py`` files as text under the package's
    ``extractor/youtube`` tree and reports package-relative path, SHA-256 and the
    surrounding source lines.  It imports nothing from yt-dlp and sets nothing.
    Bounded by file count, file size, match count and wall-clock time.
    """
    pkg = package_dir if package_dir is not None else _find_package_dir("yt_dlp")
    if not pkg:
        return ["yt_dlp package not found"]
    root = os.path.join(pkg, "extractor", "youtube")
    if not os.path.isdir(root):
        return ["yt_dlp/extractor/youtube not found"]

    deadline = clock() + SOURCE_PROBE_MAX_SEC
    out: List[str] = []
    files_seen = 0
    matches = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for fn in sorted(filenames):
            if not fn.endswith(".py"):
                continue
            if files_seen >= SOURCE_PROBE_MAX_FILES or clock() > deadline:
                out.append("probe truncated (file/time bound)")
                return out
            files_seen += 1
            full = os.path.join(dirpath, fn)
            try:
                if os.path.getsize(full) > SOURCE_PROBE_MAX_FILE_BYTES:
                    continue
                with open(full, "rb") as f:
                    raw = f.read()
            except OSError:
                continue
            if switch_name.encode() not in raw:
                continue
            text = raw.decode("utf-8", errors="replace").splitlines()
            rel = os.path.relpath(full, pkg)
            sha = hashlib.sha256(raw).hexdigest()
            out.append(f"file={rel} sha256={sha}")
            for i, line in enumerate(text):
                if switch_name not in line:
                    continue
                if matches >= SOURCE_PROBE_MAX_MATCHES:
                    out.append("more matches omitted")
                    return out
                matches += 1
                lo = max(0, i - SOURCE_PROBE_CONTEXT_LINES)
                hi = min(len(text), i + SOURCE_PROBE_CONTEXT_LINES + 1)
                out.append(f"match {matches} at line {i + 1}:")
                for n in range(lo, hi):
                    out.append(f"  {n + 1}: {text[n][:SOURCE_PROBE_MAX_LINE_CHARS]}")
    if not out:
        out.append(f"{switch_name} not found in yt_dlp/extractor/youtube "
                   f"({files_seen} files scanned)")
    return out


# ── Startup snapshot ───────────────────────────────────────────────────────────

def collect_startup_lines() -> List[str]:
    """Build the ``[DIAG][STARTUP]`` lines (blocking; run in a worker thread)."""
    lines: List[str] = []

    def _safe(label: str, fn: Callable[[], str]) -> None:
        try:
            lines.append(f"{label}: {fn()}")
        except Exception as exc:  # isolated: one failing probe never hides others
            lines.append(f"{label}: <probe failed: {type(exc).__name__}>")

    _safe("yt-dlp", lambda: package_version("yt-dlp"))
    _safe("yt-dlp-ejs", lambda: package_version("yt-dlp-ejs"))
    _safe("deno", deno_version)

    def _cache() -> str:
        s = scan_cache_dir(resolve_ytdlp_cache_dir())
        return (
            f"path={s.path} exists={s.exists} writable={s.writable} "
            f"files={s.files} dirs={s.dirs} bytes={s.total_bytes} "
            f"truncated={s.truncated}" + (f"({s.reason})" if s.truncated else "")
        )

    _safe("yt-dlp cache", _cache)
    try:
        for ln in probe_preprocessed_cache_switch():
            lines.append(f"preprocessed-player switch: {ln}")
    except Exception as exc:
        lines.append(
            f"preprocessed-player switch: <probe failed: {type(exc).__name__}>"
        )
    return lines


def _call_in_daemon_thread(fn: Callable[[], List[str]]) -> "asyncio.Future[List[str]]":
    """
    Run *fn* in a DAEMON thread and return a future for its result.

    Unlike ``asyncio.to_thread`` this never makes loop/interpreter shutdown wait
    for a still-running worker (the default executor is joined at shutdown; a
    daemon thread is not).  ``fn`` is itself time-bounded.
    """
    loop = asyncio.get_running_loop()
    fut: "asyncio.Future[List[str]]" = loop.create_future()

    def _deliver(result, exc) -> None:
        if fut.done():
            return
        if exc is not None:
            fut.set_exception(exc)
        else:
            fut.set_result(result)

    def _worker() -> None:
        try:
            result, exc = fn(), None
        except BaseException as e:  # noqa: BLE001 — delivered, not swallowed
            result, exc = None, e
        try:
            loop.call_soon_threadsafe(_deliver, result, exc)
        except RuntimeError:
            pass  # loop already closed (we timed out / shut down): nobody waits

    threading.Thread(target=_worker, name="diag-startup", daemon=True).start()
    return fut


async def log_startup_diagnostics(
    timeout: float = STARTUP_TOTAL_TIMEOUT_SEC,
) -> None:
    """Log the startup snapshot.  Bounded by *timeout*; never raises."""
    try:
        lines = await asyncio.wait_for(
            _call_in_daemon_thread(collect_startup_lines), timeout=timeout,
        )
        logger.info("[DIAG][STARTUP] begin (read-only diagnostics, Phase A)")
        for ln in lines:
            logger.info("[DIAG][STARTUP] {}", ln)
    except asyncio.TimeoutError:
        logger.warning("[DIAG][STARTUP] snapshot timed out after {}s — skipped", timeout)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("[DIAG][STARTUP] snapshot failed: {}", type(exc).__name__)


# ── Idle sampler ───────────────────────────────────────────────────────────────

def _resolve_in_progress() -> bool:
    """True while a stream resolve holds the resolver semaphore (best effort)."""
    try:
        from app.search import resolver  # lazy: no import-time coupling
        return bool(resolver._RESOLVE_SEMAPHORE.locked())
    except Exception:
        return False


def format_idle_sample(
    uptime_sec: float,
    sample_no: int,
    skipped: int,
    task_count: int,
    status: Optional[Dict[str, int]] = None,
    smaps: Optional[Dict[str, int]] = None,
    py_threads: Optional[int] = None,
) -> str:
    """One ``[DIAG][IDLE]`` line (pure; inputs are injectable for tests)."""
    st = read_proc_status() if status is None else status
    sm = read_smaps_rollup() if smaps is None else smaps
    pt = threading.active_count() if py_threads is None else py_threads
    return (
        f"n={sample_no} up={int(uptime_sec)}s "
        f"rss={_mb(st.get('VmRSS_kb'))}MB "
        f"smaps[rss={_mb(sm.get('Rss'))} pss={_mb(sm.get('Pss'))} "
        f"pss_anon={_mb(sm.get('Pss_Anon'))} pss_file={_mb(sm.get('Pss_File'))} "
        f"priv_dirty={_mb(sm.get('Private_Dirty'))} anon={_mb(sm.get('Anonymous'))} "
        f"swap={_mb(sm.get('Swap'))}]MB "
        f"threads_py={pt} threads_os={st.get('Threads', 'n/a')} "
        f"tasks={task_count}(incl. sampler) skipped_since_last={skipped}"
    )


class IdleSampler:
    """
    Periodic low-frequency memory/thread/task sampler.

    Ends promptly on ``stop()`` or when *shutdown_event* is set; ``stop()`` waits
    at most ``_STOP_JOIN_SEC``.  Never raises into the event loop.
    """

    def __init__(
        self,
        interval_sec: float = IDLE_INTERVAL_SEC,
        shutdown_event: Optional[asyncio.Event] = None,
        resolve_probe: Callable[[], bool] = _resolve_in_progress,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._interval = interval_sec
        self._shutdown = shutdown_event
        self._resolve_probe = resolve_probe
        self._clock = clock
        self._stop = asyncio.Event()
        self._task: Optional["asyncio.Task[None]"] = None
        self._started = clock()
        self._n = 0
        self._skipped = 0

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="diag-idle-sampler")

    async def stop(self) -> None:
        """Signal the loop, cancel it and wait a bounded time.  Never raises."""
        self._stop.set()
        task, self._task = self._task, None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await asyncio.wait({task}, timeout=_STOP_JOIN_SEC)
        except Exception:  # pragma: no cover — defensive
            pass

    def _should_stop(self) -> bool:
        return self._stop.is_set() or (
            self._shutdown is not None and self._shutdown.is_set()
        )

    def sample_once(self) -> None:
        """Take one sample (or count a skip).  Never raises."""
        try:
            if self._resolve_probe():
                self._skipped += 1
                return
            self._n += 1
            line = format_idle_sample(
                uptime_sec=self._clock() - self._started,
                sample_no=self._n,
                skipped=self._skipped,
                task_count=len(asyncio.all_tasks()),
            )
            self._skipped = 0
            logger.info("[DIAG][IDLE] {}", line)
        except Exception as exc:
            logger.warning("[DIAG][IDLE] sample failed: {}", type(exc).__name__)

    async def _wait_interval(self) -> None:
        waiters = [asyncio.ensure_future(self._stop.wait())]
        if self._shutdown is not None:
            waiters.append(asyncio.ensure_future(self._shutdown.wait()))
        try:
            await asyncio.wait(
                waiters, timeout=self._interval,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for w in waiters:
                w.cancel()

    async def _run(self) -> None:
        try:
            while not self._should_stop():
                self.sample_once()
                await self._wait_interval()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover — defensive
            logger.warning("[DIAG][IDLE] sampler stopped: {}", type(exc).__name__)


def start_idle_sampler(
    shutdown_event: Optional[asyncio.Event] = None,
    interval_sec: float = IDLE_INTERVAL_SEC,
) -> Optional[IdleSampler]:
    """Create and start the sampler; ``None`` (and a warning) if that fails."""
    try:
        sampler = IdleSampler(interval_sec=interval_sec, shutdown_event=shutdown_event)
        sampler.start()
        return sampler
    except Exception as exc:
        logger.warning("[DIAG][IDLE] could not start sampler: {}", type(exc).__name__)
        return None


class DiagnosticsHandle:
    """Owns the background startup-snapshot task and the idle sampler."""

    def __init__(
        self,
        sampler: Optional[IdleSampler],
        startup_task: Optional["asyncio.Task[None]"],
    ) -> None:
        self.sampler = sampler
        self.startup_task = startup_task

    async def stop(self) -> None:
        """Stop everything within a bounded time.  Never raises."""
        try:
            task, self.startup_task = self.startup_task, None
            if task is not None and not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=_STOP_JOIN_SEC)
            sampler, self.sampler = self.sampler, None
            if sampler is not None:
                await sampler.stop()
        except Exception:  # pragma: no cover — defensive
            pass


def start_diagnostics(
    shutdown_event: Optional[asyncio.Event] = None,
    interval_sec: float = IDLE_INTERVAL_SEC,
) -> Optional[DiagnosticsHandle]:
    """
    Launch the diagnostics in the BACKGROUND and return immediately, so startup is
    never delayed.  Returns ``None`` (after a warning) if launching fails.
    """
    coro = log_startup_diagnostics()
    try:
        startup_task = asyncio.create_task(coro, name="diag-startup-snapshot")
        sampler = start_idle_sampler(shutdown_event, interval_sec)
        return DiagnosticsHandle(sampler, startup_task)
    except Exception as exc:
        coro.close()   # never leave an un-awaited coroutine behind
        logger.warning("[DIAG] could not start diagnostics: {}", type(exc).__name__)
        return None
