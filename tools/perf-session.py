#!/usr/bin/env python3
"""Isolated, input-driven experiments using Cordial's development MCP.

The MCP owns input and frame timestamps. This adds the pieces it cannot see:
process ancestry, independent host telemetry, reproducible cache roots and
whole-run statistics. No desktop input, global cache flush or process-name kill
is used. Instrument validity and workload validity are separate: a loaded-place
callback cannot verify the scene or an active match. Qualify the recorded
workload before accepting a comparison. Output can contain a copied login
session; keep it private.
"""

import argparse
import ctypes
import fcntl
import gc
import glob
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import shlex
import signal
import statistics
import struct
import subprocess
import sys
import threading
import time
from typing import NamedTuple

REPO = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("cordial_mcp", REPO / "tools/cordial-mcp.py")
MCP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MCP)
HZ = os.sysconf("SC_CLK_TCK")


def dump(path, obj):
    path.write_text(json.dumps(obj, indent=2) + "\n")


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as source:
            return source.read().strip()
    except OSError as e:
        return {"error": e.errno, "message": e.strerror}


def proc_stat(path):
    raw = read(path)
    if not isinstance(raw, str):
        return raw
    try:
        name, tail = raw.rsplit(")", 1)
        f = tail.split()
        return dict(comm=name.split("(", 1)[1], state=f[0], utime=int(f[11]),
                    stime=int(f[12]), minflt=int(f[7]), majflt=int(f[9]),
                    priority=int(f[15]), nice=int(f[16]), num_threads=int(f[17]),
                    start_ticks=int(f[19]), vsize_bytes=int(f[20]), rss_pages=int(f[21]),
                    cpu=int(f[36]), rt_priority=int(f[37]), policy=int(f[38]),
                    blkio_delay_ticks=int(f[39]))
    except (ValueError, IndexError):
        return {"error": "malformed_proc_stat"}


class CollectorGC:
    """Observe the collector's collections without doing I/O in a callback."""

    def __init__(self, output, enabled=False, defer=False, event_limit=100_000):
        if event_limit <= 0:
            raise ValueError("GC event limit must be positive")
        self.output, self.enabled, self.defer = output, enabled or defer, defer
        self.event_limit = event_limit
        self.events, self.windows = [], []
        self.dropped = 0
        self.prior_enabled = gc.isenabled()
        self._callback = self.observe
        self._registered = False
        self._window = None
        self.persisted = False

    def metadata(self):
        return {"gc_event_diagnostics": self.enabled, "gc_deferred_during_capture": self.defer,
                "gc_prior_enabled": self.prior_enabled, "gc_event_limit": self.event_limit,
                "gc_deferral_boundary": "frame start through frame drain and telemetry closing row/worker shutdown",
                "gc_scope": "collector interpreter only; explicit gc.collect remains possible"}

    def start(self):
        if self.enabled and not self._registered:
            gc.callbacks.append(self._callback)
            self._registered = True

    def observe(self, phase, info):
        if len(self.events) >= self.event_limit:
            self.dropped += 1
            return
        self.events.append({"monotonic_ns": time.monotonic_ns(), "thread_cpu_ns": time.thread_time_ns(),
                            "python_thread_id": threading.get_ident(), "native_tid": threading.get_native_id(),
                            "phase": phase, "generation": info.get("generation"),
                            "collected": info.get("collected"), "uncollectable": info.get("uncollectable")})

    def begin_capture(self):
        if not self.defer:
            return
        if self._window is not None:
            raise RuntimeError("collector GC deferral is already active")
        window = {"requested_ns": time.monotonic_ns(), "previous_enabled": gc.isenabled()}
        gc.disable()
        window["disabled_ns"] = time.monotonic_ns()
        self.windows.append(window)
        self._window = window

    def end_capture(self):
        if self._window is None:
            return
        self._window["end_ns"] = time.monotonic_ns()
        if self._window["previous_enabled"]:
            gc.enable()
        else:
            gc.disable()
        self._window["restored_ns"] = time.monotonic_ns()
        self._window["restored_enabled"] = gc.isenabled()
        self._window = None

    def close(self):
        self.end_capture()
        if self._registered:
            gc.callbacks.remove(self._callback)
            self._registered = False
        if self.enabled:
            with (self.output / "collector-gc.jsonl").open("w") as out:
                for event in self.events:
                    out.write(json.dumps(event, separators=(",", ":")) + "\n")
            self.persisted = True

    def summary(self):
        return {**self.metadata(), "clock": "CLOCK_MONOTONIC", "units": "ns",
                "events": len(self.events), "dropped": self.dropped, "persisted": self.persisted,
                "windows": self.windows, "active": self._window is not None,
                "valid": not self.enabled or (self.persisted and not self.dropped and self._window is None),
                "file": "collector-gc.jsonl" if self.enabled else None,
                "interpretation": "callback bounds observe collector GC; overlap alone is not causal proof"}


class SmapsSchedule(NamedTuple):
    block_ns: int
    block_count: int
    initially_enabled: bool
    start_ns: int = None

    @classmethod
    def create(cls, seconds, block_seconds, initially_enabled):
        if not math.isfinite(block_seconds) or block_seconds <= 4 or not math.isfinite(block_seconds * 1e9):
            raise ValueError("smaps-block-seconds must be finite and greater than the two 2 s guards")
        if not math.isfinite(seconds) or seconds <= 0 or not math.isfinite(seconds * 1e9):
            raise ValueError("smaps schedule duration must be positive and finite in nanoseconds")
        block_ns, total_ns = round(block_seconds * 1e9), round(seconds * 1e9)
        if block_ns <= 4_000_000_000:
            raise ValueError("smaps-block-seconds must leave a non-empty core at nanosecond resolution")
        count, remainder = divmod(total_ns, block_ns)
        if remainder or count < 4 or count % 2:
            raise ValueError("smaps schedule needs an even number of complete blocks, at least four; the first two are qualification")
        return cls(block_ns, count, initially_enabled)

    def mode(self, index):
        enabled = self.initially_enabled if index % 2 == 0 else not self.initially_enabled
        return "periodic" if enabled else "disabled"

    def metadata(self):
        blocks = []
        for index in range(self.block_count):
            start = None if self.start_ns is None else self.start_ns + index * self.block_ns
            end = None if start is None else start + self.block_ns
            blocks.append({"index": index, "mode": self.mode(index), "start_ns": start, "end_ns": end,
                           "core_start_ns": None if start is None else start + 2_000_000_000,
                           "core_end_ns": None if end is None else end - 2_000_000_000,
                           "qualification": index < 2})
        return {"clock": "CLOCK_MONOTONIC", "anchor": "frames start.now_ns", "start_ns": self.start_ns,
                "block_seconds": self.block_ns / 1e9, "block_ns": self.block_ns, "block_count": self.block_count,
                "guard_ns": 2_000_000_000, "discard_initial_blocks": 2, "initial_mode": self.mode(0),
                "diagnostic": True, "blocks": blocks}


