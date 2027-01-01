"""以合成策略选择补给、准备照明或探索可见出口。"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from .json_io import read_json
from .action_replay import Intent, Sample
from .harvest import ACTION_SECONDS, PlannedAction, craft_item, pick_resource, project
from .inventory import Inventory
from .navigation import area_graph, visible_exits
from .planning_knowledge import Catalog, Recipe
from .visual_state import GameState


@dataclass(frozen=True)
class SurvivalPolicy:
    food: str
    light: Recipe
    eat_below: int
    critical_below: int
    areas: dict[str, dict[str, str]]
    max_evidence_gap: float | None

    @classmethod
    def load(cls, path: Path, catalog: Catalog) -> SurvivalPolicy:
        data = read_json(path)
        if (
            not isinstance(data, dict) or type(data.get("version")) is not int
            or data["version"] != 1 or data.get("mode") != "synthetic"
        ):
            raise ValueError("生存策略需要 version 为 1、mode 为 synthetic 的 JSON 对象")
        food, light = data.get("food_item"), data.get("light_recipe")
        if not isinstance(food, str) or food not in catalog.stack_limits:
            raise ValueError("食物必须在模拟目录中登记")
        if not isinstance(light, str) or light not in catalog.recipes:
            raise ValueError("便携光源配方必须在模拟目录中登记")
        recipe = catalog.recipes[light]
        if recipe.output.item_id == food or recipe.output.quantity != 1:
            raise ValueError("光源配方需单次产出一件独立的便携光源")
        critical, eat = data.get("critical_below"), data.get("eat_below")
        if type(critical) is not int or type(eat) is not int or not 1 <= critical < eat <= 200:
            raise ValueError("饥饿阈值须为有序正整数且不超过 200")
        gap = data.get("max_evidence_gap_seconds")
        if gap is not None and (type(gap) not in (int, float) or not 0.5 <= gap <= 60):
            raise ValueError("合成生存的最大观测间隔须为 0.5 至 60 秒")
        return cls(food, recipe, eat, critical, area_graph(data.get("areas")), gap)


def _number(value, limit: int) -> int | None:
    if isinstance(value, str) and 1 <= len(value) <= 3 and value.isascii() and value.isdigit():
        number = int(value)
        if 0 <= number <= limit:
            return number
    return None


@dataclass(frozen=True)
class SurvivalView:
    day: int | None
    phase: str | None
    hunger: int | None
    health: int | None
    light: str | None
    hand: str | None

    @classmethod
    def read(cls, sample: Sample) -> SurvivalView:
        fields = sample.fields
        light = fields.get("world.light")
        return cls(_number(fields.get("hud.day"), 99), fields.get("hud.phase"),
                   _number(fields.get("hud.hunger"), 200), _number(fields.get("hud.health"), 200),
                   light if light in ("lit", "dark") else None,
                   fields.get("hud.hand"))


def _explore(policy: SurvivalPolicy, sample: Sample, visits: Counter[str]) -> tuple[PlannedAction | None, str]:
    area = sample.fields.get("nav.area")
    if area not in policy.areas:
        return None, "area_unknown"
    routes = list(visible_exits(policy.areas, sample))
    if not routes:
        return None, "no_visible_exit"
    direction, destination = min(routes, key=lambda route: visits[route[1]])
    field = f"nav.{direction}"
    intent = Intent(
        f"explore.{direction}", {"nav.area": area, field: "open", "world.light": "lit"},
        {"nav.area": destination}, ACTION_SECONDS, 0,
    )
    return PlannedAction("explore", destination, intent), "explore"


def _eat(policy: SurvivalPolicy, inventory: Inventory, sample: Sample) -> tuple[PlannedAction, str]:
    item = policy.food
    intent = Intent(
        f"eat.{item}", {**inventory.slots, "hud.hunger": sample.fields["hud.hunger"]},
        {f"stock.{item}": str(inventory.counts[item] - 1), "effect.hunger_risen": "yes"}, ACTION_SECONDS, 0,
    )
    return PlannedAction("eat", item, intent), "eat"


def _equip(policy: SurvivalPolicy, inventory: Inventory, sample: Sample) -> tuple[PlannedAction, str]:
    item = policy.light.output.item_id
    intent = Intent(
        f"equip.{item}", {**inventory.slots, "hud.hand": "empty", "world.light": sample.fields["world.light"]},
        {f"stock.{item}": str(inventory.counts[item] - 1), "hud.hand": item, "world.light": "lit"},
        ACTION_SECONDS, 0,
    )
    return PlannedAction("equip_light", item, intent), "equip_light"


def _prepare_light(
    policy: SurvivalPolicy, catalog: Catalog, inventory: Inventory, sample: Sample,
) -> tuple[PlannedAction | None, str]:
    counts = inventory.counts
    missing = tuple(amount.item_id for amount in policy.light.ingredients if counts[amount.item_id] < amount.quantity)
    if missing:
        return pick_resource(catalog, inventory, sample, missing)
    return craft_item(catalog, policy.light, inventory, sample)


def choose_survival_action(
    policy: SurvivalPolicy, catalog: Catalog, inventory: Inventory, sample: Sample,
    view: SurvivalView, visits: Counter[str],
) -> tuple[PlannedAction | None, str]:
    if view.hunger is None or view.health is None or view.light is None or view.hand is None:
        return None, "needs_unknown"
    light = policy.light.output.item_id
    counts = inventory.counts
    portable = counts[light] > 0
    held = view.hand == light and view.light == "lit"

    if view.light == "dark":
        if portable and view.hand == "empty":
            return _equip(policy, inventory, sample)
        return None, "unsafe_darkness"

    if view.phase == "dusk" and not held and view.hunger >= policy.critical_below:
        if portable and view.hand == "empty":
            return _equip(policy, inventory, sample)
        if portable:
            return None, "hand_unavailable"
        return _prepare_light(policy, catalog, inventory, sample)

    if view.hunger < policy.eat_below:
        if counts[policy.food]:
            return _eat(policy, inventory, sample)
        if view.phase == "night":
            return None, "unsafe_hunger" if view.hunger < policy.critical_below else "night_wait"
        plan, reason = pick_resource(catalog, inventory, sample, (policy.food,))
        if plan:
            return plan, reason
        if view.phase == "day" and reason == "resource_not_visible":
            route, route_reason = _explore(policy, sample, visits)
            if route:
                return route, route_reason
        return None, "unsafe_hunger" if view.hunger < policy.critical_below else reason

    if view.phase == "day" and not (portable or held):
        plan, reason = _prepare_light(policy, catalog, inventory, sample)
        if plan or reason != "resource_not_visible":
            return plan, reason
        return _explore(policy, sample, visits)
    return None, "prepared_waiting"


class SurvivalPreview:
    """只读单帧推演，不创建待执行动作或跨帧确认。"""

    def __init__(self, catalog_path, policy_path, slots):
        count = int(slots)
        if not 1 <= count <= 20:
            raise ValueError("可见库存格数量须为 1 至 20")
        self.catalog = Catalog.load(Path(catalog_path))
        self.policy = SurvivalPolicy.load(Path(policy_path), self.catalog)
        self.slots = tuple(f"inventory.{index:02}" for index in range(1, count + 1))

    def _torch_evidence(self, fields, inventory):
        """只记录可见配方条件。完整生存判断仍由策略处理。"""
        hand = fields.get("hud.hand")
        recipe = fields.get("craft.craft_torch")
        button = fields.get("ui.torch_build") == "visible"
        evidence = {
            "hand": hand, "hand_percent": fields.get("hud.torch_percent") if hand == "torch" else None,
            "recipe": recipe, "button_visible": button, "materials": None,
            "stored_torches": None, "status": "inventory_unknown",
        }
        if inventory is None:
            return evidence
        counts = inventory.counts
        evidence["stored_torches"] = counts["torch"]
        evidence["materials"] = {part.item_id: counts[part.item_id] for part in self.policy.light.ingredients}
        if hand == "torch":
            evidence["status"] = "equipped"
        elif any(counts[part.item_id] < part.quantity for part in self.policy.light.ingredients):
            evidence["status"] = "materials_missing"
        elif recipe == "available" and button:
            evidence["status"] = "available"
        elif recipe == "blocked":
            evidence["status"] = "blocked"
        else:
            evidence["status"] = "unconfirmed"
        return evidence

    def evaluate(self, state: GameState) -> dict:
        result = {"mode": "synthetic", "action": None, "reason": state.status}
        if state.status != "observed":
            return result
        fields = {name: item.value for name, item in state.fields.items()}
        if any(name.startswith("inventory.") and name not in self.slots for name in fields):
            result["reason"] = "slot_count_mismatch"
            return result
        sample = Sample(
            state.frame_id, state.observed_at, fields,
            {k: v.box for k, v in state.fields.items() if v.value is not None and v.box is not None},
            {k: v.reason for k, v in state.fields.items()},
        )
        view = SurvivalView.read(sample)
        if view.health == 0 or view.hunger == 0:
            result["reason"] = "no_health" if view.health == 0 else "no_hunger"
            return result
        required = {
            "hud.day": view.day, "hud.phase": view.phase in ("day", "dusk", "night"),
            "hud.health": view.health, "hud.hunger": view.hunger,
            "world.light": view.light, "hud.hand": view.hand,
        }
        missing = [field for field, valid in required.items() if not valid]
        inventory = Inventory.read(sample, self.slots, self.catalog)
        if self.policy.light.id == "craft_torch" and "ui.torch_build" in fields:
            result["torch"] = self._torch_evidence(fields, inventory)
        if inventory is None:
            missing.extend(slot for slot in self.slots if Inventory.read(sample, (slot,), self.catalog) is None)
        if missing:
            result.update(reason="incomplete_evidence", missing=missing)
            return result
        projected = project(sample, inventory, self.catalog)
        plan, reason = choose_survival_action(self.policy, self.catalog, inventory, projected, view, Counter())
        result["reason"] = reason
        button = state.fields.get("ui.torch_build")
        craft_torch = plan and plan.kind == "craft" and plan.subject == "craft_torch"
        if button and button.value == "visible" and not craft_torch:
            result["reason"] = "torch_panel_unverified"
            return result
        if plan is not None:
            target = plan.box
            if craft_torch and button:
                if button.value != "visible" or button.box is None:
                    result.update(reason="build_button_unknown", missing=["ui.torch_build"])
                    return result
                target = button.box
            result["action"] = {"kind": plan.kind, "subject": plan.subject,
                                "target": asdict(target) if target else None}
        elif reason in {"area_unknown", "no_visible_exit", "resource_not_visible"}:
            counts = inventory.counts
            if view.hunger < self.policy.eat_below and (
                view.phase != "dusk" or view.hunger < self.policy.critical_below
                or (view.hand == self.policy.light.output.item_id and view.light == "lit")
            ):
                wanted = {self.policy.food}
            else:
                wanted = {i.item_id for i in self.policy.light.ingredients if counts[i.item_id] < i.quantity}
            result["missing_targets"] = [
                f"resource.{item.id}" for item in self.catalog.resources.values()
                if item.output.item_id in wanted and not projected.fields.get(f"target.{item.id}")
            ]
        elif reason == "craft_unknown":
            result["missing"] = [f"craft.{self.policy.light.id}"]
        return result
