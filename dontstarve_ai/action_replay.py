"""从只读视觉记录回放单个意图及其预期效果。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from math import isfinite
from pathlib import Path

from .json_io import decode_json, read_json
from .visual_state import MAX_FRAME_AGE, valid_confidence
from .windows import Rect


def _seconds(value, label: str) -> float:
    if type(value) not in (int, float) or value < 0 or value > 1e12 or not isfinite(value):
        raise ValueError(f"{label} 需要有限的非负秒数")
    return float(value)


def _conditions(value, label: str) -> dict[str, str]:
    if not isinstance(value, dict) or not 1 <= len(value) <= 32:
        raise ValueError(f"{label} 需要 1 至 32 个字段与标签")
    if any(
        not field.strip() or len(field) > 64 or not isinstance(tag, str)
        or not tag.strip() or len(tag) > 64
        for field, tag in value.items()
    ):
        raise ValueError(f"{label} 含有无效字段或标签")
    return value


@dataclass(frozen=True)
class Intent:
    name: str
    preconditions: dict[str, str]
    expected: dict[str, str]
    timeout_seconds: float
    max_retries: int

    @classmethod
    def load(cls, path: Path) -> Intent:
        return cls.from_document(read_json(path))

    @classmethod
    def from_document(cls, data: dict) -> Intent:
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise ValueError("意图需要 version 为 1 的 JSON 对象")
        name = data.get("intent")
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            raise ValueError("意图需要有效的名称")
        preconditions = _conditions(data.get("preconditions"), "preconditions")
        expected = _conditions(data.get("expected"), "expected")
        if _matches(preconditions, expected):
            raise ValueError("预期效果须包含至少一个前提之外或与前提不同的字段值")
        timeout = _seconds(data.get("timeout_seconds"), "timeout_seconds")
        retries = data.get("max_retries")
        if not 0.1 <= timeout <= 30 or type(retries) is not int or not 0 <= retries <= 3:
            raise ValueError("单次超时范围为 0.1 至 30 秒，重试范围为 0 至 3 次")
        return cls(name, preconditions, expected, timeout, retries)


@dataclass(frozen=True)
class Sample:
    frame_id: str
    observed_at: float
    fields: dict[str, str | None]
    boxes: dict[str, Rect] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Event:
    at: float
    sample: Sample | None = None
    lost: str | None = None
    run_id: str | None = None
    safety_stop: bool = False


def trace_events(path: Path):
    previous = -1.0
    run_id = None
    with path.open(encoding="utf-8-sig") as source:
        for line_no, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                data = decode_json(line)
                if not isinstance(data, dict):
                    raise ValueError("每行需要一个 JSON 对象")
                event = data.get("event")
                status = data.get("result")
                safety_stop = event == "safety" and status == "stopped"
                relevant = (
                    safety_stop or (event == "vision" and status != "configured")
                    or event == "tick" or (event == "run" and status == "finished")
                )
                if not relevant:
                    continue
                at = _seconds(data.get("monotonic"), "monotonic")
                if at < previous:
                    raise ValueError("回放时间必须按非递减顺序排列")
                previous = at
                row_run = data.get("run_id")
                if row_run is not None:
                    if not isinstance(row_run, str) or not row_run or (run_id is not None and run_id != row_run):
                        raise ValueError("回放只能包含一次观察运行")
                    run_id = row_run
                if safety_stop:
                    reason = data.get("reason")
                    yield Event(
                        at, lost=reason if isinstance(reason, str) and reason else "safety_stop",
                        run_id=row_run, safety_stop=True,
                    )
                elif event != "vision":
                    yield Event(at, run_id=row_run)
                elif status == "observed":
                    yield Event(at, sample=_sample(data), run_id=row_run)
                elif isinstance(status, str) and status:
                    yield Event(at, lost=status, run_id=row_run)
                else:
                    raise ValueError("视觉事件缺少 result")
            except ValueError as error:
                raise ValueError(f"回放第 {line_no} 行 · {error}") from error


def _sample(data: dict) -> Sample:
    frame_id = data.get("frame_id")
    if not isinstance(frame_id, str) or not frame_id or len(frame_id) > 128:
        raise ValueError("视觉事件缺少有效的 frame_id")
    observed_at = _seconds(data.get("observed_at"), "observed_at")
    fields = data.get("fields")
    if not isinstance(fields, dict):
        raise ValueError("视觉事件缺少 fields")
    values, boxes, reasons = {}, {}, {}
    for field, item in fields.items():
        if not isinstance(item, dict) or "value" not in item:
            raise ValueError(f"视觉观测缺少字段值 · {field}")
        tag = item["value"]
        if tag is not None and not isinstance(tag, str):
            raise ValueError(f"视觉字段值须为标签或 null · {field}")
        # 早期手工轨迹仅声明匹配结果。带置信度的日志必须提供有效分数。
        valid = "confidence" not in item or valid_confidence(item["confidence"])
        reason = item.get("reason")
        reasons[field] = reason if valid and isinstance(reason, str) else "invalid_evidence"
        values[field] = tag if reasons[field] == "matched" else None
        box = _box(item.get("box")) if values[field] is not None else None
        if box is not None:
            boxes[field] = box
    return Sample(frame_id, observed_at, values, boxes, reasons)


def _box(data) -> Rect | None:
    if not isinstance(data, dict):
        return None
    left, top, right, bottom = (data.get(key) for key in ("left", "top", "right", "bottom"))
    if (
        any(type(edge) is not int for edge in (left, top, right, bottom))
        or not (0 <= left < right <= 4096 and 0 <= top < bottom <= 4096)
    ):
        return None
    return Rect(left, top, right, bottom)


class SampleOrder:
    def __init__(self):
        self.seen_frames: set[str] = set()
        self.newest_capture = float("-inf")

    def accept(self, event: Event) -> Sample | None:
        if event.lost:
            self.newest_capture = max(self.newest_capture, event.at)
            return None
        sample = event.sample
        if sample is None or sample.frame_id in self.seen_frames:
            return None
        self.seen_frames.add(sample.frame_id)
        if sample.observed_at <= self.newest_capture or not 0 <= event.at - sample.observed_at <= MAX_FRAME_AGE:
            return None
        self.newest_capture = sample.observed_at
        return sample



def _matches(fields: dict, conditions: dict) -> bool:
    return all(fields.get(field) == value for field, value in conditions.items())


@dataclass(frozen=True)
class Attempt:
    number: int
    issued_at: float
    deadline: float
    baseline_frame_id: str


class ActionReplay:
    def __init__(self, intent: Intent, *, start_frame: str | None = None):
        self.intent = intent
        self.start_frame = start_frame
        self.started = start_frame is None
        self.status = "waiting"
        self.attempt: Attempt | None = None
        self.sample_order = SampleOrder()
        self.events: list[dict] = []

    def consume(self, event: Event) -> None:
        if self.status in {"confirmed", "stopped"}:
            return
        if event.safety_stop:
            self._stop(event.at, "safety_stop", evidence=event.lost)
            return
        sample = self.sample_order.accept(event)
        if not self.started:
            if sample is None or sample.frame_id != self.start_frame:
                return
            self.started = True

        if event.lost and self.attempt is not None:
            self._stop(event.at, "visual_state_lost", visual_status=event.lost)
            return
        if self.status == "waiting":
            if sample and self._eligible(sample):
                self._issue(event.at, sample)
            return

        attempt = self.attempt
        newer = sample is not None and sample.observed_at > attempt.issued_at
        if self.status == "awaiting_effect":
            if newer and event.at <= attempt.deadline and _matches(sample.fields, self.intent.expected):
                self.status = "confirmed"
                self._record(
                    "confirmed", event.at, frame_id=sample.frame_id, observed_at=sample.observed_at,
                    observed_effect={field: sample.fields[field] for field in self.intent.expected},
                )
                return
            if event.at < attempt.deadline:
                return
            self._record("timeout", attempt.deadline, observed_until=event.at)
            if attempt.number > self.intent.max_retries:
                self._stop(event.at, "retry_limit")
                return
            self.status = "awaiting_retry"

        if event.at > attempt.deadline + self.intent.timeout_seconds:
            self._stop(event.at, "retry_evidence_timeout")
        elif newer:
            if _matches(sample.fields, self.intent.expected):
                self._stop(event.at, "effect_seen_after_timeout", frame_id=sample.frame_id)
            elif any(
                sample.fields.get(field) not in (None, value) for field, value in self.intent.preconditions.items()
            ):
                self._stop(event.at, "preconditions_changed", frame_id=sample.frame_id)
            elif sample.observed_at >= attempt.deadline and self._eligible(sample):
                self._issue(event.at, sample)

    def _eligible(self, sample: Sample) -> bool:
        return (
            _matches(sample.fields, self.intent.preconditions)
            and all(sample.fields.get(field) is not None for field in self.intent.expected)
            and not _matches(sample.fields, self.intent.expected)
        )

    def _issue(self, now: float, sample: Sample) -> None:
        number = self.attempt.number + 1 if self.attempt else 1
        self.attempt = Attempt(number, now, now + self.intent.timeout_seconds, sample.frame_id)
        self.status = "awaiting_effect"
        required = self.intent.preconditions.keys() | self.intent.expected.keys()
        self._record(
            "intent" if number == 1 else "retry", now, frame_id=sample.frame_id, observed_at=sample.observed_at,
            deadline=self.attempt.deadline, baseline={field: sample.fields[field] for field in sorted(required)},
        )

    def _stop(self, now: float, reason: str, **details) -> None:
        self.status = "stopped"
        self._record("stopped", now, reason=reason, **details)

    def _record(self, event: str, at: float, **details) -> None:
        attempt = self.attempt.number if self.attempt is not None else None
        self.events.append({"event": event, "monotonic": at, "attempt": attempt, **details})

    def report(self) -> dict:
        pending_reason = {
            "waiting": "no_eligible_frame" if self.started else "start_frame_unavailable",
            "awaiting_effect": "trace_ended_awaiting_effect",
            "awaiting_retry": "trace_ended_awaiting_retry",
        }
        return {
            "mode": "offline_replay", "intent": asdict(self.intent), "status": self.status,
            "reason": self.events[-1].get("reason") if self.status == "stopped" else pending_reason.get(self.status),
            "attempts": self.attempt.number if self.attempt else 0, "events": self.events,
        }


def replay_cli(intent_path: Path, trace_path: Path, *, start_frame: str | None) -> int:
    loop = ActionReplay(Intent.load(intent_path), start_frame=start_frame)
    for event in trace_events(trace_path):
        loop.consume(event)
    report = loop.report()
    print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if report["status"] == "confirmed" else 2
