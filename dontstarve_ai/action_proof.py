"""从离线任务报告导出一次已确认动作的实际观测。"""

from __future__ import annotations

import json
from math import isfinite
from pathlib import Path
from shutil import rmtree

from .action_replay import ActionReplay, Event, Intent, Sample


EXPECTED_ORDER = ["planned", "action.intent", "action.confirmed"]


def _events(report, section: str | None) -> list[dict]:
    if not isinstance(report, dict) or report.get("mode") != "offline_synthetic":
        raise ValueError("需要离线合成任务报告")
    scope = report
    if section in ("base", "survival"):
        scope = report.get(section)
    elif section is not None:
        prefix, separator, index = section.partition(".")
        retreats = report.get("retreats")
        if (
            prefix != "retreat" or not separator or not index.isascii() or not index.isdigit()
            or len(index) > 2 or not isinstance(retreats, list) or not 1 <= int(index) <= len(retreats)
        ):
            raise ValueError("报告片段须为 base、survival 或 retreat.<序号>")
        scope = retreats[int(index) - 1]
    events = scope.get("events") if isinstance(scope, dict) else None
    if not isinstance(events, list) or any(not isinstance(row, dict) for row in events):
        raise ValueError("该报告片段缺少动作事件")
    return events


def _sample(event: dict, key: str, fields: set[str]) -> tuple[float, Sample]:
    at, observed = event.get("monotonic"), event.get("observed_at")
    if any(type(value) not in (int, float) or not 0 <= value <= 1e12 or not isfinite(value) for value in (at, observed)):
        raise ValueError("动作证据时间不完整")
    frame = event.get("frame_id")
    labels = event.get(key)
    if (
        not isinstance(frame, str) or not frame or len(frame) > 128
        or not isinstance(labels, dict) or labels.keys() != fields
        or any(not isinstance(value, str) or not value.strip() or len(value) > 64 for value in labels.values())
    ):
        raise ValueError("报告缺少实际基准或确认标签，需要重新生成任务报告")
    return at, Sample(frame, observed, labels)


def extract(report, action_id: int, section: str | None) -> tuple[dict, list[dict]]:
    if type(action_id) is not int or action_id < 1:
        raise ValueError("动作编号须为正整数")
    rows = [row for row in _events(report, section) if row.get("action_id") == action_id]
    if [row.get("event") for row in rows] != EXPECTED_ORDER:
        raise ValueError("该动作没有完整的单次确认记录")
    planned, issued, confirmed = rows
    definition = planned.get("intent")
    if not isinstance(definition, dict):
        raise ValueError("报告缺少意图定义")
    document = {
        "version": 1, "intent": definition.get("name"), "preconditions": definition.get("preconditions"),
        "expected": definition.get("expected"), "timeout_seconds": definition.get("timeout_seconds"),
        "max_retries": definition.get("max_retries"),
    }
    intent = Intent.from_document(document)
    baseline = _sample(issued, "baseline", intent.preconditions.keys() | intent.expected.keys())
    effect = _sample(confirmed, "observed_effect", set(intent.expected))
    if (
        planned.get("frame_id") != baseline[1].frame_id or planned.get("monotonic") != baseline[0]
        or issued.get("deadline") != baseline[0] + intent.timeout_seconds
        or issued.get("attempt") != 1 or confirmed.get("attempt") != 1
    ):
        raise ValueError("计划、基准与确认记录不一致")

    replay = ActionReplay(intent, start_frame=baseline[1].frame_id)
    replay.consume(Event(*baseline))
    replay.consume(Event(*effect))
    if replay.status != "confirmed":
        raise ValueError("记录中的标签或时刻无法独立确认动作")

    trace = [
        {"event": "vision", "result": "observed", "source": "offline_task_evidence",
         "monotonic": at, "observed_at": sample.observed_at, "frame_id": sample.frame_id,
         "fields": {field: {"value": value, "reason": "matched"} for field, value in sample.fields.items()}}
        for at, sample in (baseline, effect)
    ]
    return document, trace


def proof_cli(report_path: Path, output: Path, *, action_id: int, section: str | None) -> int:
    report = json.loads(report_path.read_text(encoding="utf-8-sig"))
    document, trace = extract(report, action_id, section)
    output.mkdir(parents=True, exist_ok=False)
    try:
        (output / "intent.json").write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with (output / "trace.jsonl").open("x", encoding="utf-8") as sink:
            for row in trace:
                print(json.dumps(row, ensure_ascii=False), file=sink)
    except OSError:
        rmtree(output)
        raise
    print(json.dumps({"directory": str(output.resolve()), "action_id": action_id, "frames": len(trace)},
                     ensure_ascii=False, indent=2))
    return 0
