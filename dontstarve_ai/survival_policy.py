"""以合成策略选择补给、准备照明或探索可见出口。"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .action_replay import Intent, Sample
from .harvest import ACTION_SECONDS, PlannedAction, craft_item, pick_resource
from .inventory import Inventory
from .planning_knowledge import ID_PATTERN, Catalog, Recipe


DIRECTIONS = ("north", "east", "south", "west")


@dataclass(frozen=True)
class SurvivalPolicy:
    food: str
    light: Recipe
    eat_below: int
    critical_below: int
    areas: dict[str, dict[str, str]]

    @classmethod
    def load(cls, path: Path, catalog: Catalog) -> SurvivalPolicy:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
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
        areas = data.get("areas")
        if not isinstance(areas, dict) or not 1 <= len(areas) <= 32:
            raise ValueError("生存策略需要 1 至 32 个合成区域")
        for area, exits in areas.items():
            if not ID_PATTERN.fullmatch(area) or not isinstance(exits, dict):
                raise ValueError("区域标识或相邻表无效")
            for direction, neighbor in exits.items():
                if direction not in DIRECTIONS or not isinstance(neighbor, str) or neighbor == area or neighbor not in areas:
                    raise ValueError(f"区域的方向或目的地无效 · {area}")
        return cls(food, recipe, eat, critical, areas)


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
    exits = policy.areas[area]
    routes = [
        (visits[exits[direction]], index, direction, exits[direction])
        for index, direction in enumerate(DIRECTIONS)
        if direction in exits and sample.fields.get(f"nav.{direction}") == "open"
    ]
    if not routes:
        return None, "no_visible_exit"
    _, _, direction, destination = min(routes)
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

    if view.phase == "dusk" and not held:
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
