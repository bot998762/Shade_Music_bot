"""
tests.test_diagnostics
~~~~~~~~~~~~~~~~~~~~~~
Tests for the Phase A read-only diagnostics (app/infrastructure/diagnostics.py).

WHAT THESE TESTS ARE — AND ARE NOT
----------------------------------
They prove the module's own behaviour: bounded scans, failure isolation, no
sensitive/private data in the log lines, a strictly read-only source probe, and
a sampler that stops promptly.  They do NOT prove anything about yt-dlp's real
cache directory, the real contents of its source, Deno's output, or the cause of
the production idle-memory growth: all of that needs the Render run.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import MagicMock, patch

for _mod_name in ["loguru"]:
    if _mod_name not in sys.modules:
        _m = types.ModuleType(_mod_name)
        _m.logger = MagicMock()  # type: ignore[attr-defined]
        sys.modules[_mod_name] = _m

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.infrastructure import diagnostics as d  # noqa: E402

_SENTINELS = {
    "BOT_TOKEN": "123456:SECRET-BOT-TOKEN-XYZ",
    "ASSISTANT_SESSION": "SESSION-STRING-ABC123",
    "MONGO_URI": "mongodb://user:PASSWORD-QQQ@host/db",
    "API_HASH": "APIHASH-DEADBEEF",
}


class _Rec:
    """Records loguru-style ``{}`` log calls as formatted strings."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def _add(self, level: str, msg: str, *a, **k) -> None:
        try:
            text = msg.format(*a)
        except Exception:
            text = msg
        self.lines.append((level, text))

    def info(self, msg, *a, **k): self._add("info", msg, *a)
    def warning(self, msg, *a, **k): self._add("warning", msg, *a)
    def error(self, msg, *a, **k): self._add("error", msg, *a)
    def debug(self, msg, *a, **k): self._add("debug", msg, *a)

    def text(self) -> str:
        return "\n".join(t for _, t in self.lines)


def _read(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


def _run(coro):
    return asyncio.run(coro)


class TestProcReaders(unittest.TestCase):
    def test_status_and_smaps_parse_fake_files(self):
        with tempfile.TemporaryDirectory() as td:
            st = os.path.join(td, "status")
            with open(st, "w") as f:
                f.write("Name:\tpython\nVmRSS:\t   2048 kB\nThreads:\t7\n")
            sm = os.path.join(td, "smaps_rollup")
            with open(sm, "w") as f:
                f.write(
                    "00400000-ffffffff ---p 00000000 00:00 0 [rollup]\n"
                    "Rss:                1024 kB\nPss:                 900 kB\n"
                    "Pss_Anon:            700 kB\nPss_File:            200 kB\n"
                    "Private_Dirty:       600 kB\nAnonymous:           800 kB\n"
                    "Swap:                  0 kB\nReferenced:        1 kB\n"
                )
            self.assertEqual(d.read_proc_status(st), {"VmRSS_kb": 2048, "Threads": 7})
            got = d.read_smaps_rollup(sm)
            self.assertEqual(got["Rss"], 1024)
            self.assertEqual(got["Pss_Anon"], 700)
            self.assertNotIn("Referenced", got)

    def test_missing_or_garbage_files_give_empty(self):
        self.assertEqual(d.read_proc_status("/nonexistent/x"), {})
        self.assertEqual(d.read_smaps_rollup("/nonexistent/x"), {})
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "bad")
            with open(p, "w") as f:
                f.write("Rss: notanumber kB\n")
            self.assertEqual(d.read_smaps_rollup(p), {})

    @unittest.skipUnless(os.path.exists("/proc/self/status"), "needs /proc")
    def test_real_proc_status_has_rss_and_threads(self):
        st = d.read_proc_status()
        self.assertGreater(st.get("VmRSS_kb", 0), 0)
        self.assertGreaterEqual(st.get("Threads", 0), 1)


