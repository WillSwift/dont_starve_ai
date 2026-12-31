"""为一个工具目标选择已定位资源或可见的制作项。"""

from __future__ import annotations

from dataclasses import dataclass

from .action_replay import Intent, Sample
from .inventory import Inventory
from .planning_knowledge import Catalog, Recipe
from .windows import Rect


ACTION_SECONDS = 1.0


@dataclass(frozen=True)
class PlannedAction:
    kind: str
    subject: str
    intent: Intent
    box: Rect | None = None


def target_field(resource_id: str) -> str:
    return f"target.{resource_id}"


def project(sample: Sample, inventory: Inventory | None, catalog: Catalog) -> Sample:
    fields = dict(sample.fields)
    if inventory is not None:
        fields.update(inventory.slots)
    counts = inventory.counts if inventory is not None else None
    fields.update({f"stock.{item}": str(counts[item]) if counts is not None else None for item in catalog.stack_limits})
    for identifier in catalog.resources:
        field = f"resource.{identifier}"
        box = sample.boxes.get(field) if fields.get(field) == "present" else None
        fields[target_field(identifier)] = f"{box.left},{box.top},{box.right},{box.bottom}" if box else None
    return Sample(sample.frame_id, sample.observed_at, fields, sample.boxes, sample.reasons)


def pick_resource(
    catalog: Catalog, inventory: Inventory, sample: Sample, items: tuple[str, ...],
) -> tuple[PlannedAction | None, str]:
    wanted = set(items)
    sources = [resource for resource in catalog.resources.values() if resource.output.item_id in wanted]
    if not {resource.output.item_id for resource in sources} >= wanted:
        return None, "no_resource_source"
    visible = [resource for resource in sources if sample.fields.get(target_field(resource.id))]
    if not visible:
        return None, "resource_not_visible"
    feasible = [
        resource for resource in visible
        if inventory.room_for(resource.output.item_id, catalog.stack_limits[resource.output.item_id])
        >= resource.output.quantity
    ]
    if not feasible:
        return None, "inventory_full"

    def position(resource):
        box = sample.boxes[f"resource.{resource.id}"]
        return box.top, box.left, resource.id

    resource = min(feasible, key=position)
    box = sample.boxes[f"resource.{resource.id}"]
    field = target_field(resource.id)
    item = resource.output.item_id
    expected = {f"stock.{item}": str(inventory.counts[item] + resource.output.quantity)}
    intent = Intent(
        f"{resource.method}.{resource.id}",
        {**inventory.slots, field: sample.fields[field]}, expected, ACTION_SECONDS, 0,
    )
    return PlannedAction("gather", resource.id, intent, box), "gather"


def craft_item(catalog: Catalog, recipe: Recipe, inventory: Inventory, sample: Sample) -> tuple[PlannedAction | None, str]:
    field = f"craft.{recipe.id}"
    availability = sample.fields.get(field)
    if availability != "available":
        return None, "craft_blocked" if availability == "blocked" else "craft_unknown"
    counts = inventory.counts
    remaining = {item.item_id: counts[item.item_id] - item.quantity for item in recipe.ingredients}
    if any(count < 0 for count in remaining.values()):
        return None, "ingredients_missing"
    emptied = sum(remaining.get(stack.item_id) == 0 for stack in inventory.stacks)
    output = recipe.output
    if inventory.room_for(output.item_id, catalog.stack_limits[output.item_id], emptied_slots=emptied) < output.quantity:
        return None, "inventory_full"
    expected = {f"stock.{item}": str(count) for item, count in remaining.items()}
    expected[f"stock.{output.item_id}"] = str(counts[output.item_id] + output.quantity)
    intent = Intent(
        f"craft.{recipe.id}", {**inventory.slots, field: "available"}, expected,
        ACTION_SECONDS, 0,
    )
    return PlannedAction("craft", recipe.id, intent), "craft"
