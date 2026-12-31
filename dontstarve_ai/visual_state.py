"""以新鲜且完整的可见画面更新游戏状态。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from math import isfinite

from .windows import Rect


MAX_FRAME_AGE = 0.5


def valid_confidence(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1


@dataclass(frozen=True)
class Observation:
    field: str
    value: str | None
    reason: str
    confidence: float | None = None
    box: Rect | None = None
    alternative_confidence: float | None = None


@dataclass(frozen=True)
class VisualFrame:
    frame_id: str
    observed_at: float
    source: str
    observations: tuple[Observation, ...]


@dataclass(frozen=True)
class GameState:
    frame_id: str | None
    observed_at: float | None
    source: str | None
    status: str
    fields: dict[str, Observation]


class StateTracker:
    def __init__(self, fields: tuple[str, ...], *, max_age: float = MAX_FRAME_AGE):
        if not isfinite(max_age) or max_age <= 0:
            raise ValueError("状态有效期须为正数")
        self.fields = fields
        self.max_age = max_age
        self.frame: VisualFrame | None = None
        self._watermark = float("-inf")
        self._status = "waiting"

    def accepts_time(self, observed_at: float, now: float) -> bool:
        return isfinite(now) and isfinite(observed_at) and self._watermark < observed_at <= now

    def ingest(self, frame: VisualFrame, *, now: float) -> bool:
        if not self.accepts_time(frame.observed_at, now):
            return False
        if now - frame.observed_at > self.max_age:
            self.invalidate(now, "stale")
            return False
        self.frame = frame
        self._watermark = frame.observed_at
        self._status = "observed"
        return True

    def invalidate(self, now: float, reason: str = "capture_unavailable") -> None:
        if isfinite(now) and now >= self._watermark:
            self.frame = None
            self._watermark = now
            self._status = reason

    def snapshot(self, now: float) -> GameState:
        frame = self.frame
        if not isfinite(now) or (frame and now < frame.observed_at):
            return self._unknown("invalid_time")
        if frame is None:
            return self._unknown(self._status)
        if now - frame.observed_at > self.max_age:
            self.invalidate(now, "stale")
            return self._unknown("stale")

        candidates: dict[str, list[Observation]] = defaultdict(list)
        for observation in frame.observations:
            candidates[observation.field].append(observation)
        fields = {}
        for field in self.fields:
            group = candidates[field]
            if not group:
                fields[field] = Observation(field, None, "missing")
            elif any(item.value != group[0].value for item in group):
                fields[field] = Observation(field, None, "conflicting")
            elif any(item.value is not None and (
                item.reason != "matched" or not valid_confidence(item.confidence)
            ) for item in group):
                fields[field] = Observation(field, None, "invalid_evidence")
            else:
                fields[field] = max(
                    group, key=lambda item: item.confidence if item.confidence is not None else -1
                )
        return GameState(frame.frame_id, frame.observed_at, frame.source, "observed", fields)

    def _unknown(self, reason: str) -> GameState:
        return GameState(
            None, None, None, reason,
            {field: Observation(field, None, reason) for field in self.fields},
        )