class TestVersions(unittest.TestCase):
    def test_package_version_missing(self):
        self.assertEqual(d.package_version("definitely-not-installed-xyz"),
                         "<not installed>")

    def test_package_version_present(self):
        with patch.object(d.importlib.metadata, "version", return_value="1.2.3"):
            self.assertEqual(d.package_version("yt-dlp"), "1.2.3")

    def test_deno_not_found(self):
        with patch.object(d.shutil, "which", return_value=None):
            self.assertEqual(d.deno_version(), "<deno not found>")

    def test_deno_first_line_only_and_minimal_env(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen["env"] = kw["env"]
            seen["cmd"] = cmd
            return subprocess.CompletedProcess(
                cmd, 0, b"deno 2.9.8 (stable)\nv8 13.0\ntypescript 5.6\n", b"")

        env = dict(_SENTINELS, DENO_V8_FLAGS="--max-semi-space-size=2",
                   PATH="/usr/bin", HOME="/home/x")
        with patch.dict(os.environ, env, clear=True), \
             patch.object(d.shutil, "which", return_value="/usr/local/bin/deno"), \
             patch.object(d.subprocess, "run", side_effect=fake_run):
            out = d.deno_version()
        self.assertEqual(out, "deno 2.9.8 (stable)")
        self.assertEqual(seen["cmd"], ["/usr/local/bin/deno", "--version"])
        self.assertEqual(set(seen["env"]),
                         {"PATH", "HOME", "DENO_NO_UPDATE_CHECK"})
        self.assertNotIn("DENO_V8_FLAGS", seen["env"])

    def test_deno_timeout_error_and_exit_code(self):
        with patch.object(d.shutil, "which", return_value="/x/deno"):
            with patch.object(d.subprocess, "run",
                              side_effect=subprocess.TimeoutExpired("deno", 5)):
                self.assertEqual(d.deno_version(), "<timeout>")
            with patch.object(d.subprocess, "run", side_effect=OSError("boom")):
                self.assertEqual(d.deno_version(), "<error>")
            with patch.object(d.subprocess, "run",
                              return_value=subprocess.CompletedProcess([], 3, b"", b"")):
                self.assertEqual(d.deno_version(), "<exit 3>")


class TestCacheDir(unittest.TestCase):
    def test_resolution_rule(self):
        self.assertEqual(
            d.resolve_ytdlp_cache_dir({"XDG_CACHE_HOME": "/c"}, home="/h"),
            os.path.join("/c", "yt-dlp"))
        self.assertEqual(
            d.resolve_ytdlp_cache_dir({}, home="/home/botuser"),
            os.path.join("/home/botuser", ".cache", "yt-dlp"))
        self.assertEqual(
            d.resolve_ytdlp_cache_dir({"XDG_CACHE_HOME": ""}, home="/h"),
            os.path.join("/h", ".cache", "yt-dlp"))

    def test_scan_counts_files_and_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "a", "b"))
            for rel, n in (("x.json", 10), ("a/y.json", 20), ("a/b/z.json", 30)):
                with open(os.path.join(td, rel), "wb") as f:
                    f.write(b"0" * n)
            s = d.scan_cache_dir(td)
            self.assertTrue(s.exists)
            self.assertEqual((s.files, s.dirs, s.total_bytes), (3, 2, 60))
            self.assertFalse(s.truncated)

    def test_scan_missing_dir_reports_creatable_via_parent(self):
        with tempfile.TemporaryDirectory() as td:
            s = d.scan_cache_dir(os.path.join(td, "no", "such", "yt-dlp"))
            self.assertFalse(s.exists)
            self.assertEqual((s.files, s.total_bytes), (0, 0))
            self.assertTrue(s.writable)       # nearest existing parent is writable
            with patch.object(d.os, "access", return_value=False):
                s2 = d.scan_cache_dir(os.path.join(td, "no", "such", "yt-dlp"))
            self.assertFalse(s2.writable)

    def test_scan_existing_dir_not_writable(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(d.os, "access", return_value=False):
                self.assertFalse(d.scan_cache_dir(td).writable)

    def test_scan_entry_bound(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(20):
                open(os.path.join(td, f"f{i}"), "w").close()
            s = d.scan_cache_dir(td, max_entries=5)
            self.assertTrue(s.truncated)
            self.assertEqual(s.reason, "entries")
            self.assertLessEqual(s.files, 5)

    def test_scan_time_bound(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(10):
                open(os.path.join(td, f"f{i}"), "w").close()
            ticks = iter(range(0, 1000))
            s = d.scan_cache_dir(td, max_seconds=2.5, clock=lambda: next(ticks))
            self.assertTrue(s.truncated)
            self.assertEqual(s.reason, "time")

    def test_scan_does_not_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as outside, \
             tempfile.TemporaryDirectory() as td:
            with open(os.path.join(outside, "big"), "wb") as f:
                f.write(b"0" * 1000)
            os.symlink(outside, os.path.join(td, "link"))
            os.symlink(os.path.join(outside, "big"), os.path.join(td, "flink"))
            s = d.scan_cache_dir(td)
            self.assertEqual((s.files, s.dirs, s.total_bytes), (0, 0, 0))

    def test_scan_result_carries_no_file_names(self):
        with tempfile.TemporaryDirectory() as td:
            open(os.path.join(td, "PRIVATE-NAME.json"), "w").close()
            s = d.scan_cache_dir(td)
            self.assertNotIn("PRIVATE-NAME", repr(s))


class TestSourceProbe(unittest.TestCase):
    def _pkg(self, td, body, name="ejs.py"):
        root = os.path.join(td, "yt_dlp", "extractor", "youtube", "jsc", "_builtin")
        os.makedirs(root)
        path = os.path.join(root, name)
        with open(path, "w") as f:
            f.write(body)
        return os.path.join(td, "yt_dlp"), path

    _BODY = (
        "class EJSBaseJCP:\n"
        "    # cache is disabled until X is fixed\n"
        "    _ENABLE_PREPROCESSED_PLAYER_CACHE = False\n"
        "    def run(self):\n"
        "        pass\n"
    )

    def test_reports_file_sha_and_context_and_is_read_only(self):
        with tempfile.TemporaryDirectory() as td:
            pkg, path = self._pkg(td, self._BODY)
            before = (_read(path, "rb"), os.stat(path).st_mtime_ns)
            mods_before = set(sys.modules)
            out = d.probe_preprocessed_cache_switch(package_dir=pkg)
            after = (_read(path, "rb"), os.stat(path).st_mtime_ns)
            self.assertEqual(before, after)                     # file untouched
            self.assertEqual(set(sys.modules), mods_before)      # nothing imported
            joined = "\n".join(out)
            self.assertIn(os.path.join("extractor", "youtube", "jsc", "_builtin", "ejs.py"), joined)
            self.assertIn(hashlib.sha256(self._BODY.encode()).hexdigest(), joined)
            self.assertIn("_ENABLE_PREPROCESSED_PLAYER_CACHE = False", joined)
            self.assertIn("cache is disabled until X is fixed", joined)
            self.assertNotIn(td, joined)                         # package-relative path

    def test_not_found_variants(self):
        with tempfile.TemporaryDirectory() as td:
            pkg, _ = self._pkg(td, "x = 1\n")
            self.assertIn("not found", d.probe_preprocessed_cache_switch(package_dir=pkg)[0])
        with tempfile.TemporaryDirectory() as td:
            self.assertIn("not found",
                          d.probe_preprocessed_cache_switch(package_dir=td)[0])
        with patch.object(d, "_find_package_dir", return_value=None):
            self.assertEqual(d.probe_preprocessed_cache_switch(),
                             ["yt_dlp package not found"])

    def test_bounds_match_count_line_length_and_time(self):
        body = "".join(f"A = {d._SWITCH_NAME}  # {'x' * 500}\n" for _ in range(10))
        with tempfile.TemporaryDirectory() as td:
            pkg, _ = self._pkg(td, body)
            out = d.probe_preprocessed_cache_switch(package_dir=pkg)
            self.assertEqual(sum(1 for ln in out if ln.startswith("match ")),
                             d.SOURCE_PROBE_MAX_MATCHES)
            self.assertIn("more matches omitted", out)
            self.assertTrue(all(len(ln) <= d.SOURCE_PROBE_MAX_LINE_CHARS + 16
                                for ln in out if ln.startswith("  ")))
            ticks = iter(range(0, 1000))
            out2 = d.probe_preprocessed_cache_switch(
                package_dir=pkg, clock=lambda: next(ticks) * 10.0)
            self.assertIn("probe truncated (file/time bound)", out2)

    def test_skips_oversize_files(self):
        with tempfile.TemporaryDirectory() as td:
            pkg, _ = self._pkg(td, self._BODY)
            with patch.object(d, "SOURCE_PROBE_MAX_FILE_BYTES", 10):
                out = d.probe_preprocessed_cache_switch(package_dir=pkg)
            self.assertIn("not found", out[0])


class TestStartupSnapshot(unittest.TestCase):
    def test_lines_contain_all_sections_and_no_filenames_or_secrets(self):
        with tempfile.TemporaryDirectory() as cache_home:
            cdir = os.path.join(cache_home, "yt-dlp")
            os.makedirs(cdir)
            open(os.path.join(cdir, "SECRET-CACHE-FILE.json"), "w").close()
            env = dict(_SENTINELS, XDG_CACHE_HOME=cache_home, PATH="/usr/bin", HOME="/h")
            with patch.dict(os.environ, env, clear=True), \
                 patch.object(d, "deno_version", return_value="deno 9.9.9"), \
                 patch.object(d, "probe_preprocessed_cache_switch",
                              return_value=["file=a/b.py sha256=ab"]):
                lines = d.collect_startup_lines()
        text = "\n".join(lines)
        for label in ("yt-dlp:", "yt-dlp-ejs:", "deno: deno 9.9.9", "yt-dlp cache: path=",
                      "preprocessed-player switch: file=a/b.py"):
            self.assertIn(label, text)
        self.assertIn("files=1", text)
        self.assertNotIn("SECRET-CACHE-FILE", text)
        for v in _SENTINELS.values():
            self.assertNotIn(v, text)

    def test_one_failing_probe_does_not_hide_the_others(self):
        with patch.object(d, "deno_version", side_effect=RuntimeError("x")), \
             patch.object(d, "probe_preprocessed_cache_switch",
                          side_effect=RuntimeError("y")):
            lines = d.collect_startup_lines()
        text = "\n".join(lines)
        self.assertIn("deno: <probe failed: RuntimeError>", text)
        self.assertIn("preprocessed-player switch: <probe failed: RuntimeError>", text)
        self.assertIn("yt-dlp cache: path=", text)
        self.assertIn("yt-dlp:", text)

    def test_log_startup_never_raises_and_times_out(self):
        rec = _Rec()
        release = __import__("threading").Event()

        def slow():
            release.wait(5)
            return ["x"]

        try:
            with patch.object(d, "logger", rec), \
                 patch.object(d, "collect_startup_lines", side_effect=slow):
                t0 = time.monotonic()
                _run(d.log_startup_diagnostics(timeout=0.2))
                self.assertLess(time.monotonic() - t0, 2.0)
            self.assertIn("timed out", rec.text())
        finally:
            release.set()

    def test_log_startup_isolates_exceptions(self):
        rec = _Rec()
        with patch.object(d, "logger", rec), \
             patch.object(d, "collect_startup_lines", side_effect=ValueError("no")):
            _run(d.log_startup_diagnostics())
        self.assertIn("snapshot failed: ValueError", rec.text())

    def test_log_startup_emits_prefixed_lines(self):
        rec = _Rec()
        with patch.object(d, "logger", rec), \
             patch.object(d, "collect_startup_lines", return_value=["a: 1", "b: 2"]):
            _run(d.log_startup_diagnostics())
        txt = rec.text()
        self.assertIn("[DIAG][STARTUP] a: 1", txt)
        self.assertIn("[DIAG][STARTUP] b: 2", txt)


class TestIdleFormat(unittest.TestCase):
    def test_line_fields_and_task_note(self):
        line = d.format_idle_sample(
            uptime_sec=125.9, sample_no=3, skipped=2, task_count=9,
            status={"VmRSS_kb": 2048, "Threads": 11},
            smaps={"Rss": 1024, "Pss": 512, "Pss_Anon": 256, "Pss_File": 256,
                   "Private_Dirty": 128, "Anonymous": 64, "Swap": 0},
            py_threads=4)
        for frag in ("n=3", "up=125s", "rss=2.0MB", "pss=0.5 ", "threads_py=4",
                     "threads_os=11", "tasks=9(incl. sampler)", "skipped_since_last=2"):
            self.assertIn(frag, line)

    def test_missing_data_is_na_not_exception(self):
        line = d.format_idle_sample(1, 1, 0, 1, status={}, smaps={}, py_threads=1)
        self.assertIn("rss=n/aMB", line)
        self.assertIn("threads_os=n/a", line)

    def test_line_holds_only_numbers_no_env_values(self):
        with patch.dict(os.environ, _SENTINELS):
            line = d.format_idle_sample(5, 1, 0, 2)
        for v in _SENTINELS.values():
            self.assertNotIn(v, line)


class TestSampler(unittest.TestCase):
    def test_sample_once_logs_and_resets_skipped(self):
        rec = _Rec()
        flag = {"busy": True}

        async def go():
            s = d.IdleSampler(resolve_probe=lambda: flag["busy"])
            s.sample_once()                  # skipped (resolve running)
            s.sample_once()                  # skipped
            self.assertEqual(rec.lines, [])
            flag["busy"] = False
            s.sample_once()
            return s

        with patch.object(d, "logger", rec):
            s = _run(go())
        txt = rec.text()
        self.assertIn("[DIAG][IDLE] n=1", txt)
        self.assertIn("skipped_since_last=2", txt)
        self.assertEqual(s._skipped, 0)

    def test_probe_and_format_failures_are_isolated(self):
        rec = _Rec()

        def boom():
            raise RuntimeError("probe broke")

        async def go():
            d.IdleSampler(resolve_probe=boom).sample_once()
            s2 = d.IdleSampler(resolve_probe=lambda: False)
            with patch.object(d, "format_idle_sample", side_effect=OSError("x")):
                s2.sample_once()

        with patch.object(d, "logger", rec):
            _run(go())                       # must not raise
        self.assertIn("sample failed: RuntimeError", rec.text())
        self.assertIn("sample failed: OSError", rec.text())

    def test_task_count_includes_sampler_itself(self):
        captured = {}

        async def go():
            s = d.IdleSampler(interval_sec=3600, resolve_probe=lambda: False)
            with patch.object(d, "format_idle_sample",
                              side_effect=lambda **kw: captured.setdefault(
                                  "tasks", kw["task_count"]) and "x"):
                s.start()
                await asyncio.sleep(0.05)
                await s.stop()

        with patch.object(d, "logger", _Rec()):
            _run(go())
        self.assertGreaterEqual(captured["tasks"], 2)   # main task + sampler task

    def test_first_sample_immediate_then_waits_interval(self):
        rec = _Rec()

        async def go():
            s = d.IdleSampler(interval_sec=3600, resolve_probe=lambda: False)
            s.start()
            await asyncio.sleep(0.05)
            n = sum(1 for _, t in rec.lines if "[DIAG][IDLE]" in t)
            await s.stop()
            return n

        with patch.object(d, "logger", rec):
            self.assertEqual(_run(go()), 1)

    def test_periodic_samples_with_short_interval(self):
        rec = _Rec()

        async def go():
            s = d.IdleSampler(interval_sec=0.05, resolve_probe=lambda: False)
            s.start()
            await asyncio.sleep(0.35)
            await s.stop()

        with patch.object(d, "logger", rec):
            _run(go())
        self.assertGreaterEqual(sum("[DIAG][IDLE]" in t for _, t in rec.lines), 3)

    def test_stop_is_prompt_with_long_interval(self):
        async def go():
            s = d.IdleSampler(interval_sec=3600, resolve_probe=lambda: False)
            s.start()
            await asyncio.sleep(0.02)
            t0 = time.monotonic()
            await s.stop()
            return time.monotonic() - t0, s._task

        with patch.object(d, "logger", _Rec()):
            elapsed, task = _run(go())
        self.assertLess(elapsed, 1.5)
        self.assertIsNone(task)

    def test_shutdown_event_ends_sampler_without_stop(self):
        async def go():
            ev = asyncio.Event()
            s = d.IdleSampler(interval_sec=3600, shutdown_event=ev,
                              resolve_probe=lambda: False)
            s.start()
            task = s._task
            await asyncio.sleep(0.02)
            ev.set()
            await asyncio.wait({task}, timeout=1.0)
            return task.done()

        with patch.object(d, "logger", _Rec()):
            self.assertTrue(_run(go()))

    def test_does_not_start_loop_when_shutdown_already_set(self):
        rec = _Rec()

        async def go():
            ev = asyncio.Event()
            ev.set()
            s = d.IdleSampler(interval_sec=3600, shutdown_event=ev,
                              resolve_probe=lambda: False)
            s.start()
            await asyncio.wait({s._task}, timeout=1.0)

        with patch.object(d, "logger", rec):
            _run(go())
        self.assertNotIn("[DIAG][IDLE] n=", rec.text())

    def test_no_leftover_tasks_after_stop_or_shutdown(self):
        async def go():
            ev = asyncio.Event()
            s = d.IdleSampler(interval_sec=3600, shutdown_event=ev,
                              resolve_probe=lambda: False)
            s.start()
            await asyncio.sleep(0.05)
            await s.stop()
            await asyncio.sleep(0.05)
            left1 = len(asyncio.all_tasks())
            s2 = d.IdleSampler(interval_sec=3600, shutdown_event=ev,
                               resolve_probe=lambda: False)
            s2.start()
            await asyncio.sleep(0.05)
            ev.set()
            await asyncio.sleep(0.1)
            return left1, len(asyncio.all_tasks())

        with patch.object(d, "logger", _Rec()):
            left1, left2 = _run(go())
        self.assertEqual(left1, 1)   # only the test's own main task remains
        self.assertEqual(left2, 1)

    def test_default_resolve_probe_reflects_semaphore_and_survives_errors(self):
        async def go():
            from app.search import resolver
            self.assertFalse(d._resolve_in_progress())
            async with resolver._RESOLVE_SEMAPHORE:
                self.assertTrue(d._resolve_in_progress())

        _run(go())
        with patch.dict(sys.modules, {"app.search": None}):
            self.assertFalse(d._resolve_in_progress())   # import failure → False


class TestHandle(unittest.TestCase):
    def test_start_returns_immediately_and_stop_cleans_up(self):
        release = __import__("threading").Event()

        def slow():
            release.wait(5)
            return []

        async def go():
            ev = asyncio.Event()
            t0 = time.monotonic()
            h = d.start_diagnostics(ev, interval_sec=3600)
            started_in = time.monotonic() - t0
            await asyncio.sleep(0.05)
            await h.stop()
            return started_in, h

        try:
            with patch.object(d, "logger", _Rec()), \
                 patch.object(d, "collect_startup_lines", side_effect=slow), \
                 patch.object(d, "_resolve_in_progress", return_value=False):
                started_in, h = _run(go())
        finally:
            release.set()
        self.assertLess(started_in, 0.5)         # never waits for the snapshot
        self.assertIsNone(h.sampler)
        self.assertIsNone(h.startup_task)

    def test_start_failure_returns_none(self):
        rec = _Rec()

        async def go():
            with patch.object(d, "logger", rec), \
                 patch.object(d.asyncio, "create_task", side_effect=RuntimeError("x")):
                return d.start_diagnostics()

        self.assertIsNone(_run(go()))
        self.assertIn("could not start", rec.text())


class TestStaticGuarantees(unittest.TestCase):
    _SRC = os.path.join(os.path.dirname(__file__), "..", "app",
                        "infrastructure", "diagnostics.py")
    _LIFE = os.path.join(os.path.dirname(__file__), "..", "app", "bootstrap",
                         "lifecycle.py")

    def test_module_does_no_heap_tracing_and_imports_no_yt_dlp(self):
        src = _read(self._SRC)
        self.assertNotIn("import tracemalloc", src)
        self.assertNotIn("import yt_dlp", src)
        self.assertNotIn("from yt_dlp", src)
        self.assertNotIn("pyrogram", src.replace("Pyrogram peer caches", ""))
        self.assertNotIn("setattr(", src)

    def test_module_never_opens_files_for_writing(self):
        src = _read(self._SRC)
        for bad in ('"w"', "'w'", '"a"', "'a'", '"wb"', "'wb'", "os.remove",
                    "os.unlink", "shutil.rmtree", "os.makedirs", ".write("):
            self.assertNotIn(bad, src)

    def test_lifecycle_wiring_is_minimal_and_ordered(self):
        src = _read(self._LIFE)
        self.assertEqual(src.count("start_diagnostics("), 1)
        self.assertEqual(src.count("self._diag.stop()"), 1)
        self.assertLess(src.index("self._diag.stop()"),
                        src.index("_shutdown.stop_voice_chat"))
        self.assertLess(src.index('log_cgroup_only("STARTUP_CGROUP")'),
                        src.index("start_diagnostics("))


if __name__ == "__main__":
    unittest.main()
