"""本地 JSONL 与可复核的性能统计。"""

from __future__ import annotations

import ctypes as c
import json
import math
import os
import platform
from ctypes import wintypes as w
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, process_time
from uuid import uuid4

from .windows import win_function


class Journal:
    def __init__(self, directory: Path, *, run_id: str | None = None, mode: str = "observe"):
        self.run_id = run_id or uuid4().hex
        self.mode = mode
        self.directory = directory
        self.path = self.directory / f"{mode}.jsonl"
        self.directory.mkdir(parents=True, exist_ok=True)

    def __call__(self, event: str, result: str, **details) -> None:
        row = {
            **details, "run_id": self.run_id, "mode": self.mode, "event": event, "result": result,
            "utc": datetime.now(timezone.utc).isoformat(), "monotonic": monotonic(),
        }
        with self.path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")


class ProcessMemory(c.Structure):
    _fields_ = [("size", w.DWORD), ("faults", w.DWORD)] + [
        (name, c.c_size_t) for name in (
            "peak_working", "working", "peak_paged", "paged", "peak_nonpaged",
            "nonpaged", "pagefile", "peak_pagefile",
        )
    ]


class WorkingSet:
    def __init__(self):
        process_status = c.WinDLL("psapi", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        self.read = win_function(
            process_status, "GetProcessMemoryInfo", w.BOOL, w.HANDLE,
            c.POINTER(ProcessMemory), w.DWORD,
        )
        self.handle = win_function(kernel, "GetCurrentProcess", w.HANDLE)()

    def __call__(self) -> int:
        memory = ProcessMemory(size=c.sizeof(ProcessMemory))
        if not self.read(self.handle, c.byref(memory), memory.size):
            raise OSError("working_set_unavailable")
        return memory.working


def p95_ms(samples: list[float]) -> float | None:
    if not samples:
        return None
    return 1000 * sorted(samples)[math.ceil(len(samples) * 0.95) - 1]


def input_latencies(rows: list[dict]) -> dict[str, list[float]]:
    samples: dict[str, list[float]] = {
        "input_submit_p95_ms": [], "input_received_p95_ms": [], "stop_p95_ms": [],
    }
    fields = {
        ("input_result", "os_inserted"): ("submit_latency_ms", "input_submit_p95_ms"),
        ("emergency_stop", "blocked"): ("stop_latency_ms", "stop_p95_ms"),
    }
    # 一次完整动作只计一个样本，按目标收到最后一步的时间计算。
    passed = {
        row["request_id"] for row in rows
        if row.get("event") == "rehearsal" and row.get("result") == "passed"
        and row.get("request_id") and row.get("target_phases") == ["down", "up"]
    }
    for row in rows:
        field = fields.get((row.get("event"), row.get("result")))
        if (row.get("event") == "target_input" and row.get("result") == "received"
                and row.get("layer") == "window" and row.get("tag_matches") is True
                and row.get("phase") == "up" and row.get("request_id") in passed):
            field = ("receive_latency_ms", "input_received_p95_ms")
            passed.remove(row["request_id"])
        if field:
            value = row.get(field[0])
            if isinstance(value, (float, int)) and math.isfinite(value) and value >= 0:
                samples[field[1]].append(value / 1000)
    return samples


def write_input_report(journal: Journal) -> None:
    evidence = journal.directory / "input-test.jsonl"
    if not evidence.exists():
        return
    rows = [json.loads(line) for line in evidence.read_text(encoding="utf-8").splitlines()]
    targets = {"input_submit_p95_ms": None, "input_received_p95_ms": 100, "stop_p95_ms": 100}
    metrics = {}
    for metric, times in input_latencies(rows).items():
        metrics[metric] = {
            "actual": p95_ms(times), "target": targets[metric], "samples": len(times),
            "result": "仅供诊断" if times else "未测",
        }
    (journal.directory / "input-report.json").write_text(
        json.dumps({"evidence": str(evidence), "metrics": metrics}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


class Benchmark:
    def __init__(self, clock=monotonic, cpu=process_time, cores=os.cpu_count):
        self.clock = clock
        self.cpu = cpu
        self.cores = cores
        self.start = clock()
        self.initial_cpu = cpu()
        self.valid = 0
        self.invalid = 0
        self.capture_samples: list[float] = []
        self.working_samples: list[int] = []
        self.inputs: dict[str, list[float]] = {
            "input_submit_p95_ms": [], "input_received_p95_ms": [], "stop_p95_ms": [],
        }

    def frame(self, item) -> None:
        if item is None:
            self.invalid += 1
            return
        self.valid += 1
        self.capture_samples.append(item.published - item.started)

    def working(self, *processes: int) -> None:
        if processes:
            self.working_samples.append(sum(processes))

    def report(self, **context) -> dict:
        elapsed = self.clock() - self.start
        metrics = {
            "fps": self.valid / elapsed if elapsed > 0 else None,
            "capture_p95_ms": p95_ms(self.capture_samples),
            "cpu_percent": 100 * (self.cpu() - self.initial_cpu) / (elapsed * (self.cores() or 1))
            if elapsed > 0 else None,
            "peak_working_mib": max(self.working_samples) / 2**20 if self.working_samples else None,
            **{key: p95_ms(value) for key, value in self.inputs.items()},
        }
        goals = {
            "fps": (5, "min"), "capture_p95_ms": (150, "max"), "cpu_percent": (15, "max"),
            "peak_working_mib": (300, "max"), "input_received_p95_ms": (100, "max"),
            "stop_p95_ms": (100, "max"),
        }
        results = {}
        eligible = context.get("acceptance_eligible", False)
        for key, value in metrics.items():
            target, direction = goals.get(key, (None, None))
            if value is None:
                result = "未测"
            elif target is None:
                result = "已记录"
            elif not eligible:
                result = "仅供诊断"
            else:
                passed = value >= target if direction == "min" else value <= target
                result = "达标" if passed else "未达标"
            results[key] = {"target": target, "actual": value, "result": result}
        return {
            "system": platform.platform(), "elapsed_seconds": elapsed,
            "valid_frames": self.valid, "invalid_frames": self.invalid,
            "context": context, "metrics": results,
        }