class Telemetry:
    MEM_FIELDS = {"MemTotal", "MemFree", "MemAvailable", "Buffers", "Cached",
                  "SwapCached", "SwapTotal", "SwapFree", "Dirty", "Writeback",
                  "AnonPages", "Mapped", "Shmem", "Slab", "SReclaimable",
                  "SUnreclaim", "PageTables", "Unevictable", "Mlocked",
                  "AnonHugePages", "ShmemHugePages", "FileHugePages"}
    VM_FIELDS = {"pgfault", "pgmajfault", "pgpgin", "pgpgout", "pswpin", "pswpout",
                 "oom_kill", "compact_stall", "compact_fail", "compact_success"}
    SCHED_FIELDS = {"se.sum_exec_runtime", "se.nr_migrations", "nr_switches",
                    "nr_voluntary_switches", "nr_involuntary_switches", "policy", "prio",
                    "uclamp.min", "uclamp.max", "effective uclamp.min", "effective uclamp.max",
                    "se.statistics.wait_sum", "se.statistics.wait_count", "se.statistics.wait_max"}
    SMAPS_FIELDS = {"Rss", "Pss", "Pss_Dirty", "Pss_Anon", "Pss_File", "Pss_Shmem",
                    "Shared_Clean", "Shared_Dirty", "Private_Clean", "Private_Dirty",
                    "Private_Hugetlb", "Shared_Hugetlb", "Referenced", "Anonymous", "KSM",
                    "LazyFree", "AnonHugePages", "ShmemPmdMapped", "FilePmdMapped", "Swap",
                    "SwapPss", "Locked"}

    def __init__(self, output, period, enabled=True, memory_period=1.0, smaps_enabled=True, smaps_schedule=None,
                 write_diagnostics=False, write_record_limit=100_000):
        self.output, self.period, self.enabled = output, period, enabled
        if not math.isfinite(memory_period) or memory_period <= 0:
            raise ValueError("memory period must be positive and finite")
        self.memory_period = memory_period
        self.smaps_enabled = smaps_enabled
        if smaps_schedule and (not enabled or smaps_schedule.initially_enabled != smaps_enabled):
            raise ValueError("smaps schedule requires telemetry and its configured initial smaps state")
        self.memory_mode = "alternating" if smaps_schedule else ("periodic" if smaps_enabled else "disabled")
        self._schedule_plan = smaps_schedule
        self._published_schedule = None
        self._active_schedule = None
        self._schedule_lock = threading.Lock()
        self._schedule_position = -1
        self._memory_transitions = []
        self._previous_sample_end_ns = None
        self._previous_memory_sample_end_ns = None
        self.pid = None
        self.stop = threading.Event()
        self.errors = {}
        self.failures = []
        self.paths = []
        self.metadata = {}
        self._timings = []
        if write_record_limit <= 0:
            raise ValueError("write diagnostic limit must be positive")
        self.write_diagnostics = write_diagnostics
        self._write_record_limit = write_record_limit
        self._write_records = []
        self._write_records_dropped = 0
        self._write_failed_attempts = 0
        self._write_diagnostics_persisted = False
        self._timing_lock = threading.Lock()
        self._closing_target_ns = None
        self._closing_ready = threading.Event()
        self._sensor_cost = {}
        self._memory_pid = None
        self._memory = None
        self._memory_sample_ns = None
        self._memory_sample_end_ns = None
        self._timerslack_unavailable = None
        self._timerslack_probe_ns = None
        self.thread = threading.Thread(target=self.run, name="host-telemetry")
        if not enabled:
            return
        patterns = [
            "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq",
            "/sys/devices/system/cpu/cpu[0-9]*/thermal_throttle/*throttle_count",
            "/sys/devices/system/cpu/cpu[0-9]*/thermal_throttle/*throttle_total_time_ms",
            "/sys/class/drm/card*/gt/gt*/rps_act_freq_mhz",
            "/sys/class/drm/card*/gt/gt*/rps_cur_freq_mhz",
            "/sys/class/drm/card*/gt/gt*/rps_min_freq_mhz",
            "/sys/class/drm/card*/gt/gt*/rps_max_freq_mhz",
            "/sys/class/drm/card*/gt/gt*/rps_boost_freq_mhz",
            "/sys/class/drm/card*/gt/gt*/rc6_residency_ms",
            "/sys/class/drm/card*/gt/gt*/throttle_reason_*",
            "/sys/class/powercap/intel-rapl*/energy_uj",
            "/sys/class/powercap/intel-rapl*/constraint_*_power_limit_uw",
            "/sys/class/powercap/intel-rapl*/constraint_*_time_window_us",
            "/sys/class/powercap/intel-rapl*/enabled",
            "/sys/class/power_supply/*/online",
        ]
        # A radio temperature query can ask firmware to work on every sample.
        # The thermal experiment needs CPU temperatures, not every hwmon device.
        for directory in glob.glob("/sys/class/hwmon/hwmon*"):
            name = read(f"{directory}/name")
            self.metadata[f"{directory}/name"] = name
            if isinstance(name, str) and name in {"coretemp", "k10temp", "zenpower", "k8temp"}:
                patterns.append(f"{directory}/temp*_input")
                for label in glob.glob(f"{directory}/temp*_label"):
                    self.metadata[label] = read(label)
        for pattern in [
            "/sys/bus/event_source/devices/cpu_*/cpus",
            "/sys/devices/system/cpu/cpu[0-9]*/cpu_capacity",
            "/sys/devices/system/cpu/cpu[0-9]*/topology/thread_siblings_list",
            "/sys/devices/system/cpu/cpufreq/policy*/scaling_governor",
            "/sys/devices/system/cpu/cpufreq/policy*/energy_performance_preference",
            "/sys/class/powercap/intel-rapl*/name",
            "/sys/class/powercap/intel-rapl*/max_energy_range_uj",
            "/sys/class/powercap/intel-rapl*/constraint_*_name",
            "/sys/kernel/sched_ext/state",
            "/proc/sys/kernel/sched_schedstats",
            "/proc/sys/kernel/perf_event_paranoid",
        ]:
            for path in glob.glob(pattern):
                self.metadata[path] = read(path)
        seen = set()
        for pattern in patterns:
            for p in glob.glob(pattern):
                canonical = os.path.realpath(p)
                if canonical in seen:
                    continue
                seen.add(canonical)
                value = read(p)
                if isinstance(value, str):
                    self.paths.append(p)
                else:
                    self.errors[p] = value
        self.paths = sorted(set(self.paths))
        self._sensor_cost = {p: {"count": 0, "total_ns": 0, "max_ns": 0} for p in self.paths}
        self._disks = {Path(p).name for p in glob.glob("/sys/block/*")}

    def arm_smaps_schedule(self, start_ns):
        if not self._schedule_plan or type(start_ns) is not int or start_ns < 0:
            raise ValueError("smaps schedule needs the frames-start monotonic timestamp")
        with self._schedule_lock:
            if self._published_schedule is not None:
                raise RuntimeError("smaps schedule was already anchored")
            # The input thread publishes immutable deadlines, never a live mode
            # flag: an ON read may still be in flight when frames start returns.
            self._published_schedule = self._schedule_plan._replace(start_ns=start_ns)

    def memory_metadata(self):
        with self._schedule_lock:
            schedule = self._published_schedule or self._schedule_plan
        return {"memory_mode": self.memory_mode, "memory_period_seconds": self.memory_period,
                "memory_schedule": schedule.metadata() if schedule else None}

    def _apply_smaps_schedule(self, now):
        if not self._schedule_plan:
            return
        if self._active_schedule is None:
            with self._schedule_lock:
                self._active_schedule = self._published_schedule
        schedule = self._active_schedule
        if schedule is None or now < schedule.start_ns:
            return
        position = min((now - schedule.start_ns) // schedule.block_ns, schedule.block_count)
        if position == self._schedule_position:
            return
        mode = ("periodic" if self.smaps_enabled else "disabled") if position == schedule.block_count else schedule.mode(position)
        transition = {"block_index": position if position < schedule.block_count else None,
                      "phase": "block" if position < schedule.block_count else "post_schedule",
                      "nominal_ns": schedule.start_ns + position * schedule.block_ns,
                      "old_mode": "periodic" if self.smaps_enabled else "disabled",
                      "new_mode": mode, "previous_sample_end_ns": self._previous_sample_end_ns,
                      "previous_memory_sample_end_ns": self._previous_memory_sample_end_ns,
                      "skipped_block_indices": list(range(self._schedule_position + 1, position))}
        if mode == "periodic" and (not self.smaps_enabled or position < schedule.block_count):
            # A skipped OFF block must not masquerade as an uninterrupted ON
            # cache; each observed ON block begins with a fresh attempt.
            self._memory = self._memory_sample_ns = self._memory_sample_end_ns = None
        transition["applied_ns"] = time.monotonic_ns()
        transition["lateness_ns"] = transition["applied_ns"] - transition["nominal_ns"]
        self.smaps_enabled = mode == "periodic"
        self._schedule_position = position
        with self._timing_lock:
            self._memory_transitions.append(transition)

    def _memory_row_state(self):
        block, phase = None, None
        if self._schedule_plan:
            phase = "pre_schedule"
            if self._schedule_position >= self._schedule_plan.block_count:
                phase = "post_schedule"
            elif self._schedule_position >= 0:
                block, phase = self._schedule_position, "block"
        return {"memory_mode": "periodic" if self.smaps_enabled else "disabled",
                "memory_block_index": block, "memory_schedule_phase": phase}

    @staticmethod
    def number(value):
        try:
            return int(value)
        except ValueError:
            try:
                return float(value)
            except ValueError:
                return value

    @classmethod
    def pairs(cls, value, wanted=None):
        if not isinstance(value, str):
            return value
        result = {}
        for line in value.splitlines():
            key, sep, rest = line.partition(":")
            key = key.strip()
            if sep and (wanted is None or key in wanted):
                fields = rest.split()
                if fields:
                    result[key] = cls.number(fields[0])
        return result

    def system_sample(self, get):
        result = {}
        value = get("/proc/stat")
        if isinstance(value, str):
            stat = {}
            for line in value.splitlines():
                key, *fields = line.split()
                if key.startswith("cpu"):
                    stat[key] = [int(x) for x in fields]
                elif key in {"intr", "ctxt", "processes", "procs_running", "procs_blocked"}:
                    stat[key] = int(fields[0])
                elif key == "softirq":
                    stat[key] = [int(x) for x in fields]
            result["stat"] = stat
        else:
            result["stat"] = value
        value = get("/proc/vmstat")
        result["vmstat"] = ({key: int(count) for key, count in (line.split() for line in value.splitlines())
                             if key in self.VM_FIELDS or key.startswith(("pgscan_", "pgsteal_", "allocstall_", "thp_"))}
                            if isinstance(value, str) else value)
        result["meminfo_kib"] = self.pairs(get("/proc/meminfo"), self.MEM_FIELDS)
        value = get("/proc/diskstats")
        result["diskstats"] = ({f[2]: [int(x) for x in f[3:]]
                                for f in (line.split() for line in value.splitlines())
                                if len(f) >= 14 and f[2] in self._disks}
                               if isinstance(value, str) else value)
        pressure = {}
        for kind in ["cpu", "memory", "io"]:
            value = get(f"/proc/pressure/{kind}")
            if isinstance(value, str):
                pressure[kind] = {f[0]: {key: self.number(count)
                                        for key, count in (x.split("=", 1) for x in f[1:])}
                                  for f in (line.split() for line in value.splitlines())}
            else:
                pressure[kind] = value
        result["pressure"] = pressure
        return result

    def drm_sample(self, base, get, errors):
        clients = {}
        try:
            fds = os.listdir(base + "/fd")
        except OSError as e:
            errors[base + "/fd"] = {"error": e.errno}
            return clients
        for fd in fds:
            try:
                target = os.readlink(base + "/fd/" + fd)
            except OSError:
                continue
            if not target.startswith("/dev/dri/"):
                continue
            value = get(base + "/fdinfo/" + fd)
            if not isinstance(value, str):
                continue
            fields = {}
            for line in value.splitlines():
                if line.startswith("drm-"):
                    key, _, rest = line.partition(":")
                    fields[key] = rest.strip()
            if "drm-client-id" not in fields:
                continue
            key = fields.get("drm-pdev", fields.get("drm-driver", "")) + ":" + fields["drm-client-id"]
            if key in clients:
                clients[key]["fds"].append(int(fd))
            else:
                clients[key] = {"fds": [int(fd)], "fields": fields}
        return clients

    def sample(self):
        start = time.monotonic_ns()
        row = {"monotonic_ns": start, "supervisor_cpu_ns": time.process_time_ns(),
               "telemetry_thread_cpu_ns": time.thread_time_ns()}
        errors, stages = {}, {}

        def get(path):
            value = read(path)
            if not isinstance(value, str):
                errors[str(path)] = value
            return value

        def timed(name, fn):
            wall, cpu = time.monotonic_ns(), time.thread_time_ns()
            value = fn()
            cost = stages.setdefault(name, {"wall_ns": 0, "thread_cpu_ns": 0})
            cost["wall_ns"] += time.monotonic_ns() - wall
            cost["thread_cpu_ns"] += time.thread_time_ns() - cpu
            return value

        sensors, slow_sensors = {}, []
        stage_start, stage_cpu = time.monotonic_ns(), time.thread_time_ns()
        for path in self.paths:
            before = time.monotonic_ns()
            value = get(path)
            sensors[path] = self.number(value) if isinstance(value, str) else value
            duration = time.monotonic_ns() - before
            cost = self._sensor_cost[path]
            cost["count"] += 1
            cost["total_ns"] += duration
            cost["max_ns"] = max(cost["max_ns"], duration)
            if duration >= 1_000_000:
                slow_sensors.append({"path": path, "wall_ns": duration})
        stages["sensors"] = {"wall_ns": time.monotonic_ns() - stage_start,
                             "thread_cpu_ns": time.thread_time_ns() - stage_cpu}
        row["sensors"], row["slow_sensors"] = sensors, slow_sensors
        row["system"] = timed("system", lambda: self.system_sample(get))
        if self.pid:
            base = f"/proc/{self.pid}"
            row["pid"] = self.pid
            row["process"] = timed("process_stat", lambda: proc_stat(base + "/stat"))
            if self.pid != self._memory_pid:
                self._memory_pid = self.pid
                self._memory_sample_ns = None
                self._timerslack_unavailable = None
            now = time.monotonic_ns()
            self._apply_smaps_schedule(now)
            memory_due = self.smaps_enabled and (self._memory_sample_ns is None
                                                   or now - self._memory_sample_ns >= self.memory_period * 1e9)
            if memory_due:
                # In sn03 all 170 smaps reads overlapped submission hitches.
                # That timing association is not causal proof, and a one-second
                # cadence is not established as necessary for memory slopes.
                # Keep a smaps-only control; process.stat still supplies RSS.
                self._memory_sample_ns = time.monotonic_ns()
                self._memory = timed("smaps_rollup", lambda: self.pairs(get(base + "/smaps_rollup"), self.SMAPS_FIELDS))
                self._memory_sample_end_ns = time.monotonic_ns()
                self._previous_memory_sample_end_ns = self._memory_sample_end_ns
                if all(k in self._memory for k in ["Private_Clean", "Private_Dirty", "Private_Hugetlb"]):
                    self._memory["Uss"] = sum(self._memory[k] for k in ["Private_Clean", "Private_Dirty", "Private_Hugetlb"])
            row["memory_kib"] = self._memory if self.smaps_enabled else None
            row["memory_sample_ns"] = self._memory_sample_ns if self.smaps_enabled else None
            row["memory_sample_end_ns"] = self._memory_sample_end_ns if self.smaps_enabled else None
            row["memory_sampled"] = memory_due
            row["io"] = timed("process_io", lambda: self.pairs(get(base + "/io")))
            if self._timerslack_unavailable is None:
                self._timerslack_probe_ns = time.monotonic_ns()
                slack = timed("timerslack", lambda: get(base + "/timerslack_ns"))
                if isinstance(slack, dict) and slack.get("error") in (1, 13):
                    self._timerslack_unavailable = slack
                    self.errors[base + "/timerslack_ns"] = slack
            else:
                slack = self._timerslack_unavailable
            row["timerslack_ns"] = slack
            row["timerslack_probe_ns"] = self._timerslack_probe_ns
            row["timerslack_cached_unavailable"] = self._timerslack_unavailable is not None
            threads = {}
            try:
                tids = os.listdir(base + "/task")
            except OSError as e:
                errors[base + "/task"] = {"error": e.errno}
                tids = []
            for tid in tids:
                task = base + "/task/" + tid
                st = timed("thread_stat", lambda: proc_stat(task + "/stat"))
                if "error" in st:
                    errors[task + "/stat"] = st
                    continue
                st["sched"] = timed("thread_sched", lambda: self.pairs(get(task + "/sched"), self.SCHED_FIELDS))
                st["wchan"] = timed("thread_wchan", lambda: get(task + "/wchan"))
                before, before_cpu = time.monotonic_ns(), time.thread_time_ns()
                try:
                    st["affinity"] = sorted(os.sched_getaffinity(int(tid)))
                except OSError as e:
                    st["affinity"] = {"error": e.errno}
                cost = stages.setdefault("thread_affinity", {"wall_ns": 0, "thread_cpu_ns": 0})
                cost["wall_ns"] += time.monotonic_ns() - before
                cost["thread_cpu_ns"] += time.thread_time_ns() - before_cpu
                threads[tid] = st
            row["threads"] = threads
            row["drm_clients"] = timed("drm", lambda: self.drm_sample(base, get, errors))
        row["read_errors"], row["stages"] = errors, stages
        row.update(self._memory_row_state())
        row["sample_end_ns"] = time.monotonic_ns()
        self._previous_sample_end_ns = row["sample_end_ns"]
        row["sample_duration_ns"] = row["sample_end_ns"] - start
        if "memory_sample_ns" in row:
            sampled = row["memory_sample_ns"]
            row["memory_age_ns"] = row["sample_end_ns"] - sampled if sampled is not None else None
        return row

    def capabilities(self):
        return {"paths": self.paths, "errors": self.errors,
                 "metadata": self.metadata, "period_seconds": self.period, "clock": "CLOCK_MONOTONIC",
                 "schema_version": 5, "enabled": self.enabled, "cpu_ticks_per_second": HZ,
                 "write_diagnostics": self.write_diagnostic_summary(),
                 **self.memory_metadata(),
                 "notes": {"cpu": "last observed CPU; sched.se.nr_migrations is a counter, not sampled residency",
                           "supervisor_cpu_ns": "all Python threads, including MCP and input",
                           "telemetry_thread_cpu_ns": "only the telemetry thread",
                           "sched_runtime": "se.sum_exec_runtime is milliseconds",
                           "sched_wait": "wait statistics may be absent when sched_schedstats is zero",
                           "pressure_total": "microseconds of pressure, cumulative",
                           "drm_clients": "deduplicated by PCI device and drm-client-id; field units retained",
                           "memory": "memory_mode is the configured smaps policy; each row records its actual periodic/disabled state; disabled reads leave values, bounds and age null; enabled describes the whole sampler; memory_sampled marks a read attempt, including errors; RSS pages in process.stat retain fast cadence",
                           "memory_schedule": "anchored once to frames start.now_ns; only the sampler applies transitions before memory acquisition; capabilities are refreshed at shutdown; guard cores stay fixed and cadence slowdown is an outcome",
                           "timerslack": "EPERM/EACCES cached for this PID; probe time retained; no permission change is attempted",
                           "timestamp": "start of sequential sample; stages and duration bound observation skew",
                           "encode_write": "cost is available in telemetry-summary.json only, because it is measured after encoding each row",
                           "diskstats": "kernel field order starting at reads completed, whole block devices only"}}

    def write_diagnostic_summary(self):
        return {"enabled": self.write_diagnostics, "record_limit": self._write_record_limit,
                "attempts": len(self._write_records) + self._write_records_dropped,
                "recorded_attempts": len(self._write_records), "dropped": self._write_records_dropped,
                "failed_attempts": self._write_failed_attempts,
                "persisted": self._write_diagnostics_persisted,
                "valid": not self.write_diagnostics or (self._write_diagnostics_persisted
                            and not self._write_records_dropped and not self._write_failed_attempts),
                "file": "telemetry-writes.jsonl" if self.write_diagnostics else None,
                "scope": "synchronous encoding/write acceptance; not fsync or storage durability"}

    def write_row(self, out, row):
        if not self.write_diagnostics:
            out.write(json.dumps(row, separators=(",", ":")) + "\n")
            return
        # The r06 gaps occurred after sample_end_ns. A cost added to the row
        # after writing it was visible only as an aggregate, hiding the bounds.
        record = {"sample_ns": row["monotonic_ns"], "sample_end_ns": row["sample_end_ns"],
                  "native_tid": threading.get_native_id(), "complete": False}
        if len(self._write_records) < self._write_record_limit:
            self._write_records.append(record)
        else:
            self._write_records_dropped += 1
        try:
            record["encode_start_ns"], record["encode_cpu_start_ns"] = time.monotonic_ns(), time.thread_time_ns()
            encoded = json.dumps(row, separators=(",", ":")) + "\n"
            record["encode_end_ns"], record["encode_cpu_end_ns"] = time.monotonic_ns(), time.thread_time_ns()
            record["bytes"] = len(encoded)
            record["write_start_ns"], record["write_cpu_start_ns"] = time.monotonic_ns(), time.thread_time_ns()
            out.write(encoded)
            record["complete"] = True
        except BaseException as e:
            record["error_type"] = type(e).__name__
            self._write_failed_attempts += 1
            raise
        finally:
            record["attempt_end_ns"], record["attempt_cpu_end_ns"] = time.monotonic_ns(), time.thread_time_ns()
            if "write_start_ns" in record:
                record["write_end_ns"], record["write_cpu_end_ns"] = record["attempt_end_ns"], record["attempt_cpu_end_ns"]

    def persist_write_diagnostics(self):
        if self.write_diagnostics:
            with (self.output / "telemetry-writes.jsonl").open("w") as out:
                for record in self._write_records:
                    out.write(json.dumps(record, separators=(",", ":")) + "\n")
            self._write_diagnostics_persisted = True

    def run(self):
        try:
            dump(self.output / "telemetry-capabilities.json", self.capabilities())
        except Exception as e:
            self.failures.append({"monotonic_ns": time.monotonic_ns(), "error": repr(e)})
            self.stop.set()
            self._closing_ready.set()
            return
        if not self.enabled:
            return
        deadline = time.monotonic_ns()
        try:
            with (self.output / "telemetry.jsonl").open("w") as out:
                while not self.stop.is_set():
                    row = self.sample()
                    before, before_cpu = time.monotonic_ns(), time.thread_time_ns()
                    self.write_row(out, row)
                    row["stages"]["encode_write"] = {"wall_ns": time.monotonic_ns() - before,
                                                       "thread_cpu_ns": time.thread_time_ns() - before_cpu}
                    with self._timing_lock:
                        self._timings.append({"monotonic_ns": row["monotonic_ns"],
                                              "work_ns": time.monotonic_ns() - row["monotonic_ns"],
                                              "thread_cpu_ns": row["telemetry_thread_cpu_ns"],
                                              "supervisor_cpu_ns": row["supervisor_cpu_ns"],
                                              "sample_end_ns": row["sample_end_ns"],
                                              **{k: row.get(k) for k in ("memory_sampled", "memory_sample_ns",
                                                  "memory_sample_end_ns", "memory_mode", "memory_block_index")},
                                              "stages": row["stages"], "read_errors": row["read_errors"]})
                        if self._closing_target_ns is not None and row["monotonic_ns"] >= self._closing_target_ns:
                            self.stop.set()
                            self._closing_ready.set()
                    deadline += round(self.period * 1e9)
                    now = time.monotonic_ns()
                    if deadline < now:
                        # Catch-up bursts would consume more of the core after a
                        # slow read. Keep the missed deadline visible in the gap.
                        deadline = now
                    self.stop.wait(max(0, (deadline - time.monotonic_ns()) / 1e9))
        except Exception as e:
            self.failures.append({"monotonic_ns": time.monotonic_ns(), "error": repr(e)})
            self.stop.set()
        finally:
            try:
                self.persist_write_diagnostics()
                dump(self.output / "telemetry-summary.json", self.summary())
                dump(self.output / "telemetry-capabilities.json", self.capabilities())
            except Exception as e:
                self.failures.append({"monotonic_ns": time.monotonic_ns(), "error": repr(e)})
            finally:
                self._closing_ready.set()

    def finish(self, end_ns=None, timeout=5):
        # d4 restored GC while its last pre-end sample was still acquiring.
        # Coverage needs a completed row starting after end_ns, not merely a
        # pre-end row which finishes later. Only request shutdown after input.
        record = {"target_end_ns": end_ns, "requested_ns": time.monotonic_ns(),
                  "closing_sample_ns": None, "closing_sample_end_ns": None, "errors": []}
        deadline = time.monotonic() + timeout
        try:
            if self.enabled and end_ns is not None:
                with self._timing_lock:
                    self._closing_target_ns = end_ns
                    covered = bool(self._timings and self._timings[-1]["monotonic_ns"] >= end_ns)
                    if covered:
                        self.stop.set()
                        self._closing_ready.set()
                if not covered and self.thread.ident is not None:
                    self._closing_ready.wait(max(0, deadline - time.monotonic()))
                with self._timing_lock:
                    row = self._timings[-1] if self._timings else None
                    if row is None or row["monotonic_ns"] < end_ns:
                        record["errors"].append("telemetry closing row did not complete")
                    else:
                        record["closing_sample_ns"] = row["monotonic_ns"]
                        record["closing_sample_end_ns"] = row["sample_end_ns"]
        finally:
            self.stop.set()
            if self.thread.ident is not None:
                self.thread.join(timeout=max(0, deadline - time.monotonic()))
            record["worker_stopped"] = not self.thread.is_alive()
            if not record["worker_stopped"]:
                record["errors"].append("telemetry thread failed to stop")
            record["finished_ns"] = time.monotonic_ns()
        record["complete"] = not record["errors"]
        return record

    def summary(self, start_ns=None, end_ns=None):
        with self._timing_lock:
            timings = list(self._timings)
            transitions = list(self._memory_transitions)
        selected = [r for r in timings if (start_ns is None or r["monotonic_ns"] >= start_ns)
                    and (end_ns is None or r["monotonic_ns"] <= end_ns)]
        gaps = [(b["monotonic_ns"] - a["monotonic_ns"]) / 1e6 for a, b in zip(timings, timings[1:])
                if (start_ns is None or b["monotonic_ns"] >= start_ns)
                and (end_ns is None or a["monotonic_ns"] <= end_ns)]
        failures = [r for r in self.failures if (start_ns is None or r["monotonic_ns"] >= start_ns)
                    and (end_ns is None or r["monotonic_ns"] <= end_ns)]
        stage_names = {name for row in selected for name in row["stages"]}
        stages = {}
        for name in stage_names:
            costs = [r["stages"][name] for r in selected if name in r["stages"]]
            stages[name] = {"median_ms": statistics.median(c["wall_ns"] for c in costs) / 1e6,
                            "max_ms": max(c["wall_ns"] for c in costs) / 1e6,
                            "thread_cpu_seconds": sum(c["thread_cpu_ns"] for c in costs) / 1e9}
        coverage = bool(timings) and (start_ns is None or timings[0]["monotonic_ns"] <= start_ns) \
            and (end_ns is None or timings[-1]["monotonic_ns"] >= end_ns)
        result = {"enabled": self.enabled, "samples": len(selected), "coverage_complete": coverage,
                  **self.memory_metadata(), "memory_transitions": transitions,
                  "write_diagnostics": self.write_diagnostic_summary(),
                  "max_gap_ms": max(gaps, default=None), "gaps_over_200ms": sum(g > 200 for g in gaps),
                  "max_work_ms": max((r["work_ns"] / 1e6 for r in selected), default=None),
                  "failures": failures, "all_failures": list(self.failures), "stages": stages,
                  "unavailable_sensors": self.errors,
                  "samples_with_read_errors": sum(bool(r["read_errors"]) for r in selected),
                  "sampling_valid": bool(selected) and coverage and not failures and all(g <= 200 for g in gaps)
                                    and not self._write_records_dropped and not self._write_failed_attempts}
        result["sampling_valid_definition"] = "cadence and coverage only; unavailable sensors and read errors remain separate"
        if result["memory_schedule"] and result["memory_schedule"]["start_ns"] is not None:
            result["memory_blocks"] = smaps_block_observations(result["memory_schedule"], transitions, timings,
                                                               start_ns, end_ns)
            result["memory_block_validity_definition"] = "fixed-core observer checks only; workload acceptance remains offline; missing observations are unresolved, cadence slowdown and guard intervals remain outcomes"
        if len(selected) >= 2:
            first, last = selected[0], selected[-1]
            elapsed = last["monotonic_ns"] - first["monotonic_ns"]
            result["telemetry_thread_cpu_percent"] = 100 * (last["thread_cpu_ns"] - first["thread_cpu_ns"]) / elapsed
            result["supervisor_cpu_percent"] = 100 * (last["supervisor_cpu_ns"] - first["supervisor_cpu_ns"]) / elapsed
        result["sensor_cost_all_samples"] = sorted(
            ({"path": p, "mean_ms": c["total_ns"] / c["count"] / 1e6, "max_ms": c["max_ns"] / 1e6}
             for p, c in self._sensor_cost.items() if c["count"]), key=lambda c: c["mean_ms"], reverse=True)
        return result


def smaps_block_observations(schedule, transitions, rows, start_ns=None, end_ns=None):
    attempts = [r for r in rows if r.get("memory_sampled")]
    result = []
    for block in schedule["blocks"]:
        lo, hi = block["core_start_ns"], block["core_end_ns"]
        applied = next((t for t in transitions if t["phase"] == "block"
                        and t["block_index"] == block["index"]), None)
        wrong_transitions = [t for t in transitions if lo < t["applied_ns"] < hi
                             and (t["phase"] != "block" or t["block_index"] != block["index"])]
        overlapping = [r for r in attempts if r["memory_sample_ns"] < hi and r["memory_sample_end_ns"] > lo]
        failed = [r for r in overlapping if any(p.endswith("/smaps_rollup") for p in r["read_errors"])]
        complete = [r for r in rows if lo <= r["monotonic_ns"] and r["sample_end_ns"] <= hi]
        wrong_rows = [r for r in complete if r["memory_mode"] != block["mode"]
                      or r["memory_block_index"] != block["index"]]
        phase_pure = bool(applied and applied["applied_ns"] <= lo and not wrong_transitions and not wrong_rows
                          and (block["mode"] == "periodic" or not overlapping))
        if phase_pure and not complete:
            phase_pure = None
        covered = None if start_ns is None or end_ns is None else start_ns <= lo and hi <= end_ns
        intervention = len(overlapping) > len(failed) if block["mode"] == "periodic" else not overlapping
        result.append({**block, "applied_ns": applied["applied_ns"] if applied else None,
                       "phase_pure": phase_pure, "core_within_input_capture": covered,
                       "complete_rows": len(complete), "rows_with_wrong_state": len(wrong_rows),
                       "observation_status": "complete_rows_observed" if complete else "no_complete_rows",
                       "smaps_attempts_overlapping_core": len(overlapping),
                       "smaps_attempts_with_read_errors": len(failed),
                       "smaps_attempt_bounds_overlapping_core": [[r["memory_sample_ns"], r["memory_sample_end_ns"]]
                                                                 for r in overlapping],
                       "eligible_for_contrast": not block["qualification"] and phase_pure is True
                                                and covered is True and intervention})
    return result


def quantile(values, q):
    data = sorted(values)
    pos = (len(data) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return data[lo] + (data[hi] - data[lo]) * (pos - lo)


def frame_summary(events, start_ns, end_ns):
    all_entries = sorted((e for e in events if e["phase"] == "entry"
                          and e["monotonic_ns"] <= end_ns), key=lambda e: e["seq"])
    entries = [e for e in all_entries if e["monotonic_ns"] >= start_ns]
    streams = {}
    for e in entries:
        key = f"{e['backend']}:{e['tid']}"
        streams[key] = streams.get(key, 0) + 1
    if len(streams) > 1:
        return {"streams": streams, "error": "multiple presenting threads/backends; analyse streams separately"}
    preceding = [e for e in all_entries if e["monotonic_ns"] < start_ns
                 and (not streams or f"{e['backend']}:{e['tid']}" in streams)]
    previous = preceding[-1] if preceding else None
    # A pause crossing the start boundary used to disappear when its preceding
    # entry was filtered out. If capture began too late to retain that entry,
    # keep the observed part as a censored gap instead of inventing an interval.
    paired_entries = ([previous] if previous else []) + entries
    intervals = [(b["monotonic_ns"] - a["monotonic_ns"]) / 1e6
                 for a, b in zip(paired_entries, paired_entries[1:])]
    returns = {e["call_id"]: e for e in events if e["phase"] == "return"}
    pending_at_end = [{"call_id": e["call_id"], "tid": e["tid"], "backend": e["backend"],
                       "duration_at_end_ms": (end_ns - e["monotonic_ns"]) / 1e6,
                       "return_observed": e["call_id"] in returns}
                      for e in paired_entries
                      if e["call_id"] not in returns or returns[e["call_id"]]["monotonic_ns"] > end_ns]
    edges = {"initial_gap_ms": ((entries[0]["monotonic_ns"] if entries else end_ns) - start_ns) / 1e6,
             "initial_gap_censored": previous is None,
             "initial_interval_ms": ((entries[0]["monotonic_ns"] - previous["monotonic_ns"]) / 1e6
                                     if previous and entries else None),
             "terminal_gap_ms": (end_ns - (paired_entries[-1]["monotonic_ns"]
                                            if paired_entries else start_ns)) / 1e6,
             "pending_calls_at_end": pending_at_end,
             "unreturned_calls": [e["call_id"] for e in paired_entries if e["call_id"] not in returns],
             "streams": streams}
    if not intervals:
        return {**edges, "error": "no complete frame intervals"}
    if any(dt <= 0 for dt in intervals):
        return {**edges, "error": "non-increasing frame timestamps"}
    p50 = quantile(intervals, .5)
    hitches = [{"monotonic_ns": b["monotonic_ns"], "interval_ms": dt}
               for b, dt in zip(paired_entries[1:], intervals) if dt > 2 * p50]
    nslow = max(1, math.ceil(len(intervals) * .01))
    by_call = {e["call_id"]: e for e in entries}
    durations = [(e["monotonic_ns"] - by_call[e["call_id"]]["monotonic_ns"]) / 1e6
                 for e in events if e["phase"] == "return" and e["call_id"] in by_call]
    return {**edges, "intervals": len(intervals), "p50_ms": p50, "p95_ms": quantile(intervals, .95),
            "p99_ms": quantile(intervals, .99), "max_ms": max(intervals),
            "one_percent_low_fps": 1000 / statistics.mean(sorted(intervals)[-nslow:]),
            "one_percent_low_definition": "reciprocal mean of slowest ceil(1%) submission intervals",
            "hitch_count": len(hitches), "hitches": hitches,
            "hitch_spacing_ms": [(b["monotonic_ns"] - a["monotonic_ns"]) / 1e6
                                  for a, b in zip(hitches, hitches[1:])],
            "present_duration_p99_ms": quantile(durations, .99) if durations else None,
            "present_duration_max_ms": max(durations) if durations else None,
            "boundary_hitch_count": int(edges["initial_gap_censored"] and edges["initial_gap_ms"] > 2 * p50)
                                      + int(edges["terminal_gap_ms"] > 2 * p50),
            "interval_definition": "complete intervals ending inside the window; censored boundary gaps are separate",
            "measure": "host presentation call entry intervals; not displayed frames"}


def drive(c, seconds, hz, sample_cpu=None):
    """Keep the MCP's motion workload, retaining delivery times and failures."""
    info = c.send("info")
    extent = re.search(r"extent=(\d+)x(\d+)", info)
    w, h = (int(extent[1]), int(extent[2])) if extent else (1280, 720)
    if w < 100 or h < 100:
        w, h = 1280, 720
    cx, cy = w // 2, h // 2
    box = [(cx - 40, cy - 40), (cx + 40, cy - 40), (cx + 40, cy + 40), (cx - 40, cy + 40)]
    cpu_before = sample_cpu() if sample_cpu else None
    start = time.monotonic_ns()
    deadline = start
    stop = start + int(seconds * 1e9)
    step = int(1e9 / hz)
    records = []
    while time.monotonic_ns() < stop:
        x, y = box[len(records) % 4]
        before = time.monotonic_ns()
        MCP.tool_move(c, {"x": x, "y": y})
        records.append({"scheduled_ns": deadline, "before_ns": before, "after_ns": time.monotonic_ns()})
        deadline += step
        now = time.monotonic_ns()
        if deadline < now - step:
            deadline = now + step
        time.sleep(max(0, min(stop, deadline) - now) / 1e9)
    end = time.monotonic_ns()
    cpu_after = sample_cpu() if sample_cpu else None
    return {"records": records, "start_ns": start, "end_ns": end,
            "cpu_before": cpu_before, "cpu_after": cpu_after}


def input_summary(capture):
    records, start, end = capture["records"], capture["start_ns"], capture["end_ns"]
    gaps = [(b["before_ns"] - a["before_ns"]) / 1e6 for a, b in zip(records, records[1:])]
    return {"motions": len(records), "hz": len(records) * 1e9 / (end - start),
            "start_ns": start, "end_ns": end, "max_gap_ms": max(gaps) if gaps else None,
            "p99_gap_ms": quantile(gaps, .99) if gaps else None,
            "max_mcp_roundtrip_ms": max(((r["after_ns"] - r["before_ns"]) / 1e6 for r in records), default=None)}


def cpu_sample(pid):
    start = time.monotonic_ns()
    stat = proc_stat(f"/proc/{pid}/stat")
    end = time.monotonic_ns()
    if "error" in stat:
        raise RuntimeError(f"cannot read test process CPU: {stat}")
    return {"stat": stat, "read_start_ns": start, "read_end_ns": end,
            "monotonic_ns": (start + end) // 2}


def readiness_markers(path, offset):
    # Read only complete native log lines. A callback already in the file
    # before the request must not turn a failed join into a Home benchmark.
    with path.open("rb") as source:
        source.seek(offset)
        data = source.read()
    complete = data.rfind(b"\n") + 1
    markers = []
    for line in data[:complete].splitlines(keepends=True):
        end = offset + len(line)
        if re.fullmatch(rb"\[roblox\] datamodel notification: HOME_PAGE_INTERACTIVE\s*", line):
            markers.append({"kind": "home_interactive", "log_offset": offset, "log_end": end})
        elif re.fullmatch(rb"\[roblox\] engine initialised\s*", line):
            markers.append({"kind": "engine_initialised", "log_offset": offset, "log_end": end})
        else:
            screen = re.fullmatch(rb"\[roblox\] app ready: (PlatformAccountRouter|Home|Landing)\s*", line)
            if screen:
                markers.append({"kind": "app_ready", "screen": screen[1].decode("ascii"),
                                "log_offset": offset, "log_end": end})
            else:
                loaded = re.fullmatch(rb"\[roblox\] (gameLoadedCallback|game loaded): place (-?[0-9]+)\s*", line)
                if loaded:
                    markers.append({"kind": "place_loaded", "place": int(loaded[2]),
                                    "callback": loaded[1].decode("ascii"), "log_offset": offset, "log_end": end})
        offset = end
    return offset, markers


def observe_home_readiness(state, markers):
    # rtprio-zero-diagnostic published into provisional Home before engine
    # initialisation. Match StartupLink's replacement-shell boundary as well
    # as interactivity, which successful controls sometimes emit only earlier.
    for marker in markers:
        kind = marker["kind"]
        if kind in {"home_interactive", "engine_initialised"}:
            state.setdefault(kind, marker)
        elif kind == "app_ready" and "engine_initialised" in state:
            screen = marker["screen"]
            if screen == "PlatformAccountRouter":
                state["replacement_router"] = marker
                state.pop("replacement_home", None)
            elif "replacement_router" in state:
                if screen == "Home":
                    state["replacement_home"] = marker
                elif screen == "Landing":
                    state.pop("replacement_home", None)
    for required in ("engine_initialised", "replacement_router", "replacement_home", "home_interactive"):
        if required not in state:
            state["stage"] = "waiting_" + required
            return False
    state["stage"] = "final_home_ready"
    return True


def prepare_late_join(c, log, place, timeout, client_alive, state):
    state.update(stage="waiting_engine_initialised", requested_place=place,
                 active_match_verified=False, loaded_callbacks=[])
    deadline = time.monotonic_ns() + round(timeout * 1e9)

    def next_markers(offset):
        if not client_alive():
            raise RuntimeError("client exited during late-join setup; inspect private client.log")
        if time.monotonic_ns() >= deadline:
            raise RuntimeError(f"late-join setup timeout ({state['stage']}); inspect private client.log")
        offset, markers = readiness_markers(log, offset)
        observed = time.monotonic_ns()
        if observed >= deadline:
            raise RuntimeError(f"late-join setup timeout ({state['stage']}); inspect private client.log")
        for marker in markers:
            marker["observed_ns"] = observed
        return offset, markers

    offset = 0
    while True:
        offset, markers = next_markers(offset)
        if observe_home_readiness(state, markers):
            break
        time.sleep(.1)
    # Snapshot immediately before the RPC: a fast callback may arrive before
    # the response, while callbacks from the app shell must remain excluded.
    offset = log.stat().st_size
    request = {"log_offset": offset, "before_ns": time.monotonic_ns(), "accepted": False}
    state.update(stage="requesting_place", request=request)
    remaining = (deadline - request["before_ns"]) / 1e9
    if remaining <= 0:
        raise RuntimeError("late-join setup timeout before request; inspect private client.log")
    try:
        reply = c.send(f"joinplace {place}", timeout=min(10, remaining))
    except (RuntimeError, OSError):
        raise RuntimeError("late-join request failed; inspect private client.log") from None
    finally:
        request["after_ns"] = time.monotonic_ns()
    # Cordial.send removes the wire's 'ok ' prefix and raises on 'err '.
    request["accepted"] = reply == "joinplace queued for the looper"
    if not request["accepted"]:
        raise RuntimeError("late-join request rejected; inspect private client.log")
    state["stage"] = "waiting_requested_place"
    while True:
        offset, markers = next_markers(offset)
        for marker in markers:
            if marker["kind"] == "place_loaded" and marker["place"] > 0:
                state["loaded_callbacks"].append(marker)
        matching = [m for m in state["loaded_callbacks"] if m["place"] == place]
        if matching:
            state.update(stage="requested_place_loaded", loaded_observed_ns=matching[0]["observed_ns"],
                         definition="native callback for requested place logged after the request boundary; server and active match unverified")
            return
        time.sleep(.1)


def place_id(value):
    if not re.fullmatch(r"[0-9]+", value) or not 0 < int(value) <= 2**64 - 1:
        raise argparse.ArgumentTypeError("place ID must be a positive unsigned 64-bit integer")
    return int(value)


class FrameReader:
    def __init__(self, c, output, capture):
        self.c, self.output = c, output
        self.cursor = capture["cursor"]
        self.capture_id = capture["capture_id"]
        self.counters = {k: capture[k] for k in ("dropped", "clock_errors")}
        self.events, self.losses, self.errors = [], [], []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="mcp-frames", daemon=True)
        self.stopped_cursor = None
        self.drain_complete = False

    def note_counters(self, reply):
        if reply["capture_id"] != self.capture_id:
            raise RuntimeError("frame capture changed during measurement")
        loss = {"lost": reply.get("lost", 0)}
        for key, before in self.counters.items():
            after = reply[key]
            if after < before:
                raise RuntimeError(f"frame {key} counter went backwards")
            loss[key] = after - before
            self.counters[key] = after
        if any(loss.values()):
            self.losses.append(loss)

    def read_batch(self, output):
        reply = json.loads(self.c.send(f"frames read {self.cursor} 4096"))
        output.write(json.dumps(reply, separators=(",", ":")) + "\n")
        if not self.cursor <= reply["next_cursor"] <= reply["latest_cursor"]:
            raise RuntimeError("invalid frame cursor progression")
        self.note_counters(reply)
        self.events.extend(e for e in reply["events"] if e["capture_id"] == self.capture_id)
        self.cursor = reply["next_cursor"]

    def run(self):
        try:
            with self.output.open("w") as output:
                while not self.stop.is_set():
                    self.read_batch(output)
                    self.stop.wait(.5)
        except Exception as e:
            self.errors.append(str(e))

    def close(self):
        self.stop.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=12)
        if self.thread.is_alive():
            raise RuntimeError("frame reader failed to stop")

    def finish(self, timeout=10):
        # A fixed sleep did not prove the final batch had been read. Stop new
        # entries, join the live reader, then explicitly reach the returned head.
        self.close()
        reply = json.loads(self.c.send("frames stop"))
        self.stopped_cursor = reply["cursor"]
        self.note_counters(reply)
        deadline = time.monotonic() + timeout
        with self.output.open("a") as output:
            while self.cursor < self.stopped_cursor:
                if time.monotonic() >= deadline:
                    raise RuntimeError("frame drain did not reach the stopped cursor")
                previous = self.cursor
                self.read_batch(output)
                if self.cursor == previous:
                    time.sleep(.001)
            # A return from a call already in progress can arrive after stop.
            # Take one last head snapshot; any still-open calls remain explicit
            # lower bounds in frame_summary rather than short completed calls.
            self.read_batch(output)
        self.drain_complete = self.cursor >= self.stopped_cursor


class TestProcess:
    def __init__(self, pid):
        # The launcher can exit while its engine ignores SIGTERM. A pidfd both
        # observes that engine independently and cannot signal a reused PID.
        self.pid = pid
        self.fd = os.pidfd_open(pid)

    def exited(self):
        return bool(select.select([self.fd], [], [], 0)[0])

    def send(self, sig):
        try:
            signal.pidfd_send_signal(self.fd, sig)
        except ProcessLookupError:
            pass

    def wait(self, timeout):
        return bool(select.select([self.fd], [], [], timeout)[0])

    def exit_status(self):
        # A startup SIGSEGV was hidden by the launcher's cleanup status of -15.
        # waitid cannot reap this grandchild. PIDFD_GET_INFO retains its actual
        # wait status even after the compositor reaps it, on supporting kernels.
        result = {"source": "PIDFD_GET_INFO", "available": False,
                  "raw_wait_status": None, "exit_code": None,
                  "signal": None, "core_dumped": None}
        data = bytearray(64)
        struct.pack_into("=Q", data, 0, 1 << 3)  # PIDFD_INFO_EXIT
        # linux/pidfd.h version 0 is 64 bytes; exit_code is at offset 60.
        request = (3 << 30) | (len(data) << 16) | (0xff << 8) | 11
        try:
            fcntl.ioctl(self.fd, request, data, True)
        except OSError as error:
            return {**result, "errno": error.errno, "error": error.strerror}
        if not struct.unpack_from("=Q", data)[0] & (1 << 3):
            return {**result, "error": "kernel did not return PIDFD_INFO_EXIT"}
        status = struct.unpack_from("=i", data, 60)[0]
        if not (os.WIFEXITED(status) or os.WIFSIGNALED(status)):
            return {**result, "raw_wait_status": status, "error": "non-terminal wait status"}
        return {**result, "available": True, "raw_wait_status": status,
                "exit_code": os.waitstatus_to_exitcode(status),
                "signal": os.WTERMSIG(status) if os.WIFSIGNALED(status) else None,
                "core_dumped": os.WCOREDUMP(status)}

    def close(self):
        os.close(self.fd)


def cleanup_processes(proc, engine, grace=15):
    result = {"engine_exited": engine is None, "engine_forced_kill": False,
              "engine_exited_before_cleanup": None, "engine_sigterm_attempted": False,
              "engine_exit": None, "engine_exit_initial": None,
              "engine_exit_after_launcher_cleanup": None,
              "engine_forced_kill_definition": "SIGKILL escalation attempted; not proof of delivery or exit cause",
              "exit_code_definition": "legacy alias of launcher_exit_code; not the engine status"}
    if engine is not None:
        result["engine_exited_before_cleanup"] = engine.exited()
        if not result["engine_exited_before_cleanup"]:
            engine.send(signal.SIGTERM)
            result["engine_sigterm_attempted"] = True
            if not engine.wait(grace):
                result["engine_forced_kill"] = True
                engine.send(signal.SIGKILL)
                engine.wait(5)
        result["engine_exited"] = engine.exited()
        result["engine_exit"] = engine.exit_status()
        result["engine_exit_initial"] = result["engine_exit"]
    if proc is not None:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        try:
            result["launcher_exit_code"] = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            result["launcher_exit_code"] = proc.wait(timeout=5)
        result["exit_code"] = result["launcher_exit_code"]
    if engine is not None:
        # The cache matrix lost eleven healthy exit statuses because pidfd
        # readiness preceded the parent's reap and PIDFD_INFO_EXIT. Keep that
        # first observation; the same fd can answer after launcher cleanup.
        status = engine.exit_status()
        result["engine_exit_after_launcher_cleanup"] = status
        if status.get("available") or not result["engine_exit_initial"].get("available"):
            result["engine_exit"] = status
    return result


def finish_capture(frames, telemetry, collector_gc, end_ns=None):
    record = {"input_end_ns": end_ns, "started_ns": time.monotonic_ns(), "errors": []}
    try:
        if frames:
            try:
                frames.finish()
            except Exception as error:
                record["errors"].append(f"frame drain: {error}")
    finally:
        try:
            try:
                record["telemetry"] = telemetry.finish(end_ns)
                record["errors"].extend(record["telemetry"]["errors"])
            except Exception as error:
                record["errors"].append(f"telemetry shutdown: {error}")
        finally:
            collector_gc.end_capture()
    record["finished_ns"] = time.monotonic_ns()
    return record


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--binary", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--seed", type=Path)
    ap.add_argument("--profile", default="default")
    ap.add_argument("--lib-dir", type=Path, default=REPO.parent / "input/x86_64")
    ap.add_argument("--apk", type=Path, default=REPO.parent / "input/base.apk")
    ap.add_argument("--seconds", type=float, default=60)
    ap.add_argument("--warmup", type=float, default=10)
    ap.add_argument("--hz", type=float, default=60)
    ap.add_argument("--period", type=float, default=.1)
    ap.add_argument("--resolution", default="1280x720")
    ap.add_argument("--cache-label", required=True)
    ap.add_argument("--env", action="append", default=[])
    ap.add_argument("--signed-in", action="store_true")
    ap.add_argument("--no-telemetry", action="store_true")
    ap.add_argument("--no-smaps", action="store_true", help="disable periodic PSS/USS reads; retain other telemetry")
    ap.add_argument("--gc-events", action="store_true", help="record bounded collector GC callbacks; diagnostic overhead is unqualified")
    ap.add_argument("--defer-gc", action="store_true", help="defer collector cyclic GC during capture and record callbacks; restore its prior state afterwards")
    ap.add_argument("--write-diagnostics", action="store_true", help="retain per-row telemetry encoding/write bounds after sampling stops")
    ap.add_argument("--smaps-block-seconds", type=float,
                    help="diagnostic alternating smaps blocks; --no-smaps starts OFF, first two blocks are qualification, fixed 2 s guards")
    ap.add_argument("--no-frames", action="store_true", help="old-binary/overhead control only")
    join = ap.add_mutually_exclusive_group()
    join.add_argument("--join-url")
    join.add_argument("--late-join-place", type=place_id,
                      help="after native initialisation, replacement Home and interactivity, join through MCP and await the loaded callback")
    ap.add_argument("--join-timeout", type=float, default=90,
                    help="maximum seconds for late-join setup before warmup (default: 90)")
    ap.add_argument("--sway", type=Path, help="isolated Sway binary instead of cage")
    ap.add_argument("--mode", default="1280x720@60Hz", help="headless Sway output mode")
    ap.add_argument("--rtprio-limit", type=int, choices=range(100))
    ap.add_argument("--trace-scheduling", action="store_true", help="diagnostic; invalid for performance comparison")
    ap.add_argument("--trace-waits", action="store_true", help="diagnostic syscall waits; invalid for performance comparison")
    ap.add_argument("--debugger-pid", type=int, help="allow this same-user supervisor and its descendants to trace only the test child")
    args = ap.parse_args()
    if not math.isfinite(args.period) or not 0 < args.period <= .2 or not math.isfinite(args.hz) or not 0 < args.hz <= 1e9:
        ap.error("period must be finite and in (0, 0.2], input hz must be finite and in (0, 1e9]")
    if not math.isfinite(args.seconds) or args.seconds <= 0 or not math.isfinite(args.warmup) or args.warmup < 0:
        ap.error("seconds must be finite and positive, warmup must be finite and non-negative")
    if not math.isfinite(args.join_timeout) or args.join_timeout <= 0:
        ap.error("join-timeout must be finite and positive")
    if args.late_join_place and not args.signed_in:
        ap.error("late-join-place requires --signed-in and a usable isolated session")
    if args.write_diagnostics and args.no_telemetry:
        ap.error("write diagnostics require telemetry")
    smaps_schedule = None
    if args.smaps_block_seconds is not None:
        if args.no_frames or args.no_telemetry:
            ap.error("smaps blocks require frames and telemetry")
        try:
            smaps_schedule = SmapsSchedule.create(args.seconds, args.smaps_block_seconds, not args.no_smaps)
        except ValueError as e:
            ap.error(str(e))
    os.umask(0o077)
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    lock = None
    try:
        if args.seed:
            source_lock = args.seed / "data/cordial/profiles" / args.profile / ".lock"
            if source_lock.exists():
                lock = source_lock.open("rb")
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for name in ["data", "config", "cache", "state"]:
            dst = out / name
            if args.seed and (args.seed / name).exists():
                subprocess.run(["cp", "-a", "--reflink=auto", str(args.seed / name), str(dst)], check=True)
            else:
                dst.mkdir()
    finally:
        if lock:
            lock.close()
    rt = out / "runtime"
    rt.mkdir(mode=0o700)
    host_runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CORDIAL_", "LD_PRELOAD", "WAYLAND_", "VK_", "MESA_", "WLR_"))
           and k not in ["DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "APPIMAGE", "APPDIR", "SWAYSOCK"]}
    local_cage = REPO.parent / "toolchain/runtime-test/usr/bin"
    env.update(PATH=f"{local_cage}:{env.get('PATH', '/usr/bin')}",
               XDG_RUNTIME_DIR=str(rt), XDG_DATA_HOME=str(out / "data"),
               XDG_CACHE_HOME=str(out / "cache"), XDG_CONFIG_HOME=str(out / "config"),
               XDG_STATE_HOME=str(out / "state"), PIPEWIRE_RUNTIME_DIR=host_runtime,
               PULSE_SERVER=f"unix:{host_runtime}/pulse/native", CORDIAL_DEV_CONTROL="1",
               CORDIAL_DEV_CONTROL_SOCKET=str(out / "devctl.sock"),
               CORDIAL_RESOLUTION=args.resolution, CORDIAL_TITLE_BAR="hidden",
               CORDIAL_SKIP_COOKIES="0" if args.signed_in else "1",
               CORDIAL_SKIP_IDENTITY="0" if args.signed_in else "1", CORDIAL_SECRET_STORE="file",
               WLR_BACKENDS="headless", WLR_LIBINPUT_NO_DEVICES="1", CORDIAL_HEADLESS_CHILD="1")
    if args.signed_in:
        env.pop("CORDIAL_SKIP_COOKIES")
        env.pop("CORDIAL_SKIP_IDENTITY")
    for item in args.env:
        key, value = item.split("=", 1)
        env[key] = value
    binary = args.binary.resolve()
    argv = [str(binary), "--lib-dir", str(args.lib_dir.resolve()), "--apk", str(args.apk.resolve()),
            "--host-libc", "--game-activity", "--profile", args.profile,
            "--run", str(math.ceil(args.seconds + args.warmup + 120
                                   + (args.join_timeout if args.late_join_place else 0)))]
    if args.join_url:
        argv += ["--join-url", args.join_url]
    # A debugger launched by this supervisor may attach to its own test child
    # under Yama scope 1; neither an unrelated tracer nor a global policy changes.
    traced_argv = argv
    if args.trace_scheduling or args.trace_waits:
        strace = shutil.which("strace")
        if not strace:
            ap.error("strace is required for the requested diagnostic")
        syscalls = "sched_setscheduler,sched_setparam,sched_setattr,setpriority"
        if args.trace_waits:
            syscalls += ",futex,epoll_wait,epoll_pwait,poll,ppoll,clock_nanosleep,nanosleep,ioctl"
        traced_argv = [strace, "-f", "-ttt", "-T", "-o",
                      str(out / ("wait.strace" if args.trace_waits else "scheduling.strace")),
                      "-e", "trace=" + syscalls, *argv]
    wrapper = ("import ctypes,os,resource;lib=ctypes.CDLL(None,use_errno=True);"
               f"r=lib.prctl(0x59616d61,{args.debugger_pid or os.getpid()},0,0,0);assert r==0,ctypes.get_errno();")
    if args.rtprio_limit is not None:
        wrapper += f"resource.setrlimit(resource.RLIMIT_RTPRIO,({args.rtprio_limit},{args.rtprio_limit}));"
    wrapper += f"os.execv({traced_argv[0]!r},{traced_argv!r})"
    if args.sway:
        if not re.fullmatch(r"[0-9]+x[0-9]+@[0-9]+(?:\.[0-9]+)?Hz", args.mode):
            ap.error("invalid output mode")
        config = out / "sway.conf"
        config.write_text("xwayland disable\nswaybg_command -\nswaynag_command -\n"
                          "default_border none\ngaps inner 0\ngaps outer 0\n"
                          "focus_follows_mouse no\nmouse_warping none\n"
                          "output HEADLESS-1 scale 1\noutput HEADLESS-1 adaptive_sync off\n"
                          f"output HEADLESS-1 mode --custom {args.mode}\n"
                          "exec " + shlex.join([sys.executable, "-c", wrapper]) + "\n")
        command = ["dbus-run-session", "--", str(args.sway.resolve()), "--config", str(config)]
        env["WLR_HEADLESS_OUTPUTS"] = "1"
    else:
        command = ["dbus-run-session", "--", "cage", "--", sys.executable, "-c", wrapper]
    telemetry = Telemetry(out, args.period, not args.no_telemetry, smaps_enabled=not args.no_smaps,
                          smaps_schedule=smaps_schedule, write_diagnostics=args.write_diagnostics)
    collector_gc = CollectorGC(out, enabled=args.gc_events, defer=args.defer_gc)
    with binary.open("rb") as binary_file:
        binary_sha256 = hashlib.file_digest(binary_file, "sha256").hexdigest()
    manifest = {"binary": str(binary), "sha256": binary_sha256,
         "argv": [x if not x.startswith("roblox-player:") else "<ticket omitted>" for x in argv],
         "environment": {k: v for k, v in env.items() if k.startswith(("XDG_", "CORDIAL_", "WLR_"))},
         "cache_label": args.cache_label, "seed": str(args.seed), "clock": "CLOCK_MONOTONIC",
         "scope": "nested compositor; not native Hyprland scanout", "frames_enabled": not args.no_frames,
         "compositor": str(args.sway or "cage"), "mode_requested": args.mode if args.sway else None,
         "rtprio_limit": args.rtprio_limit, "trace_scheduling": args.trace_scheduling,
         "trace_waits": args.trace_waits, "telemetry_enabled": not args.no_telemetry,
         **collector_gc.metadata(), "write_diagnostics": args.write_diagnostics,
         **telemetry.memory_metadata(),
         "late_join_place": args.late_join_place, "join_timeout_seconds": args.join_timeout,
         "debugger_pid": args.debugger_pid or os.getpid()}
    dump(out / "manifest.json", manifest)
    proc = None
    engine = None
    frames = None
    result = {"instrument_valid": False, "workload_valid": None,
              "measurement_valid_definition": "instrument_valid and independently verified workload_valid; readiness alone does not verify the scene or active gameplay"}
    try:
        collector_gc.start()
        telemetry.thread.start()
        started = time.monotonic_ns()
        with (out / "client.log").open("w") as log:
            proc = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        c = MCP.Cordial(str(out / "devctl.sock"))
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"client launch exited {proc.returncode}")
            if telemetry.pid is None and (out / "devctl.sock").exists():
                telemetry.pid = c.pid()
                engine = TestProcess(telemetry.pid)
                dump(out / "process.json", {"pid": telemetry.pid, "supervisor": os.getpid(), "group": proc.pid})
            text = (out / "client.log").read_text(errors="replace")
            ready = re.search(r"app ready: (Home|Landing)\b", text)
            if ready and telemetry.pid:
                break
            time.sleep(.1)
        else:
            raise RuntimeError("app readiness timeout; inspect private client.log")
        result.update(ready=ready[1], ready_seconds=(time.monotonic_ns() - started) / 1e9)
        print(json.dumps({"stage": "ready", "output": str(out), **result}), flush=True)
        result["workload_readiness"] = {"stage": "app_shell_ready", "app": ready[1],
                                         "active_match_verified": False}
        if args.late_join_place:
            try:
                prepare_late_join(c, out / "client.log", args.late_join_place, args.join_timeout,
                                  lambda: proc.poll() is None and not engine.exited(), result["workload_readiness"])
            finally:
                dump(out / "setup.json", result["workload_readiness"])
            print(json.dumps({"stage": "place_loaded", "output": str(out), "place": args.late_join_place,
                              "active_match_verified": False}), flush=True)
        MCP.tool_fps(c, {"seconds": args.warmup, "input_hz": args.hz})
        result["info_before"] = c.send("info")
        result["loopers_before"] = c.send("loopers")
        inputs = None
        collector_gc.begin_capture()
        try:
            if not args.no_frames:
                capture = json.loads(c.send("frames start"))
                dump(out / "capture.json", capture)
                if smaps_schedule:
                    telemetry.arm_smaps_schedule(capture["now_ns"])
                    manifest.update(telemetry.memory_metadata())
                    dump(out / "manifest.json", manifest)
                frames = FrameReader(c, out / "frames.jsonl", capture)
                frames.thread.start()
            inputs = drive(c, args.seconds, args.hz, lambda: cpu_sample(telemetry.pid))
        finally:
            result["capture_shutdown"] = finish_capture(frames, telemetry, collector_gc,
                                                        inputs["end_ns"] if inputs else None)
        t0, t1 = inputs["start_ns"], inputs["end_ns"]
        before, after = inputs["cpu_before"], inputs["cpu_after"]
        # Large trace encoding and GC can delay a sample which began inside
        # input. Frame drainage and the telemetry closing bracket finish first.
        dump(out / "input.json", inputs["records"])
        result["input"] = input_summary(inputs)
        del inputs
        cpu_elapsed = (after["monotonic_ns"] - before["monotonic_ns"]) / 1e9
        result.update(start_ns=t0, end_ns=t1,
                      cpu_percent=100 * (after["stat"]["utime"] + after["stat"]["stime"]
                                         - before["stat"]["utime"] - before["stat"]["stime"]) / HZ / cpu_elapsed,
                      cpu_samples={"before": before, "after": after,
                                   "definition": "CPU delta divided by time between midpoint timestamps of the two proc reads"},
                      rss_mib=after["stat"]["rss_pages"] * os.sysconf("SC_PAGESIZE") / 2**20)
        result.update(info_after=c.send("info"), loopers_after=c.send("loopers"),
                      frame_losses=frames.losses if frames else [], reader_errors=frames.errors if frames else [])
        result["instrument_valid"] = not args.trace_scheduling and not args.trace_waits \
                                     and not result["capture_shutdown"]["errors"]
        if frames:
            result["frame_drain"] = {"complete": frames.drain_complete, "stopped_cursor": frames.stopped_cursor,
                                     "final_cursor": frames.cursor, "capture_id": frames.capture_id}
            result["frames"] = frame_summary(frames.events, t0, t1)
            result["instrument_valid"] &= (frames.drain_complete and not frames.losses and not frames.errors
                                            and "error" not in result["frames"])
        if not args.no_telemetry:
            result["telemetry"] = telemetry.summary(t0, t1)
            result["instrument_valid"] &= result["telemetry"]["sampling_valid"]
        # Captures wait for the device; take them outside the measured window.
        result["screenshot"] = MCP.tool_screenshot(c, {"path": str(out / "frame.png"), "inline": False})
    except Exception as e:
        result["error"] = str(e)
        result["instrument_valid"] = False
        raise
    finally:
        cleanup_errors = []
        if frames:
            try:
                frames.close()
            except Exception as e:
                cleanup_errors.append(str(e))
            result["frame_losses"], result["reader_errors"] = frames.losses, frames.errors
            result["frame_drain"] = {"complete": frames.drain_complete, "stopped_cursor": frames.stopped_cursor,
                                     "final_cursor": frames.cursor, "capture_id": frames.capture_id}
            if "start_ns" in result and "frames" not in result:
                result["frames"] = frame_summary(frames.events, result["start_ns"], result["end_ns"])
        telemetry.stop.set()
        if telemetry.thread.ident is not None:
            telemetry.thread.join(timeout=5)
        if telemetry.thread.is_alive():
            cleanup_errors.append("telemetry thread failed to stop")
        try:
            result.update(cleanup_processes(proc, engine))
        except Exception as e:
            cleanup_errors.append(str(e))
        finally:
            if engine:
                engine.close()
        try:
            collector_gc.close()
        except Exception as e:
            cleanup_errors.append(f"collector GC diagnostics: {e}")
        result["collector_gc"] = collector_gc.summary()
        result["collector_writes"] = telemetry.write_diagnostic_summary()
        if not result["collector_gc"]["valid"] or not result["collector_writes"]["valid"] or (args.write_diagnostics and telemetry.failures):
            result["instrument_valid"] = False
        result["cleanup_errors"] = cleanup_errors
        result["cleanup_complete"] = not cleanup_errors and result.get("engine_exited", False)
        if not result["cleanup_complete"] or result.get("engine_forced_kill"):
            result["instrument_valid"] = False
        result["measurement_valid"] = result["instrument_valid"] and result["workload_valid"] is True
        result.update(telemetry.memory_metadata())
        with telemetry._timing_lock:
            result["memory_transitions"] = list(telemetry._memory_transitions)
        dump(out / "result.json", result)
    summary = {k: v for k, v in result.items() if k in ["ready", "ready_seconds", "cpu_percent", "rss_mib",
                                                      "exit_code", "launcher_exit_code", "engine_exit",
                                                      "exit_code_definition", "reader_errors", "measurement_valid", "instrument_valid",
                                                      "workload_valid", "cleanup_complete"]}
    summary["stage"] = "complete"
    if "frames" in result:
        summary["frames"] = {k: v for k, v in result["frames"].items()
                             if k not in ["hitches", "hitch_spacing_ms", "pending_calls_at_end", "unreturned_calls"]}
    print(json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
