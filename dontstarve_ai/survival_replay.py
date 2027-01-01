"""用新鲜画面依次回放探索、补给、照明与跨夜结果。"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from .action_replay import ActionReplay, Event, Sample, SampleOrder, trace_events
from .harvest import PlannedAction, project, target_field
from .inventory import Inventory
from .planning_knowledge import Catalog
from .survival_policy import SurvivalPolicy, SurvivalView, choose_survival_action
from .visual_state import MAX_FRAME_AGE


PHASES = ("day", "dusk", "night")
NIGHTS = 3
SECONDS_PER_NIGHT = 60
ACTIONS_PER_NIGHT = 16
MAX_FAILURES = 3
DONE = {"completed", "stopped"}


class NightProgress:
    def __init__(self):
        self.step = -1
        self.light_frame: str | None = None
        self.nights: list[dict] = []

    def observe(self, view: SurvivalView, sample: Sample) -> tuple[dict | None, str | None]:
        if view.phase not in PHASES or view.day is None or view.day < 1:
            return None, None
        step = (view.day - 1) * len(PHASES) + PHASES.index(view.phase)
        if step < self.step:
            return None, "phase_reversed"
        if step > self.step + 1:
            return None, "phase_missing"
        night = None
        if step != self.step and view.phase == "day" and view.day > 1:
            if view.health is None or view.hunger is None:
                return None, None
            if self.light_frame is None:
                return None, "night_unverified"
            night = {"day": view.day - 1, "light_frame_id": self.light_frame, "dawn_frame_id": sample.frame_id}
            self.nights.append(night)
            self.light_frame = None
        self.step = step
        if view.phase == "night":
            safe = view.light == "lit" and view.health is not None and view.hunger is not None
            self.light_frame = sample.frame_id if safe else None
        return night, None


class SurvivalReplay:
    def __init__(self, catalog: Catalog, policy: SurvivalPolicy, slot_count: int, *, nights: int = NIGHTS):
        self.nights = nights
        self.catalog = catalog
        self.policy = policy
        self.slots = tuple(f"inventory.{index:02}" for index in range(1, slot_count + 1))
        self.order = SampleOrder()
        self.clock = NightProgress()
        self.visits: Counter[str] = Counter()
        self.area: str | None = None
        self.started_at: float | None = None
        self.latest_at: float | None = None
        self.last_living_at: float | None = None
        self.inventory: Inventory | None = None
        self.pending: PlannedAction | None = None
        self.loop: ActionReplay | None = None
        self.status, self.reason = "waiting", "no_fresh_frame"
        self.actions = self.failures = 0
        self.confirmed: Counter[str] = Counter()
        self.events: list[dict] = []

    def consume(self, event: Event, *, allow_plans: bool = True) -> None:
        if self.status in DONE:
            return
        if self.started_at is None:
            self.started_at = event.at
        if event.lost:
            self.inventory = None
            self._stop(event.at, "safety_stop", evidence=event.lost)
            return
        if self.latest_at is not None and event.at - self.latest_at > MAX_FRAME_AGE:
            self.inventory = None
        if event.at - self.started_at >= SECONDS_PER_NIGHT * self.nights:
            self._stop(event.at, "run_timeout")
            return

        gap = self.policy.max_evidence_gap
        if gap is not None and self.last_living_at is not None and event.at - self.last_living_at > gap:
            self._stop(event.at, "evidence_gap", last_observed_at=self.last_living_at, limit_seconds=gap)
            return
        sample = self.order.accept(event)
        if sample is None:
            self._advance(Event(event.at))
            return
        self.latest_at = sample.observed_at
        self.inventory = Inventory.read(sample, self.slots, self.catalog)
        view = SurvivalView.read(sample)
        if view.hunger == 0 or view.health == 0:
            self._stop(event.at, "no_hunger" if view.hunger == 0 else "no_health", frame_id=sample.frame_id)
            return
        if view.day is not None and view.phase in PHASES and all(
            value is not None for value in (view.health, view.hunger, view.light)
        ):
            self.last_living_at = sample.observed_at
        night, problem = self.clock.observe(view, sample)
        if problem:
            self._stop(event.at, problem, frame_id=sample.frame_id)
            return
        if night:
            self._record(event.at, "night_confirmed", **night)
        if len(self.clock.nights) == self.nights:
            self.pending = self.loop = None
            reason = "three_nights_observed" if self.nights == NIGHTS else "night_span_observed"
            self.status, self.reason = "completed", reason
            self._record(event.at, "completed", frame_id=sample.frame_id)
            return
        self._visit(sample, event.at)
        if not allow_plans:
            return
        projected = self._project(sample, view)

        prior = self.pending
        if not self._advance(Event(event.at, projected)):
            return
        if prior is not None and self.pending is not None:
            light_priority = (view.light == "dark" and prior.kind != "equip_light") or (
                view.phase in {"dusk", "night"} and prior.kind == "explore"
            )
            hunger_priority = (
                view.light == "lit" and view.hunger is not None and view.hunger < self.policy.critical_below
                and self.inventory is not None and self.inventory.counts[self.policy.food] > 0
                and prior.kind not in {"eat", "equip_light"}
            )
            if light_priority or hunger_priority:
                reason = "lighting_priority" if light_priority else "hunger_priority"
                self._record(event.at, "preempted", action_id=self.actions, reason=reason, frame_id=sample.frame_id)
                self.pending = self.loop = None
            elif prior.kind == "gather":
                field = target_field(prior.subject)
                if projected.fields.get(field) != prior.intent.preconditions[field]:
                    self._failed(event.at, "target_lost")
                return
            else:
                return

        if view.phase not in PHASES or view.day is None or view.day < 1:
            self._wait(event.at, "clock_unknown")
            return
        if self.inventory is None:
            self._wait(event.at, "inventory_unknown")
            return
        plan, reason = choose_survival_action(self.policy, self.catalog, self.inventory, projected, view, self.visits)
        if plan is not None:
            self._issue(event.at, projected, plan)
        elif reason in {"unsafe_darkness", "unsafe_hunger"}:
            self._stop(event.at, reason, frame_id=sample.frame_id)
        else:
            self._wait(event.at, reason)

    def suspend(self, at: float, reason: str) -> None:
        if self.status in DONE:
            return
        if self.pending is not None:
            self._record(at, "preempted", action_id=self.actions, reason=reason)
        self.pending = self.loop = None
        self._wait(at, reason)

    def _visit(self, sample: Sample, now: float) -> None:
        area = sample.fields.get("nav.area")
        if area in self.policy.areas and area != self.area:
            self.area = area
            self.visits[area] += 1
            self._record(now, "area_observed", area=area, frame_id=sample.frame_id)

    def _project(self, sample: Sample, view: SurvivalView) -> Sample:
        projected = project(sample, self.inventory, self.catalog)
        fields = dict(projected.fields)
        rise = "no"
        if self.pending is not None and self.pending.kind == "eat":
            if view.hunger is None:
                rise = None
            elif view.hunger > int(self.pending.intent.preconditions["hud.hunger"]):
                rise = "yes"
        fields["effect.hunger_risen"] = rise
        return Sample(sample.frame_id, sample.observed_at, fields, sample.boxes, sample.reasons)

    def _issue(self, at: float, sample: Sample, plan: PlannedAction) -> None:
        if self.actions >= ACTIONS_PER_NIGHT * self.nights:
            self._stop(at, "action_limit")
            return
        self.actions += 1
        self.status, self.reason = plan.kind, "awaiting_effect"
        self.pending = plan
        self.loop = ActionReplay(plan.intent, start_frame=sample.frame_id)
        self._record(
            at, "planned", action_id=self.actions, kind=plan.kind, subject=plan.subject,
            frame_id=sample.frame_id, target=asdict(plan.box) if plan.box else None, intent=asdict(plan.intent),
        )
        self._advance(Event(at, sample))

    def _advance(self, event: Event) -> bool:
        if self.loop is None:
            return True
        before = len(self.loop.events)
        self.loop.consume(event)
        for row in self.loop.events[before:]:
            self.events.append({**row, "event": f"action.{row['event']}", "action_id": self.actions})
        if self.loop.status == "confirmed":
            self.confirmed[self.pending.kind] += 1
            self.failures = 0
            self.pending = self.loop = None
        elif self.loop.status == "stopped":
            self._failed(event.at, "action_timeout")
            return False
        return True

    def _failed(self, at: float, reason: str) -> None:
        self.pending = self.loop = None
        self.order.accept(Event(at, lost=reason))
        self.failures += 1
        self._record(at, "failed", action_id=self.actions, reason=reason)
        if self.failures >= MAX_FAILURES:
            self._stop(at, "failure_limit")
        else:
            self._wait(at, reason)

    def _wait(self, at: float, reason: str) -> None:
        if (self.status, self.reason) != ("waiting", reason):
            self.status, self.reason = "waiting", reason
            self._record(at, "waiting", reason=reason)

    def _stop(self, at: float, reason: str, **details) -> None:
        self.pending = self.loop = None
        self.status, self.reason = "stopped", reason
        self._record(at, "stopped", reason=reason, **details)

    def _record(self, at: float, entry: str, **details) -> None:
        self.events.append({"event": entry, "monotonic": at, **details})

    def report(self) -> dict:
        return {
            "mode": "offline_synthetic", "status": self.status, "reason": self.reason,
            "last_living_at": self.last_living_at, "max_evidence_gap_seconds": self.policy.max_evidence_gap,
            "confirmed_nights": self.clock.nights, "visits": dict(self.visits),
            "confirmed_actions": dict(self.confirmed),
            "inventory": dict(self.inventory.counts) if self.inventory is not None else None,
            "events": self.events,
        }


def survival_cli(catalog_path: Path, policy_path: Path, trace_path: Path, *, slot_count: int) -> int:
    catalog = Catalog.load(catalog_path)
    policy = SurvivalPolicy.load(policy_path, catalog)
    replay = SurvivalReplay(catalog, policy, slot_count)
    for event in trace_events(trace_path):
        replay.consume(event)
        if replay.status in DONE:
            break
    report = replay.report()
    print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if report["status"] == "completed" else 2
