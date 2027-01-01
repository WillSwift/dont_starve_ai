"""在同一十夜轨迹中串联基地、生存与危险撤离。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from .action_replay import Event, SampleOrder, trace_events
from .base_replay import BasePolicy, BaseReplay
from .planning_knowledge import Catalog
from .survival_policy import SurvivalPolicy
from .survival_replay import SurvivalReplay


NIGHTS = 10
MAX_RETREATS = 3


class ExpeditionReplay:
    def __init__(self, catalog: Catalog, base: BasePolicy, survival: SurvivalPolicy, slot_count: int):
        if base.areas != survival.areas:
            raise ValueError("基地和生存策略的合成区域图必须一致")
        self.catalog = catalog
        self.base_policy = base
        self.slot_count = slot_count
        self.order = SampleOrder()
        self.base = BaseReplay(catalog, base, slot_count)
        self.survival = SurvivalReplay(catalog, survival, slot_count, nights=NIGHTS)
        self.retreat: BaseReplay | None = None
        self.retreats: list[BaseReplay] = []
        self.transitions: list[dict] = []
        self.status, self.reason = "waiting", "base_pending"

    def consume(self, event: Event) -> None:
        if self.status in {"completed", "stopped"}:
            return
        sample = self.order.accept(event)
        event = replace(event, sample=sample)
        risk = sample.fields.get("risk.level") if sample is not None else None
        if sample is not None and (risk == "near" or self.retreat is not None) and sample.fields.get("world.light") != "lit":
            self._stop(event.at, "danger_without_visible_light")
            return
        if self.base.status != "completed":
            self.survival.consume(event, allow_plans=False)
            if self.survival.status == "stopped":
                self._stop(event.at, self.survival.reason)
                return
            if self.survival.status == "completed":
                self._stop(event.at, "base_not_confirmed_before_tenth_dawn")
                return
            self.base.consume(event)
            if self.base.status in {"retreated", "stopped"}:
                self._stop(event.at, self.base.reason)
            elif self.base.status == "completed":
                self.status, self.reason = "survival", "needs_pending"
                self._transition(event.at, "base_to_survival", frame_id=self.base.return_frame)
            return

        if sample is not None and risk != "clear":
            self.survival.suspend(event.at, "danger" if risk == "near" else "risk_unknown")
            if risk != "near":
                self.order.accept(Event(event.at, lost="risk_unknown"))
        if risk == "near":
            if self.retreat is None:
                if len(self.retreats) >= MAX_RETREATS:
                    self._stop(event.at, "retreat_limit")
                    return
                self.retreat = BaseReplay(
                    self.catalog, self.base_policy, self.slot_count, return_to_confirmed_frame=self.base.built_frame,
                )
                self.retreats.append(self.retreat)
                self._transition(event.at, "survival_to_retreat", frame_id=sample.frame_id)

        if self.retreat is not None:
            self.survival.consume(event, allow_plans=False)
            if self.survival.status == "stopped":
                self._stop(event.at, self.survival.reason)
                return
            self.retreat.consume(event)
            if self.retreat.status == "stopped":
                self._stop(event.at, self.retreat.reason)
                return
            if self.retreat.status == "retreated":
                self._transition(event.at, "retreat_to_survival", frame_id=self.retreat.return_frame)
                self.retreat = None
            else:
                self.status, self.reason = "retreat", self.retreat.reason
                return
        else:
            self.survival.consume(event, allow_plans=risk == "clear")

        if self.survival.status == "stopped":
            self._stop(event.at, self.survival.reason)
        elif self.survival.status == "completed" and risk == "clear":
            self.status, self.reason = "completed", "base_and_ten_nights_confirmed"
            self._transition(event.at, "completed", frame_id=sample.frame_id)
        else:
            self.status, self.reason = "survival", self.survival.reason

    def _transition(self, at: float, event: str, **data) -> None:
        self.transitions.append({"event": event, "monotonic": at, **data})

    def _stop(self, at: float, reason: str) -> None:
        cancellation = Event(at, lost=reason)
        self.base.consume(cancellation)
        self.survival.consume(cancellation, allow_plans=False)
        if self.retreat is not None:
            self.retreat.consume(cancellation)
        self.status, self.reason = "stopped", reason
        self._transition(at, "stopped", reason=reason)

    def report(self) -> dict:
        return {
            "mode": "offline_synthetic", "status": self.status, "reason": self.reason,
            "base": self.base.report(), "survival": self.survival.report(),
            "retreats": [retreat.report() for retreat in self.retreats],
            "transitions": self.transitions,
        }


def expedition_cli(catalog_path: Path, base_path: Path, survival_path: Path, trace: Path, *, slot_count: int) -> int:
    catalog = Catalog.load(catalog_path)
    expedition = ExpeditionReplay(
        catalog, BasePolicy.load(base_path, catalog), SurvivalPolicy.load(survival_path, catalog), slot_count,
    )
    for event in trace_events(trace):
        expedition.consume(event)
        if expedition.status in {"completed", "stopped"}:
            break
    report = expedition.report()
    print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if report["status"] == "completed" else 2
