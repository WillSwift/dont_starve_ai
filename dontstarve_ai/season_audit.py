"""按合成日历审核逐日的季节与存活证据。"""

from __future__ import annotations

import json
from hashlib import file_digest
from math import isfinite
from pathlib import Path

from .action_replay import Event, Sample, SampleOrder, trace_events
from .planning_knowledge import ID_PATTERN


SEASONS = ("autumn", "winter", "spring", "summer")
REQUIRED_WORLDS = 2


def _folder_trace(root: Path, value) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("合成世界需要对应的 JSONL 轨迹")
    relative = Path(value)
    if relative.is_absolute() or relative.drive:
        raise ValueError("轨迹需要使用相对清单路径")
    path = (root / relative).resolve()
    if path.suffix.lower() != ".jsonl" or not path.is_relative_to(root):
        raise ValueError("轨迹须是清单目录内的 JSONL 文件")
    return path


def _sha(path: Path) -> str:
    with path.open("rb") as content:
        return file_digest(content, "sha256").hexdigest()


def _number(tag, maximum: int) -> int | None:
    if isinstance(tag, str) and 1 <= len(tag) <= 3 and tag.isascii() and tag.isdigit():
        value = int(tag)
        if value <= maximum:
            return value
    return None


class SeasonRun:
    def __init__(self, calendar: list[str], max_gap: float):
        self.calendar = calendar
        self.max_gap = max_gap
        self.order = SampleOrder()
        self.run_id: str | None = None
        self.status, self.reason = "waiting", "no_daily_evidence"
        self.latest: float | None = None
        self.daily: list[dict] = []
        self.failure: dict | None = None

    def consume(self, event: Event) -> None:
        if event.run_id is None:
            raise ValueError("四季核验的轨迹事件需要运行 ID")
        self.run_id = event.run_id
        if self.status in {"completed", "stopped"}:
            return
        if event.lost:
            self._stop(event.at, "evidence_lost", evidence=event.lost)
            return
        if self.latest is not None and event.at - self.latest > self.max_gap:
            self._stop(event.at, "evidence_gap")
            return
        sample = self.order.accept(event)
        if sample is None:
            return

        hunger = _number(sample.fields.get("hud.hunger"), 200)
        health = _number(sample.fields.get("hud.health"), 200)
        if hunger == 0 or health == 0:
            self._stop(event.at, "no_hunger" if hunger == 0 else "no_health", frame_id=sample.frame_id)
            return
        day = _number(sample.fields.get("hud.day"), 999)
        season = sample.fields.get("hud.season")
        if hunger is None or health is None or day is None or season not in SEASONS:
            return
        self._daily(event, sample, day, season)

    def _daily(self, event: Event, sample: Sample, day: int, season: str) -> None:
        current = len(self.daily)
        if not 1 <= day <= len(self.calendar) or not current <= day <= current + 1:
            self._stop(event.at, "day_discontinuity", frame_id=sample.frame_id, day=day)
            return
        expected = self.calendar[day - 1]
        if season != expected:
            self._stop(event.at, "season_mismatch", frame_id=sample.frame_id, day=day,
                       observed_season=season, expected_season=expected)
            return
        self.latest = sample.observed_at
        if day == current + 1:
            self.daily.append({"day": day, "season": season, "frame_id": sample.frame_id,
                               "observed_at": sample.observed_at, "recorded_at": event.at})
        if len(self.daily) == len(self.calendar):
            self.status, self.reason = "completed", "next_cycle_observed"
        else:
            self.status, self.reason = "waiting", "next_day_unverified"

    def _stop(self, at: float, reason: str, **evidence) -> None:
        self.status, self.reason = "stopped", reason
        self.failure = {"monotonic": at, "last_verified_day": len(self.daily), **evidence}

    def report(self) -> dict:
        milestones = [
            row for index, row in enumerate(self.daily)
            if index == 0 or row["season"] != self.daily[index - 1]["season"]
        ]
        return {
            "run_id": self.run_id, "status": self.status, "reason": self.reason,
            "verified_days": len(self.daily), "milestones": milestones, "daily": self.daily,
            "failure": self.failure,
        }


def audit(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if (
        not isinstance(data, dict) or type(data.get("version")) is not int
        or data["version"] != 1 or data.get("mode") != "synthetic"
    ):
        raise ValueError("四季清单需要 version 为 1、mode 为 synthetic 的 JSON 对象")
    days = data.get("season_days")
    gap = data.get("max_gap_seconds")
    if not isinstance(days, dict) or set(days) != set(SEASONS) or any(
        type(value) is not int or not 1 <= value <= 60 for value in days.values()
    ):
        raise ValueError("合成清单须指定四季的长度，每季 1 至 60 个日")
    if type(gap) not in (int, float) or not 0.5 <= gap <= 3600 or not isfinite(gap):
        raise ValueError("相邻存活观察的最大间隔须在 0.5 至 3600 秒内")
    specs = data.get("worlds")
    if not isinstance(specs, list) or not REQUIRED_WORLDS <= len(specs) <= 16:
        raise ValueError("清单需要 2 至 16 个独立合成世界")

    worlds, runs, digests, frames = set(), set(), set(), set()
    results = []
    for row in specs:
        if not isinstance(row, dict):
            raise ValueError("世界条目须为 JSON 对象")
        world, start = row.get("id"), row.get("start_season")
        if not isinstance(world, str) or not ID_PATTERN.fullmatch(world) or world in worlds or start not in SEASONS:
            raise ValueError("世界名称重复、不可用，或缺少有效起始季节")
        worlds.add(world)
        seasons = SEASONS[SEASONS.index(start):] + SEASONS[:SEASONS.index(start)]
        calendar = [season for season in seasons for _ in range(days[season])] + [start]
        trace = _folder_trace(path.parent.resolve(), row.get("trace"))
        digest = _sha(trace)
        if digest in digests:
            raise ValueError(f"轨迹内容重复 · {world}")
        digests.add(digest)
        review = SeasonRun(calendar, gap)
        for event in trace_events(trace):
            review.consume(event)
        if digest != _sha(trace):
            raise ValueError(f"核验期间轨迹已被修改 · {world}")
        if review.run_id is None or review.run_id in runs:
            raise ValueError(f"轨迹运行 ID 缺失或重复 · {world}")
        runs.add(review.run_id)
        if frames.intersection(review.order.seen_frames):
            raise ValueError(f"不同世界引用同一观测帧 · {world}")
        frames.update(review.order.seen_frames)
        results.append({"world": world, "start_season": start, "trace_sha256": digest, **review.report()})
    successes = sum(row["status"] == "completed" for row in results)
    return {"mode": "offline_synthetic", "passed": successes >= REQUIRED_WORLDS,
            "completed_worlds": successes, "worlds": results}


def audit_cli(path: Path) -> int:
    result = audit(path)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if result["passed"] else 2
