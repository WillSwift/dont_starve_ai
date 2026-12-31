"""依次离线确认采集与制作意图，保留任务和回放证据。"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from .action_replay import ActionReplay, Event, SampleOrder, trace_events
from .harvest import PlannedAction, craft_tool, pick_resource, project, target_field
from .inventory import Inventory
from .planning_knowledge import Catalog, Recipe
from .visual_state import MAX_FRAME_AGE


TASK_SECONDS = 60
MAX_ACTIONS = 24
MAX_FAILURES = 3
DONE = {"completed", "already_satisfied", "stopped"}


class TaskReplay:
    def __init__(self, catalog: Catalog, recipe: Recipe, slot_count: int):
        self.catalog = catalog
        self.recipe = recipe
        self.slots = tuple(f"inventory.{number:02}" for number in range(1, slot_count + 1))
        self.order = SampleOrder()
        self.started_at: float | None = None
        self.latest_at: float | None = None
        self.inventory: Inventory | None = None
        self.pending: PlannedAction | None = None
        self.loop: ActionReplay | None = None
        self.status = "waiting"
        self.reason = "no_fresh_frame"
        self.events: list[dict] = []
        self.actions = self.confirmed_gathers = self.failures = 0
        self.craft_attempted = False

    def consume(self, event: Event) -> None:
        if self.status in DONE:
            return
        if self.started_at is None:
            self.started_at = event.at
        if event.lost:
            self.inventory = None
            if self.loop is not None:
                self._advance_loop(event)
            self._stop(event.at, "safety_stop", evidence=event.lost)
            return
        if self.latest_at is not None and event.at - self.latest_at > MAX_FRAME_AGE:
            self.inventory = None
        if event.at - self.started_at >= TASK_SECONDS:
            self._stop(event.at, "task_timeout")
            return

        sample = self.order.accept(event)
        projected = None
        if sample is not None:
            self.latest_at = sample.observed_at
            self.inventory = Inventory.read(sample.fields, self.slots, self.catalog)
            projected = project(sample, self.inventory, self.catalog)

        if self.pending is not None:
            pending = self.pending
            self._advance_loop(Event(event.at, projected))
            if self.loop.status == "confirmed":
                self.pending = self.loop = None
                self.failures = 0
                if pending.kind == "craft":
                    self.status, self.reason = "completed", "tool_confirmed"
                    self._record(event.at, "completed", frame_id=sample.frame_id)
                    return
                self.confirmed_gathers += 1
            elif self.loop.status == "stopped":
                self._failed(event.at, "action_timeout", frame_id=sample.frame_id if sample else None)
                return
            elif pending.kind == "gather" and projected is not None:
                field = target_field(pending.subject)
                if projected.fields.get(field) != pending.intent.preconditions[field]:
                    self._failed(event.at, "target_lost", frame_id=sample.frame_id)
                return
            else:
                return

        if projected is None:
            return
        if self.inventory is None:
            self._wait(event.at, "inventory_unknown")
            return

        counts = self.inventory.counts
        if counts[self.recipe.output.item_id] >= self.recipe.output.quantity:
            if self.craft_attempted:
                self._stop(event.at, "tool_seen_without_confirmation", frame_id=sample.frame_id)
            else:
                self.status, self.reason = "already_satisfied", "tool_already_visible"
                self._record(event.at, "already_satisfied", frame_id=sample.frame_id)
            return

        missing = tuple(item.item_id for item in self.recipe.ingredients if counts[item.item_id] < item.quantity)
        if missing:
            plan, reason = pick_resource(self.catalog, self.inventory, projected, missing)
        else:
            plan, reason = craft_tool(self.catalog, self.recipe, self.inventory, projected)
        if plan is None:
            self._wait(event.at, reason)
            return
        if self.actions >= MAX_ACTIONS:
            self._stop(event.at, "action_limit")
            return

        self.actions += 1
        self.craft_attempted |= plan.kind == "craft"
        self.status, self.reason = plan.kind, "awaiting_effect"
        self.pending = plan
        self.loop = ActionReplay(plan.intent, start_frame=sample.frame_id)
        self._record(
            event.at, "planned", action_id=self.actions, kind=plan.kind, subject=plan.subject,
            frame_id=sample.frame_id, target=asdict(plan.box) if plan.box else None, intent=asdict(plan.intent),
        )
        self._advance_loop(Event(event.at, projected))

    def _advance_loop(self, event: Event) -> None:
        loop = self.loop
        before = len(loop.events)
        loop.consume(event)
        for update in loop.events[before:]:
            self.events.append({**update, "event": f"action.{update['event']}", "action_id": self.actions})

    def _failed(self, at: float, reason: str, *, frame_id: str | None) -> None:
        self.pending = self.loop = None
        self.order.accept(Event(at, lost=reason))
        self.failures += 1
        self._record(at, "failed", action_id=self.actions, reason=reason, frame_id=frame_id)
        if self.failures >= MAX_FAILURES:
            self._stop(at, "failure_limit", last_failure=reason)
        else:
            self._wait(at, reason)

    def _wait(self, at: float, reason: str) -> None:
        if (self.status, self.reason) != ("waiting", reason):
            self.status, self.reason = "waiting", reason
            self._record(at, "waiting", reason=reason)

    def _stop(self, at: float, reason: str, **details) -> None:
        self.status, self.reason = "stopped", reason
        self.pending = self.loop = None
        self._record(at, "stopped", reason=reason, **details)

    def _record(self, at: float, entry: str, **details) -> None:
        self.events.append({"event": entry, "monotonic": at, **details})

    def report(self) -> dict:
        return {
            "mode": "offline_synthetic", "recipe": self.recipe.id, "status": self.status,
            "reason": self.reason, "actions": self.actions, "confirmed_gathers": self.confirmed_gathers,
            "inventory": dict(self.inventory.counts) if self.inventory is not None else None,
            "events": self.events,
        }


def task_cli(catalog_path: Path, trace_path: Path, *, recipe_id: str, slot_count: int) -> int:
    catalog = Catalog.load(catalog_path)
    recipe = catalog.recipes.get(recipe_id)
    if recipe is None:
        raise ValueError(f"模拟目录中没有该配方 · {recipe_id}")
    task = TaskReplay(catalog, recipe, slot_count)
    for event in trace_events(trace_path):
        task.consume(event)
        if task.status in DONE:
            break
    report = task.report()
    print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if report["status"] in {"completed", "already_satisfied"} else 2
