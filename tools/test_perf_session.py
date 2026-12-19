#!/usr/bin/env python3
"""Collector regressions without a client: python3 tools/test_perf_session.py."""

import importlib.util
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

SPEC = importlib.util.spec_from_file_location("perf_session", Path(__file__).with_name("perf-session.py"))
perf = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(perf)


def entry(seq, milliseconds):
    return {"seq": seq, "call_id": seq, "capture_id": 7, "monotonic_ns": int(milliseconds * 1e6),
            "tid": 42, "backend": "vulkan", "phase": "entry", "result": None}


class FrameSocket:
    def __init__(self, clock_errors=2):
        self.events = [entry(i, i * 16) for i in range(1, 6)]
        self.commands = []
        self.clock_errors = clock_errors

    def send(self, command):
        self.commands.append(command)
        reply = {"capture_id": 7, "cursor": 5, "dropped": 4, "clock_errors": self.clock_errors}
        if command.startswith("frames read "):
            cursor = int(command.split()[2])
            batch = self.events[cursor:cursor + 2]
            reply.update(events=batch, next_cursor=cursor + len(batch), latest_cursor=5, lost=0)
        return json.dumps(reply)


class Clock:
    def __init__(self, on_sleep=None):
        self.ns = 0
        self.on_sleep = on_sleep

    def now(self):
        return self.ns

    def sleep(self, seconds):
        self.ns += round(seconds * 1e9)
        if self.on_sleep:
            self.on_sleep(self.ns)


