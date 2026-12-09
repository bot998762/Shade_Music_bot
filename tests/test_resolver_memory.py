"""
tests.test_resolver_memory
~~~~~~~~~~~~~~~~~~~~~~~~~~
Tests for the Deno V8-flag memory budget, its failure fallback, and the
pre-resolve memory trim.

WHAT THESE TESTS ARE — AND ARE NOT
----------------------------------
All yt-dlp/Deno subprocesses are MOCKED.  These tests prove the bot's own logic:
which environment it hands the yt-dlp child, when it retries, when it does not,
and that the trim helper never breaks a resolve.

They do NOT prove that:
  * yt-dlp forwards its environment to the Deno child it spawns,
  * the chosen V8 flags are accepted by the Deno build installed in the image,
  * the flags reduce Deno's peak memory (no number is claimed anywhere),
  * the 512 MiB OOM is fixed.
Those need a real Render run — see the verification list in the project state.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import types
import unittest
from typing import Optional
from unittest.mock import MagicMock, patch

for _mod_name in ["loguru"]:
    if _mod_name not in sys.modules:
        _m = types.ModuleType(_mod_name)
        _m.logger = MagicMock()  # type: ignore[attr-defined]
        sys.modules[_mod_name] = _m

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.shared.exceptions import StreamResolveTimeoutError  # noqa: E402

_URL = "https://www.youtube.com/watch?v=test"
_CDN = b"https://rr1.googlevideo.com/audio\n"

# REAL error texts (not paraphrases):
#   Deno: strings from deno cli util/v8.rs (log::error! for each unrecognised flag,
#         then the --v8-flags=--help hint; process exits 1).
#   V8:   the fatal heap-limit message, reproduced locally with
#         `node --max-old-space-size=16` (abort → exit 134, i.e. returncode -6 in
#         Python when the process dies from SIGABRT).
# What these tests do NOT establish: that yt-dlp relays Deno's stderr into its own.
DENO_UNRECOGNISED = (
    b"error: V8 did not recognize flag '--max-semi-space-sizee'\n"
    b"\nFor a list of V8 flags, use '--v8-flags=--help'"
)
V8_HEAP_OOM = (
    b"FATAL ERROR: Reached heap limit Allocation failed - "
    b"JavaScript heap out of memory"
)


def _proc(returncode: int = 0, stdout: bytes = _CDN, stderr: bytes = b"") -> MagicMock:
    p = MagicMock()
    p.pid = 4242
    p.returncode = None

    async def _communicate():
        p.returncode = returncode
        return stdout, stderr

    p.communicate = _communicate
    return p


class _Recorder:
    """Fake create_subprocess_exec that records kwargs and replays a script."""

    def __init__(self, *procs: MagicMock) -> None:
        self._procs = list(procs)
        self.calls: list[dict] = []

    async def __call__(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})
        return self._procs.pop(0)

    def v8(self, i: int) -> Optional[str]:
        return self.calls[i]["kwargs"]["env"].get("DENO_V8_FLAGS")


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        import app.search.resolver as rm
        importlib.reload(rm)          # resets the module-level latch
        self.rm = rm
        # Isolate from the real environment and from the real /proc trim.
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        for k in ("SHADE_DENO_V8_FLAGS", "DENO_V8_FLAGS"):
            os.environ.pop(k, None)
        self._trim = patch.object(rm, "trim_process_memory")
        self.trim = self._trim.start()

    async def asyncTearDown(self) -> None:
        self._trim.stop()
        self._env.stop()


# ── Flag selection ────────────────────────────────────────────────────────────

class TestV8FlagSelection(_Base):

    def test_default_is_exactly_the_one_soft_flag(self) -> None:
        flags = self.rm._deno_v8_flags()
        self.assertEqual(flags, "--max-semi-space-size=2")
        self.assertEqual(flags, self.rm._V8_FLAGS_DEFAULT)
        self.assertNotIn(" ", flags, "Deno splits DENO_V8_FLAGS on commas only")
        self.assertNotIn("single-threaded-gc", flags,
                         "no measured benefit (analog: 134 -> 134 MB) — not a default")
        self.assertNotIn("max-old-space-size", flags,
                         "a hard heap cap must never be a default (fatal on overrun)")

    def test_env_override_replaces_default(self) -> None:
        os.environ["SHADE_DENO_V8_FLAGS"] = "--max-old-space-size=160"
        self.assertEqual(self.rm._deno_v8_flags(), "--max-old-space-size=160")

    def test_env_override_whitespace_is_normalised_to_commas(self) -> None:
        os.environ["SHADE_DENO_V8_FLAGS"] = " --a=1   --b ,--c "
        self.assertEqual(self.rm._deno_v8_flags(), "--a=1,--b,--c")

    def test_off_values_disable_flags(self) -> None:
        for v in ("off", "OFF", "none", "false", "0", "", "  "):
            with self.subTest(v=v):
                os.environ["SHADE_DENO_V8_FLAGS"] = v
                self.assertIsNone(self.rm._deno_v8_flags())

    def test_subprocess_env_sets_and_removes_without_touching_os_environ(self) -> None:
        os.environ["DENO_V8_FLAGS"] = "--leftover"
        env = self.rm._subprocess_env("--x")
        self.assertEqual(env["DENO_V8_FLAGS"], "--x")
        env = self.rm._subprocess_env(None)
        self.assertNotIn("DENO_V8_FLAGS", env, "retry must be genuinely flag-free")
        self.assertEqual(os.environ["DENO_V8_FLAGS"], "--leftover",
                         "os.environ must not be mutated")


# ── Spawn environment ─────────────────────────────────────────────────────────

class TestSpawnEnvironment(_Base):

    async def test_first_attempt_passes_default_flags_to_child(self) -> None:
        rec = _Recorder(_proc())
        with patch("asyncio.create_subprocess_exec", rec):
            url = await self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
        self.assertEqual(url, _CDN.decode().strip())
        self.assertEqual(len(rec.calls), 1)
        self.assertEqual(rec.v8(0), self.rm._V8_FLAGS_DEFAULT)

    async def test_command_line_is_unchanged_by_the_memory_fix(self) -> None:
        """Flags travel via env only — the yt-dlp argv (client, format) is untouched."""
        rec = _Recorder(_proc())
        with patch("asyncio.create_subprocess_exec", rec):
            await self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
        argv = list(rec.calls[0]["args"])
        self.assertIn("youtube:player_client=tv_embedded", argv)
        self.assertNotIn("--js-runtimes", argv)
        self.assertNotIn("--remote-components", argv)
        self.assertFalse(any("v8" in a.lower() for a in argv))

    async def test_bot_logs_the_flags_it_sets(self) -> None:
        """The log states what the BOT sets; it does not prove Deno received it."""
        rec = _Recorder(_proc())
        with patch("asyncio.create_subprocess_exec", rec), \
             patch.object(self.rm.logger, "info") as info:
            await self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
        lines = [" ".join(str(x) for x in c.args) for c in info.call_args_list]
        hit = [l for l in lines if "DENO_V8_FLAGS set by the bot" in l]
        self.assertEqual(len(hit), 1)
        self.assertIn("--max-semi-space-size=2", hit[0])

    async def test_bot_logs_not_set_when_disabled(self) -> None:
        os.environ["SHADE_DENO_V8_FLAGS"] = "off"
        rec = _Recorder(_proc())
        with patch("asyncio.create_subprocess_exec", rec), \
             patch.object(self.rm.logger, "info") as info:
            await self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
        lines = [" ".join(str(x) for x in c.args) for c in info.call_args_list]
        self.assertTrue(any("<not set>" in l for l in lines))

    async def test_disabled_by_env_passes_no_flags(self) -> None:
        os.environ["SHADE_DENO_V8_FLAGS"] = "off"
        rec = _Recorder(_proc())
        with patch("asyncio.create_subprocess_exec", rec):
            await self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
        self.assertIsNone(rec.v8(0))


# ── Failure behaviour ─────────────────────────────────────────────────────────

class TestV8FallbackBehaviour(_Base):

    async def test_flag_induced_failure_retries_once_without_flags_and_latches(self) -> None:
        rec = _Recorder(
            _proc(1, b"", DENO_UNRECOGNISED),
            _proc(0),
        )
        r = self.rm.StreamResolver()
        with patch("asyncio.create_subprocess_exec", rec):
            url = await r._resolve_with_v8_fallback(_URL)
        self.assertEqual(url, _CDN.decode().strip())
        self.assertEqual(len(rec.calls), 2)
        self.assertEqual(rec.v8(0), self.rm._V8_FLAGS_DEFAULT)
        self.assertIsNone(rec.v8(1), "retry must run without DENO_V8_FLAGS")
        self.assertTrue(self.rm._v8_flags_disabled, "flags must latch off after a confirmed bad flag")

        # Next resolve in the same process: flags stay off, no wasted first attempt.
        rec2 = _Recorder(_proc(0))
        with patch("asyncio.create_subprocess_exec", rec2):
            await r._resolve_with_v8_fallback(_URL)
        self.assertEqual(len(rec2.calls), 1)
        self.assertIsNone(rec2.v8(0))

    async def test_heap_oom_with_signal_exit_code_triggers_retry(self) -> None:
        """V8 heap abort = SIGABRT → asyncio reports returncode -6 (shell: 134)."""
        rec = _Recorder(_proc(-6, b"", V8_HEAP_OOM), _proc(0))
        with patch("asyncio.create_subprocess_exec", rec):
            url = await self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
        self.assertIsNotNone(url)
        self.assertEqual(len(rec.calls), 2)
        self.assertIsNone(rec.v8(1))
        self.assertTrue(self.rm._v8_flags_disabled)

    async def test_heap_oom_text_with_ordinary_exit_code_also_retries(self) -> None:
        rec = _Recorder(_proc(1, b"", V8_HEAP_OOM), _proc(0))
        with patch("asyncio.create_subprocess_exec", rec):
            url = await self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
        self.assertIsNotNone(url)
        self.assertEqual(len(rec.calls), 2)

    async def test_signal_exit_without_v8_signature_is_not_retried(self) -> None:
        """A bare SIGKILL (e.g. -9) with no V8 text is not evidence the flags did it."""
        rec = _Recorder(_proc(-9, b"", b""))
        with patch("asyncio.create_subprocess_exec", rec):
            url = await self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
        self.assertIsNone(url)
        self.assertEqual(len(rec.calls), 1)
        self.assertFalse(self.rm._v8_flags_disabled)

    async def test_cancellation_during_the_retry_kills_it_and_does_not_latch(self) -> None:
        """/stop (Phase 1) cancels the resolve task while the flag-free retry runs."""
        retry_started = asyncio.Event()
        hang = MagicMock()
        hang.pid = 777
        hang.returncode = None

        async def _never():
            retry_started.set()
            await asyncio.sleep(3600)

        hang.communicate = _never
        first = _proc(1, b"", DENO_UNRECOGNISED)
        procs = [first, hang]
        spawns: list[Optional[str]] = []

        async def _spawn(*a, **k):
            spawns.append(k["env"].get("DENO_V8_FLAGS"))
            return procs.pop(0)

        with patch("asyncio.create_subprocess_exec", _spawn), \
             patch.object(self.rm, "_kill_proc_group") as kill:
            task = asyncio.create_task(
                self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
            )
            await asyncio.wait_for(retry_started.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(spawns, [self.rm._V8_FLAGS_DEFAULT, None],
                         "first attempt flagged, retry flag-free, nothing further")
        kill.assert_called_once_with(hang)
        self.assertFalse(self.rm._v8_flags_disabled,
                         "a cancelled retry proved nothing — must not latch")

    async def test_ordinary_failure_is_not_retried(self) -> None:
        rec = _Recorder(_proc(1, b"", b"ERROR: [youtube] test: Video unavailable"))
        with patch("asyncio.create_subprocess_exec", rec):
            url = await self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
        self.assertIsNone(url)
        self.assertEqual(len(rec.calls), 1, "genuine extraction failures must not double latency")
        self.assertFalse(self.rm._v8_flags_disabled)

    async def test_retry_that_also_fails_does_not_latch(self) -> None:
        rec = _Recorder(
            _proc(1, b"", DENO_UNRECOGNISED),
            _proc(1, b"", b"ERROR: Video unavailable"),
        )
        with patch("asyncio.create_subprocess_exec", rec):
            url = await self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
        self.assertIsNone(url)
        self.assertEqual(len(rec.calls), 2, "exactly one retry, never a loop")
        self.assertFalse(self.rm._v8_flags_disabled,
                         "failure was not proven to be the flags — keep them enabled")

    async def test_no_retry_when_flags_already_disabled(self) -> None:
        os.environ["SHADE_DENO_V8_FLAGS"] = "off"
        rec = _Recorder(_proc(1, b"", DENO_UNRECOGNISED))
        with patch("asyncio.create_subprocess_exec", rec):
            url = await self.rm.StreamResolver()._resolve_with_v8_fallback(_URL)
        self.assertIsNone(url)
        self.assertEqual(len(rec.calls), 1)

    async def test_timeout_is_not_retried_and_still_raises(self) -> None:
        """Public resolve(): timeout → StreamResolveTimeoutError, single spawn, group killed."""
        hang = MagicMock()
        hang.pid = 99
        hang.returncode = None

        async def _never():
            await asyncio.sleep(3600)

        hang.communicate = _never
        rec = _Recorder(hang)
        with patch("asyncio.create_subprocess_exec", rec), \
             patch.object(self.rm, "STREAM_RESOLVE_TIMEOUT_SEC", 0.05), \
             patch.object(self.rm, "_kill_proc_group") as kill, \
             patch.object(self.rm, "log_memory"), \
             patch.object(self.rm, "poll_memory_during", new=_noop_poll):
            with self.assertRaises(StreamResolveTimeoutError):
                await self.rm.StreamResolver().resolve(_URL)
        self.assertEqual(len(rec.calls), 1)
        kill.assert_called_once()


async def _noop_poll(*_a, **_k) -> None:
    return None


# ── Trim hook ─────────────────────────────────────────────────────────────────

class TestTrimIntegration(_Base):

    async def test_trim_runs_before_the_subprocess_is_spawned(self) -> None:
        order: list[str] = []
        self.trim.side_effect = lambda: order.append("trim")

        async def _spawn(*a, **k):
            order.append("spawn")
            return _proc()

        with patch("asyncio.create_subprocess_exec", _spawn), \
             patch.object(self.rm, "log_memory"), \
             patch.object(self.rm, "poll_memory_during", new=_noop_poll):
            url = await self.rm.StreamResolver().resolve(_URL)
        self.assertIsNotNone(url)
        self.assertEqual(order, ["trim", "spawn"])

    async def test_trim_runs_once_per_resolve_even_with_a_retry(self) -> None:
        rec = _Recorder(_proc(1, b"", DENO_UNRECOGNISED), _proc(0))
        with patch("asyncio.create_subprocess_exec", rec), \
             patch.object(self.rm, "log_memory"), \
             patch.object(self.rm, "poll_memory_during", new=_noop_poll):
            await self.rm.StreamResolver().resolve(_URL)
        self.assertEqual(self.trim.call_count, 1)


class TestMemtrimHelper(unittest.TestCase):

    def setUp(self) -> None:
        import app.infrastructure.memtrim as mt
        importlib.reload(mt)
        self.mt = mt

    def test_reports_before_after_and_calls_malloc_trim(self) -> None:
        with patch.object(self.mt, "_self_rss_mb", side_effect=[194.0, 160.0]), \
             patch.object(self.mt, "_malloc_trim", return_value=True) as mtrim, \
             patch.object(self.mt.gc, "collect") as gc_collect:
            out = self.mt.trim_process_memory()
        self.assertIsNotNone(out)
        self.assertEqual((out[0], out[1]), (194.0, 160.0))
        mtrim.assert_called_once()
        gc_collect.assert_called_once()

    def test_returns_none_when_rss_unavailable(self) -> None:
        with patch.object(self.mt, "_self_rss_mb", return_value=None), \
             patch.object(self.mt, "_malloc_trim", return_value=False):
            self.assertIsNone(self.mt.trim_process_memory())

    def test_never_raises_even_if_gc_explodes(self) -> None:
        with patch.object(self.mt, "_self_rss_mb", return_value=100.0), \
             patch.object(self.mt.gc, "collect", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.mt.trim_process_memory())

    def test_malloc_trim_false_when_libc_lacks_it(self) -> None:
        self.mt._libc = None
        with patch.object(self.mt.ctypes, "CDLL", side_effect=OSError("no libc")):
            self.assertFalse(self.mt._malloc_trim())
        # cached as unavailable — second call must not retry loading
        with patch.object(self.mt.ctypes, "CDLL", side_effect=AssertionError("retried")):
            self.assertFalse(self.mt._malloc_trim())

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs /proc")
    def test_real_proc_rss_is_readable_on_linux(self) -> None:
        """Not mocked: reads this test process's real /proc/self/status."""
        rss = self.mt._self_rss_mb()
        self.assertIsNotNone(rss)
        self.assertGreater(rss, 1.0)


