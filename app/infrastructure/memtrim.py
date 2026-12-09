"""
app.infrastructure.memtrim
~~~~~~~~~~~~~~~~~~~~~~~~~~
Best-effort "give freed memory back to the OS" helper for the bot process.

Why this exists
---------------
On Render Free (512 MiB) the yt-dlp + Deno resolve peaks within a few MB of the
container limit.  Production logs (2026-11-26) showed the bot's own Python RSS
growing from ≈159 MB to ≈194 MB between two resolves (one play → stop cycle and
two searches in between).  The cause is NOT established: it could be glibc heap
fragmentation (freed memory kept by per-thread arenas after threaded yt-dlp
searches), one-time native initialisation (ntgcalls), or genuinely live
objects.  Nothing here assumes a leak.

What it does
------------
``trim_process_memory()`` runs ``gc.collect()`` and then glibc ``malloc_trim(0)``
(which returns free heap pages in *all* arenas to the kernel) and logs the
process RSS before and after.  If the growth was freed-but-retained memory the
log shows a drop; if it was live memory the log shows ≈0 change — either way the
next deployment produces evidence instead of a guess.

Safety
------
* Never raises.  Non-Linux / non-glibc (musl, macOS, Windows) → returns None.
* Changes no program state; only affects what the allocator keeps cached.
* Cost is a few ms to tens of ms; it is called once per resolve, not per frame.

Stage log: [MEM][TRIM]
"""

from __future__ import annotations

import ctypes
import gc
import time
from typing import Optional, Tuple

from app.infrastructure.logger import logger

_STATUS_PATH = "/proc/self/status"

# Lazily-loaded libc handle.  False = tried and unavailable (don't retry).
_libc: object = None


def _self_rss_mb() -> Optional[float]:
    """Current process RSS in MB (VmRSS), or None if /proc is unavailable."""
    try:
        with open(_STATUS_PATH) as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        return None
    return None


def _malloc_trim() -> bool:
    """Call glibc malloc_trim(0).  True if the call was made."""
    global _libc
    if _libc is None:
        try:
            _libc = ctypes.CDLL("libc.so.6")
            # glibc: int malloc_trim(size_t pad) — declare it so the argument is
            # passed as a full size_t, not an implicit C int.
            _libc.malloc_trim.argtypes = [ctypes.c_size_t]  # AttributeError on non-glibc
            _libc.malloc_trim.restype = ctypes.c_int
        except (OSError, AttributeError):
            _libc = False
    if _libc is False:
        return False
    try:
        _libc.malloc_trim(0)  # type: ignore[union-attr]
        return True
    except Exception:  # pragma: no cover — defensive
        return False


def trim_process_memory() -> Optional[Tuple[float, float, float]]:
    """
    Run gc + malloc_trim and log the RSS change.

    Returns ``(rss_before_mb, rss_after_mb, elapsed_ms)`` or None when the RSS
    could not be measured.  Never raises.
    """
    try:
        before = _self_rss_mb()
        t0 = time.monotonic()
        gc.collect()
        trimmed = _malloc_trim()
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        after = _self_rss_mb()
        if before is None or after is None:
            return None
        logger.info(
            "[MEM][TRIM] rss_before={:.1f} MB  rss_after={:.1f} MB  "
            "freed={:.1f} MB  malloc_trim={}  took={:.0f} ms",
            before, after, before - after, trimmed, elapsed_ms,
        )
        return before, after, elapsed_ms
    except Exception as exc:  # pragma: no cover — diagnostics must never break resolve
        logger.debug("[MEM][TRIM] skipped: {}", exc)
        return None
