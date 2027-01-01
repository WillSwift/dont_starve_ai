"""在离线画面轨迹中验证选址、归返与有据可依的撤离。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from .action_replay import ActionReplay, Event, Intent, Sample, SampleOrder, trace_events
from .harvest import ACTION_SECONDS, PlannedAction, pick_resource, project, target_field
from .inventory import Inventory
from .navigation import area_graph, route_distance, step_toward
from .planning_knowledge import Catalog, Recipe
from .visual_state import MAX_FRAME_AGE


RUN_SECONDS = 90
MAX_ACTIONS = 24
MAX_FAILURES = 3
DONE = {"completed", "retreated", "stopped"}


@dataclass(frozen=True)
class BasePolicy:
    home: str
    destination: str
    recipe: Recipe
    areas: dict[str, dict[str, str]]

    @classmethod
    def load(cls, path: Path, catalog: Catalog) -> BasePolicy:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if (
            not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] != 1 or data.get("mode") != "synthetic"
        ):
            raise ValueError("基地策略需要 version 为 1、mode 为 synthetic 的 JSON 对象")
        areas = area_graph(data.get("areas"))
        home, destination = data.get("home"), data.get("destination")
        if any(not isinstance(area, str) or area not in areas for area in (home, destination)) or home == destination:
            raise ValueError("需指定两个不同的基地与到访区域")
        if route_distance(areas, home, destination) is None or route_distance(areas, destination, home) is None:
            raise ValueError("基地与到访区域需要往返路径")
        recipe_id = data.get("build_recipe")
        if not isinstance(recipe_id, str) or recipe_id not in catalog.recipes:
            raise ValueError("基地结构需要已登记的合成配方")
        recipe = catalog.recipes[recipe_id]
        if recipe.output.quantity != 1:
            raise ValueError("基地配方单次须放置一个结构")
        return cls(home, destination, recipe, areas)


def _build(policy: BasePolicy, catalog: Catalog, inventory: Inventory, sample: Sample) -> tuple[PlannedAction | None, str]:
    structure = sample.fields.get("base.structure")
    if structure != "absent":
        return None, "structure_unverified" if structure == "present" else "structure_unknown"
    counts = inventory.counts
    recipe = policy.recipe
    missing = tuple(item.item_id for item in recipe.ingredients if counts[item.item_id] < item.quantity)
    if missing:
        return pick_resource(catalog, inventory, sample, missing)
    field = f"craft.{recipe.id}"
    if sample.fields.get(field) != "available":
        return None, "construction_unavailable"
    if not sample.fields.get("base.site_pos"):
        return None, "site_unverified"
    expected = {f"stock.{item.item_id}": str(counts[item.item_id] - item.quantity) for item in recipe.ingredients}
    expected.update({"base.structure": "present", "nav.area": policy.home})
    intent = Intent(
        f"place.{recipe.id}",
        {**inventory.slots, "nav.area": policy.home, "base.structure": "absent",
         "base.site_pos": sample.fields["base.site_pos"], field: "available"},
        expected, ACTION_SECONDS, 0,
    )
    return PlannedAction("build", recipe.output.item_id, intent, sample.boxes["base.site"]), "build"


def _travel(policy: BasePolicy, sample: Sample, goal: str, kind: str) -> PlannedAction | None:
    retreat = kind == "retreat"
    route = step_toward(policy.areas, sample, goal, safe=retreat)
    if route is None:
        return None
    direction, neighbor = route
    before = {"nav.area": sample.fields["nav.area"], f"nav.{direction}": "open"}
    if retreat:
        before[f"escape.{direction}"] = "safe"
    return PlannedAction(
        kind, neighbor, Intent(f"{kind}.{direction}", before, {"nav.area": neighbor}, ACTION_SECONDS, 0),
    )


class BaseReplay:
    def __init__(
        self, catalog: Catalog, policy: BasePolicy, slot_count: int, *, return_to_confirmed_frame: str | None = None,
    ):
        self.catalog = catalog
        self.policy = policy
        self.slots = tuple(f"inventory.{index:02}" for index in range(1, slot_count + 1))
        self.order = SampleOrder()
        self.status, self.reason = "waiting", "no_fresh_frame"
        self.started_at: float | None = None
        self.latest_at: float | None = None
        self.inventory: Inventory | None = None
        self.pending: PlannedAction | None = None
        self.loop: ActionReplay | None = None
        self.built_frame = return_to_confirmed_frame
        self.visited_frame: str | None = None
        self.return_frame: str | None = None
        self.retreating = self.returning_to_known_base = return_to_confirmed_frame is not None
        self.actions = self.failures = 0
        self.events: list[dict] = []

    def consume(self, event: Event) -> None:
        if self.status in DONE:
            return
        if self.started_at is None:
            self.started_at = event.at
        if event.lost:
            self.inventory = None
            self._finish(event.at, "stopped", "safety_stop", evidence=event.lost)
            return
        if self.latest_at is not None and event.at - self.latest_at > MAX_FRAME_AGE:
            self.inventory = None
        if event.at - self.started_at >= RUN_SECONDS:
            self._finish(event.at, "stopped", "run_timeout")
            return
        sample = self.order.accept(event)
        if sample is None:
            self._advance(Event(event.at))
            return

        self.latest_at = sample.observed_at
        self.inventory = Inventory.read(sample, self.slots, self.catalog)
        risk = sample.fields.get("risk.level")
        area = sample.fields.get("nav.area")
        if risk not in {"clear", "near"} or area not in self.policy.areas:
            self._cancel(event.at, sample, "risk_or_area_unknown")
            self.order.accept(Event(event.at, lost="risk_or_area_unknown"))
            self._wait(event.at, "risk_or_area_unknown")
            return

        if risk == "near":
            if not self.retreating:
                self._record(event.at, "danger_observed", area=area, frame_id=sample.frame_id)
            self.retreating = True
            if self.pending is not None and self.pending.kind != "retreat":
                self._cancel(event.at, sample, "danger")

        projected = self._project(sample)
        if not self._advance(Event(event.at, projected)):
            return
        plan = self.pending
        if plan is not None:
            if self._invalid(plan, projected):
                if plan.kind == "retreat":
                    self._cancel(event.at, sample, "exit_no_longer_safe")
                else:
                    self._failed(event.at, "target_or_route_changed")
                    return
            else:
                return

        home = self.policy.home
        if self.retreating and area == home:
            if risk == "near":
                self._finish(event.at, "stopped", "danger_at_base", frame_id=sample.frame_id)
            elif self.built_frame is None:
                self._finish(event.at, "retreated", "safe_area_reached", frame_id=sample.frame_id)
            else:
                self._return_home(event.at, sample)
            return
        if self.retreating:
            self._move(event.at, projected, home, "retreat", unsafe=(risk == "near"))
            return

        if self.built_frame is None:
            if area != home:
                self._move(event.at, projected, home, "travel_home")
            elif self.inventory is None:
                self._wait(event.at, "inventory_unknown")
            else:
                candidate, reason = _build(self.policy, self.catalog, self.inventory, projected)
                if candidate is not None:
                    self._issue(event.at, projected, candidate)
                else:
                    self._wait(event.at, reason)
            return
        if self.visited_frame is None and area == self.policy.destination:
            self.visited_frame = sample.frame_id
            self._record(event.at, "destination_observed", frame_id=sample.frame_id, area=area)
        if self.visited_frame is not None and area == home:
            self._return_home(event.at, sample)
        else:
            goal = self.policy.destination if self.visited_frame is None else home
            self._move(event.at, projected, goal, "outbound" if self.visited_frame is None else "return")

    def _project(self, sample: Sample) -> Sample:
        projected = project(sample, self.inventory, self.catalog)
        fields = dict(projected.fields)
        box = sample.boxes.get("base.site") if fields.get("base.site") == "clear" else None
        fields["base.site_pos"] = f"{box.left},{box.top},{box.right},{box.bottom}" if box else None
        return Sample(sample.frame_id, sample.observed_at, fields, sample.boxes, sample.reasons)

    @staticmethod
    def _invalid(plan: PlannedAction, sample: Sample) -> bool:
        conditions = plan.intent.preconditions
        if plan.kind == "gather":
            names = (target_field(plan.subject),)
        elif plan.kind == "build":
            names = ("base.site_pos", "nav.area")
        else:
            names = tuple(conditions)
        return any(sample.fields.get(key) != conditions[key] for key in names)

    def _move(self, at: float, sample: Sample, goal: str, kind: str, *, unsafe=False) -> None:
        plan = _travel(self.policy, sample, goal, kind)
        if plan is not None:
            self._issue(at, sample, plan)
        elif unsafe:
            self._finish(at, "stopped", "no_safe_exit", frame_id=sample.frame_id)
        else:
            self._wait(at, "exit_unverified")

    def _return_home(self, at: float, sample: Sample) -> None:
        if sample.fields.get("base.structure") != "present":
            self._wait(at, "base_marker_unverified")
            return
        self.return_frame = sample.frame_id
        if self.visited_frame is None:
            reason = "confirmed_base_reached" if self.returning_to_known_base else "returned_before_destination"
            self._finish(at, "retreated", reason, frame_id=sample.frame_id)
        else:
            self._finish(at, "completed", "base_return_confirmed", frame_id=sample.frame_id)

    def _issue(self, at: float, sample: Sample, plan: PlannedAction) -> None:
        if self.actions >= MAX_ACTIONS:
            self._finish(at, "stopped", "action_limit")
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
            if self.pending.kind == "build":
                self.built_frame = event.sample.frame_id
                self._record(event.at, "structure_confirmed", frame_id=self.built_frame)
            self.pending = self.loop = None
            self.failures = 0
        elif self.loop.status == "stopped":
            self._failed(event.at, "action_timeout")
            return False
        return True

    def _cancel(self, at: float, sample: Sample, reason: str) -> None:
        if self.pending is not None:
            self._record(at, "cancelled", action_id=self.actions, frame_id=sample.frame_id, reason=reason)
        self.pending = self.loop = None

    def _failed(self, at: float, reason: str) -> None:
        self.pending = self.loop = None
        self.order.accept(Event(at, lost=reason))
        self.failures += 1
        self._record(at, "failed", action_id=self.actions, reason=reason)
        if self.failures >= MAX_FAILURES:
            self._finish(at, "stopped", "failure_limit")
        else:
            self._wait(at, reason)

    def _wait(self, at: float, reason: str) -> None:
        if (self.status, self.reason) != ("waiting", reason):
            self.status, self.reason = "waiting", reason
            self._record(at, "waiting", reason=reason)

    def _finish(self, at: float, status: str, reason: str, **details) -> None:
        self.pending = self.loop = None
        self.status, self.reason = status, reason
        self._record(at, status, reason=reason, **details)

    def _record(self, at: float, entry: str, **details) -> None:
        self.events.append({"event": entry, "monotonic": at, **details})

    def report(self) -> dict:
        return {
            "mode": "offline_synthetic", "status": self.status, "reason": self.reason,
            "built_frame_id": self.built_frame, "visited_frame_id": self.visited_frame,
            "return_frame_id": self.return_frame,
            "inventory": dict(self.inventory.counts) if self.inventory is not None else None,
            "events": self.events,
        }


def base_cli(catalog_path: Path, policy_path: Path, trace_path: Path, *, slot_count: int) -> int:
    catalog = Catalog.load(catalog_path)
    policy = BasePolicy.load(policy_path, catalog)
    replay = BaseReplay(catalog, policy, slot_count)
    for event in trace_events(trace_path):
        replay.consume(event)
        if replay.status in DONE:
            break
    report = replay.report()
    print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if report["status"] == "completed" else 2