# ── memprobe: observing the Deno PROCESS environment ───────────────────────────

class TestMemprobeEnvObservation(unittest.TestCase):
    """
    Observation mechanism for "what did the Deno process actually receive".
    The fake-/proc tests are mocked; the final test reads a REAL child process's
    /proc/<pid>/environ.  Neither proves yt-dlp forwards its environment — only a
    real Deno process on Render showing DENO_V8_FLAGS in the memprobe line does.
    """

    def setUp(self) -> None:
        import app.infrastructure.memprobe as mp
        self.mp = mp
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _environ(self, pid: int, raw: bytes) -> None:
        os.makedirs(os.path.join(self.root, str(pid)), exist_ok=True)
        with open(os.path.join(self.root, str(pid), "environ"), "wb") as f:
            f.write(raw)

    def test_reads_the_value(self) -> None:
        self._environ(77, b"A=1\x00DENO_V8_FLAGS=--max-semi-space-size=2\x00B=2\x00")
        self.assertEqual(self.mp._read_environ_var(77, "DENO_V8_FLAGS", self.root),
                         "--max-semi-space-size=2")

    def test_unset_when_environment_readable_but_variable_absent(self) -> None:
        self._environ(78, b"A=1\x00B=2\x00")
        self.assertEqual(self.mp._read_environ_var(78, "DENO_V8_FLAGS", self.root), "<unset>")

    def test_similar_names_are_not_confused(self) -> None:
        self._environ(79, b"XDENO_V8_FLAGS=bad\x00DENO_V8_FLAGS_X=bad\x00")
        self.assertEqual(self.mp._read_environ_var(79, "DENO_V8_FLAGS", self.root), "<unset>")

    def test_unreadable_when_process_missing(self) -> None:
        self.assertEqual(self.mp._read_environ_var(999999, "DENO_V8_FLAGS", self.root),
                         "<unreadable>")

    def _proc_dict(self, v8_env):
        return {"pid": 1, "ppid": 0, "pgid": 1, "name": "deno.real", "rss_mb": 100.0,
                "pss_mb": 99.0, "priv_dirty_mb": 90.0, "priv_clean_mb": 1.0,
                "shared_clean_mb": 0.0, "shared_dirty_mb": 0.0,
                "smaps_available": True, "cmd": "deno.real run", "v8_env": v8_env}

    def test_format_shows_process_env_only_for_deno(self) -> None:
        shown = self.mp._format_proc(self._proc_dict("--max-semi-space-size=2"))
        self.assertIn("DENO_V8_FLAGS_in_process_env='--max-semi-space-size=2'", shown)
        self.assertNotIn("DENO_V8_FLAGS_in_process_env", self.mp._format_proc(self._proc_dict(None)))

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs /proc")
    def test_real_child_process_environment_is_observed(self) -> None:
        """NOT mocked: a real child started with DENO_V8_FLAGS; read from real /proc."""
        import subprocess
        # The child signals readiness first: right after Popen returns (vfork),
        # /proc/<pid>/environ can transiently still be the pre-exec/partial view.
        child = subprocess.Popen(
            [sys.executable, "-c",
             "import sys,time; print('ready', flush=True); time.sleep(30)"],
            env={**os.environ, "DENO_V8_FLAGS": "--probe-value"},
            stdout=subprocess.PIPE,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), b"ready")
            self.assertEqual(self.mp._read_environ_var(child.pid, "DENO_V8_FLAGS"),
                             "--probe-value")
            self.assertEqual(self.mp._read_environ_var(child.pid, "NO_SUCH_VAR_XYZ"),
                             "<unset>")
        finally:
            child.kill()
            child.wait()
            child.stdout.close()

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs /proc")
    def test_proc_info_records_env_for_a_process_named_deno(self) -> None:
        """
        NOT mocked: a real child whose process name is 'deno.real' (a symlink to
        `sleep`), started with DENO_V8_FLAGS — `_proc_info` must surface it.
        """
        import shutil
        import subprocess
        import time
        sleep = shutil.which("sleep")
        if not sleep:
            self.skipTest("no sleep binary")
        link = os.path.join(self.root, "deno.real")
        os.symlink(sleep, link)
        child = subprocess.Popen(
            [link, "30"], env={**os.environ, "DENO_V8_FLAGS": "--max-semi-space-size=2"}
        )
        try:
            info = None
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:   # bounded poll: exec/comm settle
                info = self.mp._proc_info(child.pid)
                if (info and info["name"].startswith("deno")
                        and info["v8_env"] == "--max-semi-space-size=2"):
                    break
                time.sleep(0.02)
            self.assertIsNotNone(info)
            self.assertTrue(info["name"].startswith("deno"), info["name"])
            self.assertEqual(info["v8_env"], "--max-semi-space-size=2")
            self.assertIn("DENO_V8_FLAGS_in_process_env='--max-semi-space-size=2'",
                          self.mp._format_proc(info))
        finally:
            child.kill()
            child.wait()

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs /proc")
    def test_non_deno_process_has_no_v8_env(self) -> None:
        info = self.mp._proc_info(os.getpid())
        self.assertIsNotNone(info)
        self.assertIsNone(info["v8_env"])