class SetupTest(unittest.TestCase):
    HOME = "[roblox] datamodel notification: HOME_PAGE_INTERACTIVE \n"
    ENGINE = "[roblox] engine initialised\n"
    ROUTER = "[roblox] app ready: PlatformAccountRouter\n"
    HOME_SCREEN = "[roblox] app ready: Home\n"
    FINAL_HOME = ENGINE + ROUTER + HOME_SCREEN

    def test_incomplete_and_similar_markers_do_not_advance_readiness(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client.log"
            path.write_text("[roblox] app ready: Home\nlog mentions HOME_PAGE_INTERACTIVE\n"
                            "[roblox] datamodel notification: HOME_PAGE_INTERACTIVE")
            cursor, markers = perf.readiness_markers(path, 0)
            self.assertEqual([(m["kind"], m.get("screen")) for m in markers], [("app_ready", "Home")])
            self.assertLess(cursor, path.stat().st_size)
            with path.open("a") as log:
                log.write(" \n[roblox] game loaded: place 0\n")
            cursor, markers = perf.readiness_markers(path, cursor)
            self.assertEqual([m["kind"] for m in markers], ["home_interactive", "place_loaded"])
            self.assertEqual(markers[1]["place"], 0)
            self.assertEqual(cursor, path.stat().st_size)

    def test_join_waits_for_home_and_accepts_callback_during_rpc(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client.log"
            path.write_text(self.FINAL_HOME + "[roblox] game loaded: place 42\n")

            def home_ready(ns):
                if ns == 100_000_000:
                    with path.open("a") as log:
                        log.write(self.HOME)

            clock = Clock(home_ready)
            client = perf.MCP.Cordial("/test-only/devctl.sock")
            wire = Mock()
            wire.recv.return_value = b"ok joinplace queued for the looper\n"

            def join(command):
                self.assertEqual(command, b"joinplace 42\n")
                self.assertEqual(clock.ns, 100_000_000)
                with path.open("a") as log:
                    log.write("[roblox] gameLoadedCallback: place 42\n")
                clock.ns += 5_000_000

            wire.sendall.side_effect = join
            state = {}
            with patch.object(perf.time, "monotonic_ns", clock.now), patch.object(perf.time, "sleep", clock.sleep), \
                    patch.object(client, "find_socket", return_value="/test-only/devctl.sock"), \
                    patch.object(perf.MCP.socket, "socket", return_value=wire):
                perf.prepare_late_join(client, path, 42, 1, lambda: True, state)
            self.assertEqual(state["stage"], "requested_place_loaded")
            self.assertEqual(len(state["loaded_callbacks"]), 1)
            self.assertGreaterEqual(state["loaded_callbacks"][0]["log_offset"], state["request"]["log_offset"])
            self.assertLess(state["request"]["before_ns"], state["request"]["after_ns"])
            self.assertFalse(state["active_match_verified"])

    def test_preexisting_zero_and_other_place_callbacks_cannot_satisfy_join(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client.log"
            path.write_text(self.FINAL_HOME + self.HOME + "[roblox] game loaded: place 42\n")
            client = Mock()

            def join(command, timeout):
                with path.open("a") as log:
                    log.write("[roblox] game loaded: place 0\n[roblox] game loaded: place 99\n")
                return "joinplace queued for the looper"

            client.send.side_effect = join
            state, clock = {}, Clock()
            with patch.object(perf.time, "monotonic_ns", clock.now), patch.object(perf.time, "sleep", clock.sleep):
                with self.assertRaisesRegex(RuntimeError, "timeout.*waiting_requested_place"):
                    perf.prepare_late_join(client, path, 42, .3, lambda: True, state)
            self.assertEqual([m["place"] for m in state["loaded_callbacks"]], [99])
            self.assertEqual(clock.ns, 300_000_000)

    def test_no_home_marker_times_out_without_sending_join(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client.log"
            path.write_text(self.FINAL_HOME)
            client, state, clock = Mock(), {}, Clock()
            with patch.object(perf.time, "monotonic_ns", clock.now), patch.object(perf.time, "sleep", clock.sleep):
                with self.assertRaisesRegex(RuntimeError, "timeout.*waiting_home_interactive"):
                    perf.prepare_late_join(client, path, 42, .2, lambda: True, state)
            client.send.assert_not_called()

    def test_rejected_request_does_not_retain_reply_or_start_waiting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client.log"
            path.write_text(self.FINAL_HOME + self.HOME)
            client = perf.MCP.Cordial("/test-only/devctl.sock")
            wire = Mock()
            wire.recv.return_value = b"err joinplace: private reply text\n"
            state = {}
            with patch.object(client, "find_socket", return_value="/test-only/devctl.sock"), \
                    patch.object(perf.MCP.socket, "socket", return_value=wire):
                with self.assertRaisesRegex(RuntimeError, "request failed") as failure:
                    perf.prepare_late_join(client, path, 42, 1, lambda: True, state)
            self.assertFalse(state["request"]["accepted"])
            self.assertNotIn("private reply text", str(failure.exception) + json.dumps(state))

    def test_provisional_interactivity_does_not_join_before_replacement_shell(self):
        # The failed rtprio-zero diagnostic emitted router, Home and
        # interactivity before native initialisation, with no later router.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client.log"
            path.write_text(self.ROUTER + self.HOME_SCREEN + self.HOME + self.ENGINE)
            state, client, clock = {}, Mock(), Clock()
            with patch.object(perf.time, "monotonic_ns", clock.now), patch.object(perf.time, "sleep", clock.sleep):
                with self.assertRaisesRegex(RuntimeError, "timeout.*waiting_replacement_router"):
                    perf.prepare_late_join(client, path, 42, .2, lambda: True, state)
            client.send.assert_not_called()
            self.assertIn("home_interactive", state)
            self.assertNotIn("replacement_home", state)

    def test_earlier_interactivity_survives_engine_initialisation_and_replacement(self):
        # Successful controls have one interactive notification before engine
        # initialisation, then replacement router and Home without repeating it.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client.log"
            path.write_text(self.ROUTER + self.HOME_SCREEN + self.HOME)

            def replacement(ns):
                with path.open("a") as log:
                    if ns == 100_000_000:
                        log.write(self.ENGINE + self.HOME_SCREEN)
                    elif ns == 200_000_000:
                        log.write(self.ROUTER)
                    elif ns == 300_000_000:
                        log.write(self.HOME_SCREEN)

            clock, client, state = Clock(replacement), Mock(), {}

            def join(command, timeout):
                self.assertEqual(clock.ns, 300_000_000)
                with path.open("a") as log:
                    log.write("[roblox] game loaded: place 42\n")
                return "joinplace queued for the looper"

            client.send.side_effect = join
            with patch.object(perf.time, "monotonic_ns", clock.now), patch.object(perf.time, "sleep", clock.sleep):
                perf.prepare_late_join(client, path, 42, 1, lambda: True, state)
            self.assertEqual(state["stage"], "requested_place_loaded")
            self.assertLess(state["home_interactive"]["log_offset"], state["engine_initialised"]["log_offset"])
            self.assertLess(state["engine_initialised"]["log_offset"], state["replacement_router"]["log_offset"])
            self.assertLess(state["replacement_router"]["log_offset"], state["replacement_home"]["log_offset"])

    def test_a_later_router_or_landing_invalidates_home_before_dispatch(self):
        for later in (self.ROUTER, "[roblox] app ready: Landing\n"):
            with self.subTest(later=later), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "client.log"
                path.write_text(self.HOME + self.FINAL_HOME + later)
                state, client, clock = {}, Mock(), Clock()
                with patch.object(perf.time, "monotonic_ns", clock.now), patch.object(perf.time, "sleep", clock.sleep):
                    with self.assertRaisesRegex(RuntimeError, "timeout.*waiting_replacement_home"):
                        perf.prepare_late_join(client, path, 42, .2, lambda: True, state)
                client.send.assert_not_called()

    def test_dead_client_fails_setup_immediately(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client.log"
            path.write_text(self.HOME)
            client = Mock()
            with self.assertRaisesRegex(RuntimeError, "client exited"):
                perf.prepare_late_join(client, path, 42, 1, lambda: False, {})
            client.send.assert_not_called()


class TelemetryTest(unittest.TestCase):
    def test_memory_cadence_keeps_fast_process_samples_and_resets_for_new_pid(self):
        clock, reads = Clock(), []

        def read(path):
            reads.append(path)
            if path.endswith("/smaps_rollup"):
                return "Rss: 1024 kB\nPss: 512 kB\nPrivate_Clean: 10 kB\nPrivate_Dirty: 20 kB\nPrivate_Hugetlb: 0 kB\n"
            if path.endswith("/timerslack_ns"):
                return {"error": 1, "message": "Operation not permitted"}
            return "read_bytes: 0\nwrite_bytes: 0\n"

        with tempfile.TemporaryDirectory() as directory:
            telemetry = perf.Telemetry(Path(directory), .1, enabled=False, memory_period=1)
            telemetry.pid = 42
            with patch.object(perf.time, "monotonic_ns", clock.now), patch.object(perf, "read", read), \
                    patch.object(perf, "proc_stat", side_effect=lambda _: {"rss_pages": clock.ns + 1}) as stat, \
                    patch.object(perf.os, "listdir", return_value=[]), \
                    patch.object(telemetry, "system_sample", return_value={}), \
                    patch.object(telemetry, "drm_sample", return_value={}):
                first = telemetry.sample()
                clock.ns = 100_000_000
                fast = telemetry.sample()
                clock.ns = 1_000_000_000
                next_memory = telemetry.sample()
                telemetry.pid = 43
                clock.ns = 1_100_000_000
                new_pid = telemetry.sample()
            self.assertEqual(stat.call_count, 4)
            self.assertEqual(fast["process"]["rss_pages"], 100_000_001)
            self.assertTrue(first["memory_sampled"])
            self.assertFalse(fast["memory_sampled"])
            self.assertEqual(telemetry.memory_mode, "periodic")
            self.assertEqual(fast["memory_kib"], first["memory_kib"])
            self.assertEqual(fast["memory_sample_end_ns"], first["memory_sample_end_ns"])
            self.assertEqual(fast["memory_sample_ns"], first["memory_sample_ns"])
            self.assertEqual(fast["memory_age_ns"], 100_000_000)
            self.assertTrue(next_memory["memory_sampled"])
            self.assertTrue(new_pid["memory_sampled"])
            self.assertEqual(first["memory_kib"]["Uss"], 30)
            self.assertEqual(reads.count("/proc/42/smaps_rollup"), 2)
            self.assertEqual(reads.count("/proc/42/timerslack_ns"), 1)
            self.assertEqual(reads.count("/proc/43/timerslack_ns"), 1)
            self.assertTrue(fast["timerslack_cached_unavailable"])
            self.assertEqual(fast["timerslack_probe_ns"], first["timerslack_probe_ns"])


    def test_disabled_smaps_keeps_other_telemetry_and_cannot_expose_cached_memory(self):
        clock = Clock()
        sensor = "/test-only/temperature"
        reads = {
            sensor: "42000",
            "/proc/stat": "cpu 1 2 3 4\nctxt 10\n",
            "/proc/vmstat": "pgmajfault 7\npswpout 2\n",
            "/proc/meminfo": "MemAvailable: 8192 kB\n",
            "/proc/diskstats": "",
            "/proc/42/io": "read_bytes: 7\nwrite_bytes: 11\n",
            "/proc/42/timerslack_ns": "50000",
            "/proc/42/task/42/sched": "se.sum_exec_runtime: 3\n",
            "/proc/42/task/42/wchan": "futex_wait",
            "/proc/42/fdinfo/5": "drm-driver: i915\ndrm-pdev: 0000:00:02.0\n"
                                  "drm-client-id: 7\ndrm-engine-render: 42 ns\n",
        }
        for resource in ("cpu", "memory", "io"):
            reads[f"/proc/pressure/{resource}"] = "some avg10=0.00 total=3\n"
        directories = {"/proc/42/task": ["42"], "/proc/42/fd": ["5"]}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(perf.glob, "glob", return_value=[]), \
                patch.object(perf, "read", side_effect=reads.__getitem__) as read, \
                patch.object(perf, "proc_stat", side_effect=lambda _: {"rss_pages": clock.ns + 1}) as stat, \
                patch.object(perf.os, "listdir", side_effect=directories.__getitem__), \
                patch.object(perf.os, "readlink", return_value="/dev/dri/renderD128"), \
                patch.object(perf.os, "sched_getaffinity", return_value={0, 1}), \
                patch.object(perf.time, "monotonic_ns", clock.now):
            telemetry = perf.Telemetry(Path(directory), .1, smaps_enabled=False)
            telemetry.pid = 42
            telemetry.paths = [sensor]
            telemetry._sensor_cost = {sensor: {"count": 0, "total_ns": 0, "max_ns": 0}}
            telemetry._memory = {"Pss": 512, "Uss": 30}
            telemetry._memory_pid = 42
            telemetry._memory_sample_ns = 0
            telemetry._memory_sample_end_ns = 0
            rows = [telemetry.sample()]
            clock.ns = 2_000_000_000
            rows.append(telemetry.sample())
            self.assertTrue(telemetry.enabled)
            self.assertEqual(telemetry.memory_mode, "disabled")
            self.assertEqual(rows[-1]["process"]["rss_pages"], 2_000_000_001)
            self.assertEqual(stat.call_count, 4)
            self.assertFalse(any(c.args[0].endswith("/smaps_rollup") for c in read.call_args_list))
            for row in rows:
                self.assertFalse(row["memory_sampled"])
                for field in ("memory_kib", "memory_sample_ns", "memory_sample_end_ns", "memory_age_ns"):
                    self.assertIsNone(row[field])
                self.assertNotIn("smaps_rollup", row["stages"])
                self.assertEqual(row["read_errors"], {})
                self.assertEqual(row["sensors"][sensor], 42000)
                self.assertEqual(row["system"]["vmstat"]["pgmajfault"], 7)
                self.assertEqual(row["system"]["meminfo_kib"]["MemAvailable"], 8192)
                self.assertEqual(row["system"]["pressure"]["memory"]["some"]["total"], 3)
                self.assertEqual(row["io"]["write_bytes"], 11)
                self.assertEqual(row["threads"]["42"]["sched"]["se.sum_exec_runtime"], 3)
                self.assertEqual(row["threads"]["42"]["wchan"], "futex_wait")
                self.assertEqual(row["threads"]["42"]["affinity"], [0, 1])
                self.assertEqual(row["drm_clients"]["0000:00:02.0:7"]["fields"]["drm-engine-render"], "42 ns")

    def test_failed_smaps_read_retains_error_and_attempt_bounds_when_cached(self):
        clock = Clock()
        clock.ns = 1_000_000_000
        failure = {"error": 13, "message": "Permission denied"}

        def read(path):
            if path.endswith("/smaps_rollup"):
                return failure
            if path.endswith("/timerslack_ns"):
                return "50000"
            return "read_bytes: 0\nwrite_bytes: 0\n"

        with tempfile.TemporaryDirectory() as directory, patch.object(perf.glob, "glob", return_value=[]):
            telemetry = perf.Telemetry(Path(directory), .1)
            telemetry.pid = 42
            with patch.object(perf.time, "monotonic_ns", clock.now), patch.object(perf, "read", read), \
                    patch.object(perf, "proc_stat", return_value={"rss_pages": 1024}), \
                    patch.object(perf.os, "listdir", return_value=[]), \
                    patch.object(telemetry, "system_sample", return_value={}), \
                    patch.object(telemetry, "drm_sample", return_value={}):
                first = telemetry.sample()
                clock.ns += 100_000_000
                cached = telemetry.sample()
            self.assertEqual(telemetry.memory_mode, "periodic")
            self.assertTrue(first["memory_sampled"])
            self.assertEqual(first["read_errors"]["/proc/42/smaps_rollup"], failure)
            self.assertIn("smaps_rollup", first["stages"])
            self.assertFalse(cached["memory_sampled"])
            self.assertNotIn("smaps_rollup", cached["stages"])
            for row in (first, cached):
                self.assertEqual(row["memory_kib"], failure)
                self.assertEqual(row["memory_sample_ns"], 1_000_000_000)
                self.assertEqual(row["memory_sample_end_ns"], 1_000_000_000)
            self.assertEqual(cached["memory_age_ns"], 100_000_000)

    def test_capabilities_and_summary_record_smaps_policy_without_starting_sampling(self):
        for enabled, smaps_enabled in ((True, True), (True, False), (False, True), (False, False)):
            mode = "periodic" if smaps_enabled else "disabled"
            with self.subTest(enabled=enabled, mode=mode), tempfile.TemporaryDirectory() as directory, \
                    patch.object(perf.glob, "glob", return_value=[]):
                output = Path(directory)
                telemetry = perf.Telemetry(output, .1, enabled=enabled, smaps_enabled=smaps_enabled)
                telemetry.stop.set()
                with patch.object(telemetry, "sample") as sample:
                    telemetry.run()
                sample.assert_not_called()
                capabilities = json.loads((output / "telemetry-capabilities.json").read_text())
                if enabled:
                    summary = json.loads((output / "telemetry-summary.json").read_text())
                else:
                    self.assertFalse((output / "telemetry-summary.json").exists())
                    summary = telemetry.summary()
                self.assertEqual(capabilities["schema_version"], 5)
                for document in (capabilities, summary):
                    self.assertEqual(document["enabled"], enabled)
                    self.assertEqual(document["memory_mode"], mode)
                    self.assertEqual(document["memory_period_seconds"], 1.0)
                    self.assertIsNone(document["memory_schedule"])


class CollectorDiagnosticsTest(unittest.TestCase):
    @contextmanager
    def gc_state(self, enabled):
        previous = perf.gc.isenabled()
        perf.gc.enable() if enabled else perf.gc.disable()
        try:
            yield
        finally:
            perf.gc.enable() if previous else perf.gc.disable()

    def test_actual_collection_records_bounds_and_keeps_other_callbacks(self):
        with self.gc_state(False), tempfile.TemporaryDirectory() as directory:
            other = Mock()
            perf.gc.callbacks.append(other)
            observer = perf.CollectorGC(Path(directory), enabled=True)
            try:
                observer.start()
                cycle = []
                cycle.append(cycle)
                del cycle
                perf.gc.collect(2)
                observer.close()
                self.assertIn(other, perf.gc.callbacks)
                self.assertNotIn(observer._callback, perf.gc.callbacks)
                events = [json.loads(line) for line in (Path(directory) / "collector-gc.jsonl").read_text().splitlines()]
                self.assertEqual([e["phase"] for e in events], ["start", "stop"])
                self.assertTrue(all(e["generation"] == 2 for e in events))
                self.assertGreaterEqual(events[1]["monotonic_ns"], events[0]["monotonic_ns"])
                self.assertGreaterEqual(events[1]["thread_cpu_ns"], events[0]["thread_cpu_ns"])
                self.assertGreaterEqual(events[1]["collected"], 1)
                self.assertTrue(observer.summary()["valid"])
            finally:
                if observer._registered:
                    observer.close()
                perf.gc.callbacks.remove(other)

    def test_collection_records_the_worker_that_actually_collected(self):
        with self.gc_state(False), tempfile.TemporaryDirectory() as directory:
            observer = perf.CollectorGC(Path(directory), enabled=True)
            native_ids = []

            def collect():
                native_ids.append(threading.get_native_id())
                perf.gc.collect(2)

            observer.start()
            try:
                worker = threading.Thread(target=collect)
                worker.start()
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
            finally:
                observer.close()
            self.assertEqual({e["native_tid"] for e in observer.events}, set(native_ids))
            self.assertNotEqual(native_ids[0], threading.get_native_id())

    def test_deferral_restores_both_previous_states_after_failure(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled), self.gc_state(enabled), tempfile.TemporaryDirectory() as directory:
                observer = perf.CollectorGC(Path(directory), defer=True)
                observer.start()
                try:
                    observer.begin_capture()
                    self.assertFalse(perf.gc.isenabled())
                    with self.assertRaisesRegex(RuntimeError, "fixture"):
                        raise RuntimeError("fixture")
                finally:
                    observer.close()
                self.assertEqual(perf.gc.isenabled(), enabled)
                self.assertEqual(observer.windows[0]["restored_enabled"], enabled)
                self.assertFalse(observer.summary()["active"])

    def test_default_leaves_gc_and_files_untouched_and_overflow_is_explicit(self):
        with self.gc_state(False), tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            callbacks = list(perf.gc.callbacks)
            default = perf.CollectorGC(output)
            default.start()
            default.begin_capture()
            default.close()
            self.assertEqual(callbacks, perf.gc.callbacks)
            self.assertFalse(perf.gc.isenabled())
            self.assertEqual(list(output.iterdir()), [])
            self.assertTrue(default.summary()["valid"])
            bounded = perf.CollectorGC(output, enabled=True, event_limit=2)
            for phase in ("start", "stop", "start"):
                bounded.observe(phase, {"generation": 2})
            bounded.close()
            self.assertEqual(len(bounded.events), 2)
            self.assertEqual(bounded.dropped, 1)
            self.assertFalse(bounded.summary()["valid"])

    def test_slow_write_has_separate_bounds_and_retains_the_original_row(self):
        with tempfile.TemporaryDirectory() as directory:
            output, clock = Path(directory), Clock()
            sampler = perf.Telemetry(output, .1, enabled=False, write_diagnostics=True)
            row = {"monotonic_ns": 0, "sample_end_ns": 10, "value": "fixture"}
            encode = json.dumps

            def slow_encode(*args, **kwargs):
                clock.sleep(.002)
                return encode(*args, **kwargs)

            class SlowWrite(io.StringIO):
                def write(self, text):
                    clock.sleep(.05)
                    return super().write(text)

            raw = SlowWrite()
            with patch.object(perf.time, "monotonic_ns", clock.now), \
                    patch.object(perf.time, "thread_time_ns", side_effect=lambda: clock.ns // 2), \
                    patch.object(perf.json, "dumps", side_effect=slow_encode):
                sampler.write_row(raw, row)
            sampler.persist_write_diagnostics()
            saved = json.loads((output / "telemetry-writes.jsonl").read_text())
            self.assertEqual(json.loads(raw.getvalue()), row)
            self.assertTrue(saved["complete"])
            self.assertEqual(saved["encode_end_ns"] - saved["encode_start_ns"], 2_000_000)
            self.assertEqual(saved["write_end_ns"] - saved["write_start_ns"], 50_000_000)
            self.assertEqual(saved["write_cpu_end_ns"] - saved["write_cpu_start_ns"], 25_000_000)
            self.assertEqual(saved["bytes"], len(raw.getvalue().encode()))
            self.assertEqual(saved["sample_end_ns"], 10)

    def test_failed_attempt_and_diagnostic_overflow_do_not_invent_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            sampler = perf.Telemetry(Path(directory), .1, enabled=False, write_diagnostics=True, write_record_limit=1)
            row = {"monotonic_ns": 0, "sample_end_ns": 10}
            writer = Mock()
            writer.write.side_effect = OSError("fixture disk failure")
            with self.assertRaises(OSError):
                sampler.write_row(writer, row)
            raw = io.StringIO()
            sampler.write_row(raw, row)
            sampler.persist_write_diagnostics()
            self.assertEqual(json.loads(raw.getvalue()), row)
            record = json.loads((Path(directory) / "telemetry-writes.jsonl").read_text())
            self.assertFalse(record["complete"])
            self.assertEqual(record["error_type"], "OSError")
            self.assertIn("write_end_ns", record)
            self.assertEqual(sampler.write_diagnostic_summary()["dropped"], 1)
            self.assertEqual(sampler.write_diagnostic_summary()["attempts"], 2)
            self.assertEqual(sampler.write_diagnostic_summary()["recorded_attempts"], 1)
            self.assertEqual(sampler.write_diagnostic_summary()["failed_attempts"], 1)
            self.assertFalse(sampler.write_diagnostic_summary()["valid"])

    def test_encoding_failure_is_recorded_without_claiming_a_write(self):
        with tempfile.TemporaryDirectory() as directory:
            sampler = perf.Telemetry(Path(directory), .1, enabled=False, write_diagnostics=True)
            writer = Mock()
            with self.assertRaises(TypeError):
                sampler.write_row(writer, {"monotonic_ns": 0, "sample_end_ns": 10, "bad": object()})
            writer.write.assert_not_called()
            record = sampler._write_records[0]
            self.assertEqual(record["error_type"], "TypeError")
            self.assertFalse(record["complete"])
            self.assertNotIn("write_start_ns", record)
            self.assertIn("attempt_end_ns", record)

    def test_sampler_persists_all_rows_and_invalidates_lost_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            sampler = perf.Telemetry(output, .1, enabled=False, write_diagnostics=True, write_record_limit=2)
            sampler.enabled = True
            count = 0

            def sample():
                nonlocal count
                count += 1
                if count == 3:
                    sampler.stop.set()
                now = count * 100_000_000
                return {"monotonic_ns": now, "sample_end_ns": now + 10, "supervisor_cpu_ns": now // 10,
                        "telemetry_thread_cpu_ns": now // 20, "stages": {}, "read_errors": {}}

            sampler.sample = sample
            sampler.run()
            rows = [json.loads(line) for line in (output / "telemetry.jsonl").read_text().splitlines()]
            records = [json.loads(line) for line in (output / "telemetry-writes.jsonl").read_text().splitlines()]
            self.assertEqual([row["monotonic_ns"] for row in rows], [100_000_000, 200_000_000, 300_000_000])
            self.assertEqual([row["sample_ns"] for row in records], [100_000_000, 200_000_000])
            summary = json.loads((output / "telemetry-summary.json").read_text())
            self.assertEqual(summary["write_diagnostics"]["attempts"], 3)
            self.assertEqual(summary["write_diagnostics"]["dropped"], 1)
            self.assertFalse(summary["write_diagnostics"]["valid"])
            self.assertFalse(summary["sampling_valid"])


class CaptureClosingTest(unittest.TestCase):
    gc_state = CollectorDiagnosticsTest.gc_state

    def test_pre_end_sample_is_not_the_required_closing_row(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled), self.gc_state(enabled), tempfile.TemporaryDirectory() as directory:
                sampler = perf.Telemetry(Path(directory), .005, enabled=False)
                sampler.enabled = True
                acquired, release, finishing = threading.Event(), threading.Event(), threading.Event()
                state = {"count": 0}
                observer = perf.CollectorGC(Path(directory), defer=True)

                def sample():
                    state["count"] += 1
                    now = perf.time.monotonic_ns()
                    if state["count"] == 1:
                        state["start_ns"] = now
                    if state["count"] == 3:
                        state["input_end_ns"] = now + 1
                        acquired.set()
                        if not release.wait(2):
                            raise RuntimeError("fixture acquisition was not released")
                    return {"monotonic_ns": now, "sample_end_ns": perf.time.monotonic_ns(),
                            "supervisor_cpu_ns": perf.time.process_time_ns(),
                            "telemetry_thread_cpu_ns": perf.time.thread_time_ns(),
                            "stages": {}, "read_errors": {}}

                sampler.sample = sample
                frames = Mock()
                frames.finish.side_effect = lambda: self.assertFalse(perf.gc.isenabled())
                original_finish = sampler.finish

                def finish(*args, **kwargs):
                    finishing.set()
                    return original_finish(*args, **kwargs)

                sampler.finish = finish
                observer.start()
                observer.begin_capture()
                sampler.thread.start()
                result = {}
                worker = None
                try:
                    self.assertTrue(acquired.wait(2))
                    worker = threading.Thread(target=lambda: result.update(perf.finish_capture(
                        frames, sampler, observer, state["input_end_ns"])))
                    worker.start()
                    self.assertTrue(finishing.wait(2))
                    self.assertTrue(worker.is_alive())
                    self.assertFalse(perf.gc.isenabled())
                    release.set()
                    worker.join(2)
                    self.assertFalse(worker.is_alive())
                    self.assertFalse(sampler.thread.is_alive())
                    self.assertEqual(result["errors"], [])
                    self.assertGreaterEqual(result["telemetry"]["closing_sample_ns"], state["input_end_ns"])
                    self.assertGreaterEqual(state["count"], 4)
                    self.assertEqual(perf.gc.isenabled(), enabled)
                    summary = sampler.summary(state["start_ns"], state["input_end_ns"])
                    self.assertTrue(summary["coverage_complete"])
                    self.assertTrue(summary["sampling_valid"])
                finally:
                    release.set()
                    sampler.stop.set()
                    sampler.thread.join(2)
                    if worker is not None:
                        worker.join(2)
                    observer.close()

    def test_missing_closing_row_times_out_without_claiming_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            sampler = perf.Telemetry(Path(directory), .005, enabled=False)
            sampler.enabled = True
            blocked, release = threading.Event(), threading.Event()
            state = {}

            def sample():
                state["start_ns"] = perf.time.monotonic_ns()
                blocked.set()
                release.wait(2)
                return {"monotonic_ns": state["start_ns"], "sample_end_ns": perf.time.monotonic_ns(),
                        "supervisor_cpu_ns": perf.time.process_time_ns(),
                        "telemetry_thread_cpu_ns": perf.time.thread_time_ns(), "stages": {}, "read_errors": {}}

            sampler.sample = sample
            sampler.thread.start()
            try:
                self.assertTrue(blocked.wait(2))
                result = sampler.finish(state["start_ns"] + 1, timeout=.01)
                self.assertFalse(result["complete"])
                self.assertFalse(result["worker_stopped"])
                self.assertIn("telemetry closing row did not complete", result["errors"])
                self.assertIsNone(result["closing_sample_ns"])
            finally:
                release.set()
                sampler.thread.join(2)
            self.assertFalse(sampler.summary(end_ns=state["start_ns"] + 1)["coverage_complete"])

    def test_errors_still_close_acquisition_before_restoring_gc(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled), self.gc_state(enabled), tempfile.TemporaryDirectory() as directory:
                observer = perf.CollectorGC(Path(directory), defer=True)
                observer.begin_capture()
                frames, sampler = Mock(), Mock()
                frames.finish.side_effect = RuntimeError("fixture frame failure")

                def finish(end_ns):
                    self.assertFalse(perf.gc.isenabled())
                    raise RuntimeError("fixture telemetry failure")

                sampler.finish.side_effect = finish
                result = perf.finish_capture(frames, sampler, observer, 123)
                self.assertEqual(result["errors"], ["frame drain: fixture frame failure",
                                                   "telemetry shutdown: fixture telemetry failure"])
                self.assertEqual(perf.gc.isenabled(), enabled)
                self.assertFalse(observer.summary()["active"])

    def test_cli_serialises_only_after_critical_workers_close(self):
        with self.gc_state(True), tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary, output = root / "fixture-binary", root / "run"
            binary.write_bytes(b"fixture only")
            state, events = {}, []
            constructor, original_dump, original_summary = perf.Telemetry, perf.dump, perf.input_summary

            def telemetry(*args, **kwargs):
                sampler = constructor(*args, **kwargs)
                sampler.thread = Mock()
                sampler.thread.is_alive.return_value = False
                state["sampler"] = sampler

                def finish(end_ns):
                    self.assertFalse(perf.gc.isenabled())
                    self.assertTrue(state.get("frames_finished"))
                    events.append("telemetry closed")
                    state["telemetry_finished"] = True
                    return {"errors": [], "complete": True, "worker_stopped": True}

                sampler.finish = finish
                sampler.summary = Mock(return_value={"sampling_valid": True})
                return sampler

            def launch(*args, **kwargs):
                kwargs["stdout"].write("[roblox] app ready: Home\n")
                kwargs["stdout"].flush()
                Path(kwargs["env"]["CORDIAL_DEV_CONTROL_SOCKET"]).touch()
                process = Mock(pid=41)
                process.poll.return_value = None
                return process

            def drive(*args):
                self.assertFalse(perf.gc.isenabled())
                return {"start_ns": 10_000_000, "end_ns": 20_000_000,
                        "records": [{"scheduled_ns": 12_000_000, "before_ns": 12_000_000, "after_ns": 12_000_001}],
                        "cpu_before": {"monotonic_ns": 10_000_000, "stat": {"utime": 0, "stime": 0, "rss_pages": 1024}},
                        "cpu_after": {"monotonic_ns": 20_000_000, "stat": {"utime": 1, "stime": 0, "rss_pages": 1024}}}

            def dump(path, value):
                if Path(path).name == "input.json":
                    self.assertTrue(state.get("telemetry_finished"))
                    self.assertTrue(perf.gc.isenabled())
                    events.append("input serialised")
                return original_dump(path, value)

            def summary(inputs):
                self.assertTrue(state.get("telemetry_finished"))
                self.assertTrue(perf.gc.isenabled())
                events.append("input analysed")
                return original_summary(inputs)

            frames = Mock(losses=[], errors=[], drain_complete=True, stopped_cursor=0, cursor=0,
                          capture_id=7, events=[])

            def frame_finish():
                self.assertFalse(perf.gc.isenabled())
                events.append("frames closed")
                state["frames_finished"] = True

            frames.finish.side_effect = frame_finish
            client = Mock()
            client.pid.return_value = 42
            client.send.side_effect = lambda command: json.dumps({"now_ns": 10_000_000}) if command == "frames start" else "fixture"
            with patch.object(perf.sys, "argv", ["perf-session.py", "--binary", str(binary), "--output", str(output),
                    "--cache-label", "fixture", "--seconds", "1", "--warmup", "0", "--defer-gc"]), \
                    patch.object(perf.glob, "glob", return_value=[]), patch.object(perf.os, "umask"), \
                    patch.object(perf, "Telemetry", side_effect=telemetry), patch.object(perf.subprocess, "Popen", side_effect=launch), \
                    patch.object(perf.MCP, "Cordial", return_value=client), patch.object(perf.MCP, "tool_fps"), \
                    patch.object(perf.MCP, "tool_screenshot", return_value={"fixture": True}), patch.object(perf, "TestProcess"), \
                    patch.object(perf, "FrameReader", return_value=frames), patch.object(perf, "drive", side_effect=drive), \
                    patch.object(perf, "dump", side_effect=dump), patch.object(perf, "input_summary", side_effect=summary), \
                    patch.object(perf, "frame_summary", return_value={}), \
                    patch.object(perf, "cleanup_processes", return_value={"engine_exited": True}), redirect_stdout(io.StringIO()):
                perf.main()
            self.assertEqual(events, ["frames closed", "telemetry closed", "input serialised", "input analysed"])
            self.assertEqual(frames.finish.call_count, 1)
            self.assertTrue(perf.gc.isenabled())

    def test_interrupted_frame_drain_still_stops_telemetry_before_gc_restore(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled), self.gc_state(enabled), tempfile.TemporaryDirectory() as directory:
                observer = perf.CollectorGC(Path(directory), defer=True)
                observer.begin_capture()
                frames, sampler = Mock(), Mock()
                frames.finish.side_effect = KeyboardInterrupt

                def finish(end_ns):
                    self.assertFalse(perf.gc.isenabled())
                    return {"errors": [], "complete": True, "worker_stopped": True}

                sampler.finish.side_effect = finish
                with self.assertRaises(KeyboardInterrupt):
                    perf.finish_capture(frames, sampler, observer, 123)
                sampler.finish.assert_called_once_with(123)
                self.assertEqual(perf.gc.isenabled(), enabled)


class SmapsScheduleTest(unittest.TestCase):
    @contextmanager
    def sampler(self, initially_enabled=True, memory_period=1, memory_read=None):
        clock, attempts = Clock(), []

        def read(path):
            if path.endswith("/smaps_rollup"):
                attempts.append(clock.ns)
                if memory_read:
                    return memory_read(clock)
                clock.ns += 50_000_000
                return "Pss: 512 kB\nPrivate_Clean: 10 kB\nPrivate_Dirty: 20 kB\nPrivate_Hugetlb: 0 kB\n"
            return "50000" if path.endswith("/timerslack_ns") else "read_bytes: 0\n"

        with tempfile.TemporaryDirectory() as directory, patch.object(perf.glob, "glob", return_value=[]), \
                patch.object(perf.time, "monotonic_ns", clock.now), patch.object(perf, "read", read), \
                patch.object(perf, "proc_stat", return_value={"rss_pages": 1024}), \
                patch.object(perf.os, "listdir", return_value=[]):
            telemetry = perf.Telemetry(Path(directory), .1, memory_period=memory_period,
                                       smaps_enabled=initially_enabled,
                                       smaps_schedule=perf.SmapsSchedule.create(24, 6, initially_enabled))
            telemetry.pid = 42
            with patch.object(telemetry, "system_sample", return_value={}), \
                    patch.object(telemetry, "drm_sample", return_value={}):
                yield telemetry, clock, attempts

    def test_read_crosses_boundary_without_mid_read_toggle_and_reenable_is_fresh(self):
        with self.sampler(memory_period=100) as (telemetry, clock, attempts):
            telemetry.arm_smaps_schedule(0)
            clock.ns = 5_990_000_000
            on = telemetry.sample()
            self.assertEqual(on["memory_sample_ns"], 5_990_000_000)
            self.assertEqual(on["memory_sample_end_ns"], 6_040_000_000)
            self.assertEqual(on["memory_block_index"], 0)
            self.assertEqual(on["memory_mode"], "periodic")
            clock.ns = 6_100_000_000
            off = telemetry.sample()
            transition = telemetry.summary()["memory_transitions"][-1]
            self.assertEqual(transition["nominal_ns"], 6_000_000_000)
            self.assertEqual(transition["applied_ns"], 6_100_000_000)
            self.assertEqual(transition["lateness_ns"], 100_000_000)
            self.assertEqual(transition["previous_sample_end_ns"], on["sample_end_ns"])
            self.assertEqual(transition["previous_memory_sample_end_ns"], on["memory_sample_end_ns"])
            self.assertFalse(off["memory_sampled"])
            for field in ("memory_kib", "memory_sample_ns", "memory_sample_end_ns", "memory_age_ns"):
                self.assertIsNone(off[field])
            clock.ns = 12_100_000_000
            with patch.object(perf, "read", return_value={"error": 13, "message": "Permission denied"}):
                fresh = telemetry.sample()
            self.assertTrue(fresh["memory_sampled"])
            self.assertEqual(fresh["memory_kib"]["error"], 13)
            self.assertEqual(fresh["memory_sample_ns"], 12_100_000_000)
            self.assertEqual(fresh["memory_sample_end_ns"], 12_100_000_000)
            self.assertEqual(fresh["memory_age_ns"], 0)
            self.assertEqual(attempts, [5_990_000_000])

    def test_immutable_handoff_during_read_only_applies_at_next_sampler_decision(self):
        sampler = None

        def publish(clock):
            sampler.arm_smaps_schedule(0)
            self.assertTrue(sampler.smaps_enabled)
            self.assertEqual(sampler.summary()["memory_transitions"], [])
            clock.ns = 6_050_000_000
            return "Pss: 512 kB\n"

        with self.sampler(memory_read=publish) as (telemetry, clock, _):
            sampler = telemetry
            clock.ns = 5_990_000_000
            first = telemetry.sample()
            self.assertEqual(first["memory_schedule_phase"], "pre_schedule")
            self.assertEqual(first["memory_sample_end_ns"], 6_050_000_000)
            self.assertTrue(telemetry.smaps_enabled)
            with self.assertRaisesRegex(RuntimeError, "already anchored"):
                telemetry.arm_smaps_schedule(1)
            metadata = telemetry.memory_metadata()
            metadata["memory_schedule"]["blocks"][1]["mode"] = "periodic"
            clock.ns = 6_100_000_000
            second = telemetry.sample()
            self.assertEqual(second["memory_mode"], "disabled")
            self.assertFalse(second["memory_sampled"])
            transition = telemetry.summary()["memory_transitions"][0]
            self.assertEqual(transition["skipped_block_indices"], [0])
            self.assertEqual(transition["previous_memory_sample_end_ns"], first["memory_sample_end_ns"])

    def test_attempt_bounds_begin_after_transition_bookkeeping(self):
        with self.sampler() as (telemetry, clock, _):
            telemetry.arm_smaps_schedule(0)
            apply = telemetry._apply_smaps_schedule

            def delayed(now):
                apply(now)
                clock.ns += 1_000_000

            with patch.object(telemetry, "_apply_smaps_schedule", side_effect=delayed):
                row = telemetry.sample()
            self.assertEqual(telemetry.summary()["memory_transitions"][0]["applied_ns"], 0)
            self.assertEqual(row["memory_sample_ns"], 1_000_000)
            self.assertEqual(row["memory_sample_end_ns"], 51_000_000)

    def test_delayed_decision_records_skipped_blocks_without_inventing_transitions(self):
        with self.sampler() as (telemetry, clock, _):
            telemetry.arm_smaps_schedule(0)
            telemetry.sample()
            clock.ns = 18_100_000_000
            row = telemetry.sample()
            self.assertEqual(row["memory_block_index"], 3)
            transitions = telemetry.summary()["memory_transitions"]
            self.assertEqual([t["block_index"] for t in transitions], [0, 3])
            self.assertEqual(transitions[-1]["skipped_block_indices"], [1, 2])
            self.assertEqual(transitions[-1]["old_mode"], "periodic")
            clock.ns = 24_100_000_000
            tail = telemetry.sample()
            self.assertIsNone(tail["memory_block_index"])
            self.assertEqual(tail["memory_schedule_phase"], "post_schedule")
            final = telemetry.summary()["memory_transitions"][-1]
            self.assertEqual(final["phase"], "post_schedule")
            self.assertEqual(final["nominal_ns"], 24_000_000_000)
            self.assertEqual(final["new_mode"], "disabled")

    def test_decision_after_whole_schedule_keeps_actual_state_and_marks_all_blocks_skipped(self):
        with self.sampler(memory_period=100) as (telemetry, clock, _):
            telemetry.sample()
            telemetry.arm_smaps_schedule(0)
            clock.ns = 25_000_000_000
            row = telemetry.sample()
            self.assertEqual(row["memory_schedule_phase"], "post_schedule")
            self.assertEqual(row["memory_mode"], "periodic")
            self.assertFalse(row["memory_sampled"])
            transition = telemetry.summary()["memory_transitions"][0]
            self.assertEqual(transition["skipped_block_indices"], [0, 1, 2, 3])
            self.assertEqual(transition["old_mode"], transition["new_mode"])

    def test_fixed_core_retains_crossing_read_and_late_transition_as_impure(self):
        def slow_read(clock):
            clock.ns = 8_500_000_000
            return "Pss: 512 kB\n"

        with self.sampler(memory_read=slow_read) as (telemetry, clock, _):
            telemetry.arm_smaps_schedule(0)
            clock.ns = 5_990_000_000
            rows = [telemetry.sample()]
            clock.ns = 8_600_000_000
            rows.append(telemetry.sample())
            summary = telemetry.summary()
            blocks = perf.smaps_block_observations(summary["memory_schedule"], summary["memory_transitions"],
                                                    rows, 0, 24_000_000_000)
            off = blocks[1]
            self.assertEqual((off["core_start_ns"], off["core_end_ns"]), (8_000_000_000, 10_000_000_000))
            self.assertEqual(off["smaps_attempt_bounds_overlapping_core"], [[5_990_000_000, 8_500_000_000]])
            self.assertFalse(off["phase_pure"])
            self.assertFalse(off["eligible_for_contrast"])
            self.assertFalse(blocks[2]["phase_pure"])
            self.assertEqual(rows[0]["memory_sample_end_ns"], 8_500_000_000)

    def test_sparse_observations_do_not_discard_a_pure_block_for_cadence(self):
        with self.sampler() as (telemetry, clock, _):
            telemetry.arm_smaps_schedule(0)
            rows = []
            for seconds in (0, 2.5, 6.1, 8.5, 12.1, 14.5, 18.1, 20.5, 24.1):
                clock.ns = round(seconds * 1e9)
                rows.append(telemetry.sample())
            summary = telemetry.summary()
            blocks = perf.smaps_block_observations(summary["memory_schedule"], summary["memory_transitions"],
                                                    rows, 0, 24_100_000_000)
            self.assertTrue(all(b["phase_pure"] for b in blocks))
            self.assertEqual([b["eligible_for_contrast"] for b in blocks], [False, False, True, True])
            clipped = perf.smaps_block_observations(summary["memory_schedule"], summary["memory_transitions"],
                                                     rows, 0, 21_000_000_000)
            self.assertFalse(clipped[3]["core_within_input_capture"])
            self.assertFalse(clipped[3]["eligible_for_contrast"])

    def test_unobserved_off_core_and_failed_on_attempt_cannot_claim_eligibility(self):
        with self.sampler() as (telemetry, clock, _):
            telemetry.arm_smaps_schedule(0)
            rows = []
            for seconds in (0, 6.1, 12.1):
                clock.ns = round(seconds * 1e9)
                rows.append(telemetry.sample())
            clock.ns = 14_500_000_000
            with patch.object(perf, "read", return_value={"error": 13, "message": "Permission denied"}):
                rows.append(telemetry.sample())
            clock.ns = 18_100_000_000
            rows.append(telemetry.sample())
            summary = telemetry.summary()
            blocks = perf.smaps_block_observations(summary["memory_schedule"], summary["memory_transitions"],
                                                    rows, 0, 24_000_000_000)
            self.assertTrue(blocks[2]["phase_pure"])
            self.assertEqual(blocks[2]["smaps_attempts_overlapping_core"], 1)
            self.assertEqual(blocks[2]["smaps_attempts_with_read_errors"], 1)
            self.assertFalse(blocks[2]["eligible_for_contrast"])
            self.assertEqual(blocks[3]["observation_status"], "no_complete_rows")
            self.assertIsNone(blocks[3]["phase_pure"])
            self.assertFalse(blocks[3]["eligible_for_contrast"])

    def test_capabilities_refresh_anchor_and_summary_keeps_both_policies(self):
        with self.sampler(initially_enabled=False) as (telemetry, clock, _):
            sample = telemetry.sample

            def once():
                initial = json.loads((telemetry.output / "telemetry-capabilities.json").read_text())
                self.assertEqual(initial["memory_mode"], "alternating")
                self.assertIsNone(initial["memory_schedule"]["start_ns"])
                telemetry.arm_smaps_schedule(0)
                row = sample()
                telemetry.stop.set()
                return row

            with patch.object(telemetry, "sample", side_effect=once):
                telemetry.run()
            capabilities = json.loads((telemetry.output / "telemetry-capabilities.json").read_text())
            summary = json.loads((telemetry.output / "telemetry-summary.json").read_text())
            self.assertEqual(capabilities["schema_version"], 5)
            self.assertEqual(capabilities["memory_schedule"], summary["memory_schedule"])
            self.assertEqual(capabilities["memory_schedule"]["start_ns"], 0)
            self.assertEqual([b["mode"] for b in summary["memory_schedule"]["blocks"]],
                             ["disabled", "periodic", "disabled", "periodic"])
            self.assertEqual(summary["memory_transitions"][0]["new_mode"], "disabled")
            row = json.loads((telemetry.output / "telemetry.jsonl").read_text())
            self.assertEqual(row["memory_mode"], "disabled")
            self.assertEqual(row["memory_block_index"], 0)

    def test_invalid_cli_plan_fails_before_creating_run_or_launching(self):
        cases = [("--smaps-block-seconds", value) for value in ("nan", "inf", "-1", "4", "4.0000000001", "5")]
        cases += [("--smaps-block-seconds", "6", "--seconds", seconds) for seconds in ("12", "18")]
        cases += [("--smaps-block-seconds", "6", flag) for flag in ("--no-frames", "--no-telemetry")]
        for extra in cases:
            with self.subTest(extra=extra), patch.object(perf.sys, "argv", ["perf-session.py", "--binary", "/unused",
                    "--output", "/unused-output", "--cache-label", "test", "--seconds", "24", *extra]), \
                    patch.object(perf.os, "umask") as umask, patch.object(perf.subprocess, "Popen") as launch, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failure:
                perf.main()
            self.assertEqual(failure.exception.code, 2)
            umask.assert_not_called()
            launch.assert_not_called()

    def test_cli_anchors_manifest_before_input_and_keeps_transitions_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary, output = root / "fake-binary", root / "run"
            binary.write_bytes(b"fixture only")
            clock, captured = Clock(), {}
            constructor = perf.Telemetry

            def telemetry(*args, **kwargs):
                sampler = constructor(*args, **kwargs)
                sampler.thread = Mock()
                sampler.thread.is_alive.return_value = False
                sampler.system_sample = Mock(return_value={})
                sampler.drm_sample = Mock(return_value={})
                captured["telemetry"] = sampler
                return sampler

            def launch(*args, **kwargs):
                kwargs["stdout"].write("[roblox] app ready: Home\n")
                kwargs["stdout"].flush()
                Path(kwargs["env"]["CORDIAL_DEV_CONTROL_SOCKET"]).touch()
                process = Mock(pid=41)
                process.poll.return_value = None
                return process

            client = Mock()
            client.pid.return_value = 42
            client.send.side_effect = lambda command: (json.dumps({"now_ns": 100_000_000_000})
                                                       if command == "frames start" else "fixture")
            frames = Mock(losses=[], errors=[], drain_complete=True, stopped_cursor=0, cursor=0, capture_id=7)

            def input_failure(*args):
                self.assertFalse(perf.gc.isenabled())
                manifest = json.loads((output / "manifest.json").read_text())
                self.assertEqual(manifest["memory_mode"], "alternating")
                self.assertEqual(manifest["memory_schedule"]["start_ns"], 100_000_000_000)
                self.assertEqual(manifest["memory_schedule"]["block_count"], 6)
                self.assertEqual(manifest["memory_schedule"]["initial_mode"], "disabled")
                self.assertEqual(manifest["memory_schedule"]["blocks"][2]["core_start_ns"], 222_000_000_000)
                clock.ns = 101_000_000_000
                captured["telemetry"].sample()
                raise RuntimeError("simulated input failure")

            prior_gc_state = perf.gc.isenabled()
            with patch.object(perf.sys, "argv", ["perf-session.py", "--binary", str(binary), "--output", str(output),
                    "--cache-label", "fixture", "--seconds", "360", "--smaps-block-seconds", "60", "--no-smaps", "--defer-gc"]), \
                    patch.object(perf.glob, "glob", return_value=[]), patch.object(perf.os, "umask"), \
                    patch.object(perf.time, "monotonic_ns", clock.now), \
                    patch.object(perf, "Telemetry", side_effect=telemetry), patch.object(perf.subprocess, "Popen", side_effect=launch), \
                    patch.object(perf.MCP, "Cordial", return_value=client), patch.object(perf.MCP, "tool_fps"), \
                    patch.object(perf, "TestProcess"), patch.object(perf, "FrameReader", return_value=frames), \
                    patch.object(perf, "drive", side_effect=input_failure), \
                    patch.object(perf, "cleanup_processes", return_value={"engine_exited": True}), \
                    patch.object(perf, "read", return_value="50000"), \
                    patch.object(perf, "proc_stat", return_value={"rss_pages": 1024}), \
                    patch.object(perf.os, "listdir", return_value=[]), redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, "simulated input failure"):
                    perf.main()
            result = json.loads((output / "result.json").read_text())
            manifest = json.loads((output / "manifest.json").read_text())
            self.assertEqual(result["memory_schedule"], manifest["memory_schedule"])
            self.assertEqual(result["memory_transitions"][0]["applied_ns"], 101_000_000_000)
            self.assertEqual(result["memory_transitions"][0]["block_index"], 0)
            self.assertEqual(result["memory_transitions"][0]["new_mode"], "disabled")
            self.assertEqual(result["error"], "simulated input failure")
            self.assertFalse(result["instrument_valid"])
            self.assertTrue(result["cleanup_complete"])
            self.assertEqual(perf.gc.isenabled(), prior_gc_state)
            self.assertEqual(result["collector_gc"]["windows"][0]["restored_enabled"], prior_gc_state)
            self.assertTrue(result["collector_gc"]["valid"])


class CollectorTest(unittest.TestCase):
    def test_input_boundaries_precede_output_and_summary_work(self):
        class Clock:
            ns = 0

            def now(self):
                return self.ns

            def sleep(self, seconds):
                self.ns += round(seconds * 1e9)

        clock = Clock()
        client = Mock()

        def info(_):
            clock.ns += 2_000_000_000
            return "extent=1280x720"

        client.send.side_effect = info
        snapshots = []

        def cpu():
            snapshots.append(clock.ns)
            return {"monotonic_ns": clock.ns}

        with patch.object(perf.time, "monotonic_ns", clock.now), patch.object(perf.time, "sleep", clock.sleep), \
                patch.object(perf.MCP, "tool_move"), patch.object(perf, "dump") as dump:
            captured = perf.drive(client, 1, 10, cpu)
            dump.assert_not_called()
            clock.sleep(20)
            summary = perf.input_summary(captured)
        self.assertEqual((captured["start_ns"], captured["end_ns"]), (2_000_000_000, 3_000_000_000))
        self.assertEqual(snapshots, [captured["start_ns"], captured["end_ns"]])
        self.assertEqual(summary["hz"], 10)
        self.assertEqual(summary["end_ns"], 3_000_000_000)

    def test_pause_crossing_start_and_pending_call_are_retained(self):
        events = [entry(i, t) for i, t in enumerate([0, 1500, 1516, 1532, 1548], 1)]
        for e in list(events[:-1]):
            events.append({**e, "phase": "return", "monotonic_ns": e["monotonic_ns"] + 10_000})
        result = perf.frame_summary(events, 1_000_000_000, 1_700_000_000)
        self.assertEqual(result["max_ms"], 1500)
        self.assertEqual(result["initial_gap_ms"], 500)
        self.assertFalse(result["initial_gap_censored"])
        self.assertEqual(result["hitch_count"], 1)
        self.assertEqual(result["terminal_gap_ms"], 152)
        self.assertEqual(result["unreturned_calls"], [5])
        self.assertEqual(result["pending_calls_at_end"][0]["duration_at_end_ms"], 152)
        self.assertEqual(result["boundary_hitch_count"], 1)

    def test_missing_preceding_entry_is_a_censored_gap(self):
        events = [entry(i, t) for i, t in enumerate([1500, 1516, 1532, 1548], 1)]
        result = perf.frame_summary(events, 1_000_000_000, 1_550_000_000)
        self.assertTrue(result["initial_gap_censored"])
        self.assertEqual(result["initial_gap_ms"], 500)
        self.assertIsNone(result["initial_interval_ms"])
        self.assertEqual(result["max_ms"], 16)
        self.assertEqual(result["boundary_hitch_count"], 1)

    def reader(self, directory, client):
        return perf.FrameReader(client, Path(directory) / "frames.jsonl",
                                {"capture_id": 7, "cursor": 0, "dropped": 4, "clock_errors": 2})

    def test_final_drain_reads_every_batch_and_baselines_counters(self):
        with tempfile.TemporaryDirectory() as directory:
            client = FrameSocket()
            reader = self.reader(directory, client)
            reader.finish()
            self.assertEqual([e["seq"] for e in reader.events], [1, 2, 3, 4, 5])
            self.assertEqual(reader.cursor, reader.stopped_cursor)
            self.assertTrue(reader.drain_complete)
            self.assertEqual(reader.losses, [])
            self.assertEqual(client.commands[-1], "frames read 5 4096")

    def test_clock_failure_at_stop_is_not_lost(self):
        with tempfile.TemporaryDirectory() as directory:
            reader = self.reader(directory, FrameSocket(clock_errors=3))
            reader.finish()
            self.assertEqual(reader.losses, [{"lost": 0, "dropped": 0, "clock_errors": 1}])

    def test_incomplete_drain_cannot_claim_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            reader = self.reader(directory, FrameSocket())
            with patch.object(perf.time, "monotonic", side_effect=[0, 1]):
                with self.assertRaisesRegex(RuntimeError, "stopped cursor"):
                    reader.finish(timeout=.5)
            self.assertFalse(reader.drain_complete)

    def test_cleanup_escalates_engine_after_launcher_has_exited(self):
        engine = Mock()
        engine.exited.side_effect = [False, True]
        engine.wait.side_effect = [False, True]
        launcher = Mock()
        launcher.poll.return_value = 0
        launcher.wait.return_value = 0
        with patch.object(perf.os, "killpg") as kill_group:
            result = perf.cleanup_processes(launcher, engine, grace=0)
        self.assertEqual(engine.send.call_args_list, [call(signal.SIGTERM), call(signal.SIGKILL)])
        self.assertTrue(result["engine_exited"])
        self.assertTrue(result["engine_forced_kill"])
        self.assertTrue(result["engine_sigterm_attempted"])
        kill_group.assert_not_called()

    def test_engine_signals_use_stable_pidfd(self):
        with patch.object(perf.os, "pidfd_open", return_value=99), \
                patch.object(perf.signal, "pidfd_send_signal") as send, patch.object(perf.os, "close"):
            engine = perf.TestProcess(42)
            engine.send(signal.SIGTERM)
            engine.close()
        send.assert_called_once_with(99, signal.SIGTERM)

    def test_exit_status_retries_after_launcher_wait(self):
        observations = []
        unknown = {"available": False, "exit_code": None, "error": "exit bit not ready"}
        terminal = {"available": True, "exit_code": 37, "signal": None}
        engine = Mock()
        engine.exited.return_value = True

        def status():
            observations.append("status")
            return unknown if len(observations) == 1 else terminal

        engine.exit_status.side_effect = status
        launcher = Mock()
        launcher.poll.return_value = 0

        def wait(timeout):
            observations.append("launcher wait")
            return 0

        launcher.wait.side_effect = wait
        result = perf.cleanup_processes(launcher, engine)
        self.assertEqual(observations, ["status", "launcher wait", "status"])
        self.assertEqual(result["engine_exit_initial"], unknown)
        self.assertEqual(result["engine_exit_after_launcher_cleanup"], terminal)
        self.assertEqual(result["engine_exit"], terminal)

    def test_later_unavailable_status_does_not_erase_a_terminal_observation(self):
        terminal = {"available": True, "exit_code": -signal.SIGSEGV, "signal": signal.SIGSEGV}
        unknown = {"available": False, "exit_code": None, "error": "unsupported ioctl"}
        engine = Mock()
        engine.exited.return_value = True
        engine.exit_status.side_effect = [terminal, unknown]
        launcher = Mock()
        launcher.poll.return_value = 0
        launcher.wait.return_value = 0
        result = perf.cleanup_processes(launcher, engine)
        self.assertEqual(result["engine_exit_initial"], terminal)
        self.assertEqual(result["engine_exit_after_launcher_cleanup"], unknown)
        self.assertEqual(result["engine_exit"], terminal)

    def test_two_unavailable_observations_remain_unknown(self):
        initial = {"available": False, "exit_code": None, "error": "exit bit not ready"}
        later = {"available": False, "exit_code": None, "error": "unsupported ioctl"}
        engine = Mock()
        engine.exited.return_value = True
        engine.exit_status.side_effect = [initial, later]
        launcher = Mock()
        launcher.poll.return_value = 0
        launcher.wait.return_value = 0
        result = perf.cleanup_processes(launcher, engine)
        self.assertEqual(result["engine_exit_initial"], initial)
        self.assertEqual(result["engine_exit_after_launcher_cleanup"], later)
        self.assertEqual(result["engine_exit"], later)
        self.assertIsNone(result["engine_exit"]["exit_code"])

    def test_engine_status_becomes_available_when_launcher_reaps_it(self):
        program = """
import os
read_fd, write_fd = os.pipe()
pid = os.fork()
if pid == 0:
    os.close(write_fd)
    os.read(read_fd, 1)
    os._exit(37)
os.close(read_fd)
print(pid, flush=True)
os.read(0, 1)
os.write(write_fd, b"x")
os.close(write_fd)
os.read(0, 1)
os.waitpid(pid, 0)
"""
        proc = subprocess.Popen([sys.executable, "-c", program],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        engine = None
        try:
            engine = perf.TestProcess(int(proc.stdout.readline()))
            proc.stdin.write(b"x")
            proc.stdin.flush()
            self.assertTrue(engine.wait(5), "the engine did not reach exit readiness")
            launcher = Mock()
            launcher.pid = proc.pid
            launcher.poll.return_value = None

            def reap(timeout):
                proc.communicate(b"r", timeout=timeout)
                return proc.returncode

            launcher.wait.side_effect = reap
            with patch.object(perf.os, "killpg"):
                result = perf.cleanup_processes(launcher, engine)
            if not result["engine_exit_after_launcher_cleanup"]["available"]:
                self.skipTest(str(result["engine_exit_after_launcher_cleanup"]))
            self.assertEqual(result["launcher_exit_code"], 0)
            self.assertEqual(result["engine_exit_after_launcher_cleanup"]["exit_code"], 37)
            self.assertEqual(result["engine_exit"]["exit_code"], 37)
            self.assertIsNone(result["engine_exit"]["signal"])
        finally:
            if proc.poll() is None:
                if engine is not None:
                    engine.send(signal.SIGKILL)
                proc.kill()
                proc.communicate(timeout=5)
            if engine is not None:
                engine.close()

    def test_reaped_engine_status_is_separate_from_launcher_cleanup(self):
        proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read(); sys.exit(37)"],
                                stdin=subprocess.PIPE)
        engine = perf.TestProcess(proc.pid)
        try:
            proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 37)
            launcher = Mock()
            launcher.poll.return_value = None
            launcher.wait.return_value = -signal.SIGTERM
            with patch.object(perf.os, "killpg"):
                result = perf.cleanup_processes(launcher, engine)
            self.assertEqual(result["launcher_exit_code"], -signal.SIGTERM)
            self.assertTrue(result["engine_exited_before_cleanup"])
            self.assertFalse(result["engine_sigterm_attempted"])
            if not result["engine_exit"]["available"]:
                self.skipTest(str(result["engine_exit"]))
            self.assertEqual(result["engine_exit"]["exit_code"], 37)
            self.assertIsNone(result["engine_exit"]["signal"])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=5)
            engine.close()

    def test_engine_signal_survives_reaping(self):
        proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                stdin=subprocess.PIPE)
        engine = perf.TestProcess(proc.pid)
        try:
            engine.send(signal.SIGTERM)
            proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, -signal.SIGTERM)
            status = engine.exit_status()
            if not status["available"]:
                self.skipTest(str(status))
            self.assertEqual(status["exit_code"], -signal.SIGTERM)
            self.assertEqual(status["signal"], signal.SIGTERM)
            self.assertFalse(status["core_dumped"])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=5)
            engine.close()

    def test_reaped_grandchild_status_is_available_without_waitid(self):
        program = """
import os
pid = os.fork()
if pid == 0:
    os.read(0, 1)
    os._exit(37)
print(pid, flush=True)
os.waitpid(pid, 0)
"""
        launcher = subprocess.Popen([sys.executable, "-c", program],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        engine = None
        try:
            engine = perf.TestProcess(int(launcher.stdout.readline()))
            launcher.communicate(b"x", timeout=5)
            self.assertEqual(launcher.returncode, 0)
            result = perf.cleanup_processes(launcher, engine)
            self.assertEqual(result["launcher_exit_code"], 0)
            self.assertTrue(result["engine_exited_before_cleanup"])
            if not result["engine_exit"]["available"]:
                self.skipTest(str(result["engine_exit"]))
            self.assertEqual(result["engine_exit"]["exit_code"], 37)
            self.assertIsNone(result["engine_exit"]["signal"])
        finally:
            if launcher.poll() is None:
                if engine is not None:
                    engine.send(signal.SIGKILL)
                launcher.kill()
                launcher.communicate(timeout=5)
            if engine is not None:
                engine.close()

    def test_unavailable_engine_status_is_not_success(self):
        with patch.object(perf.os, "pidfd_open", return_value=99):
            engine = perf.TestProcess(42)
        def no_exit_bit(fd, request, data, mutate):
            data[:] = bytes(len(data))
        with patch.object(perf.fcntl, "ioctl", side_effect=no_exit_bit):
            status = engine.exit_status()
        self.assertFalse(status["available"])
        self.assertIsNone(status["exit_code"])
        with patch.object(perf.fcntl, "ioctl", side_effect=OSError(25, "unsupported ioctl")):
            status = engine.exit_status()
        self.assertFalse(status["available"])
        self.assertIsNone(status["exit_code"])
        self.assertEqual(status["errno"], 25)


if __name__ == "__main__":
    unittest.main()