class TestMallocTrimArgtypes(unittest.TestCase):

    def setUp(self) -> None:
        import app.infrastructure.memtrim as mt
        importlib.reload(mt)
        self.mt = mt

    def test_declares_size_t_argument_and_int_result_on_load(self) -> None:
        import ctypes
        fake = MagicMock()
        with patch.object(self.mt.ctypes, "CDLL", return_value=fake):
            self.assertTrue(self.mt._malloc_trim())
        self.assertEqual(fake.malloc_trim.argtypes, [ctypes.c_size_t])
        self.assertIs(fake.malloc_trim.restype, ctypes.c_int)
        fake.malloc_trim.assert_called_once_with(0)

    def test_missing_symbol_is_treated_as_unavailable(self) -> None:
        class _NoSymbol:
            def __getattr__(self, name):
                raise AttributeError(name)
        with patch.object(self.mt.ctypes, "CDLL", return_value=_NoSymbol()):
            self.assertFalse(self.mt._malloc_trim())

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs glibc")
    def test_real_libc_signature_is_declared_and_call_succeeds(self) -> None:
        """NOT mocked: loads the real libc of this machine."""
        import ctypes
        self.assertTrue(self.mt._malloc_trim())
        self.assertEqual(self.mt._libc.malloc_trim.argtypes, [ctypes.c_size_t])


if __name__ == "__main__":
    unittest.main()
