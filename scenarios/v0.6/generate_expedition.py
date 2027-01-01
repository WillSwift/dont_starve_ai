"""生成独立编排的十夜观测替身供 expedition-replay 使用。"""

import argparse
import json
from pathlib import Path


CASES = ("routine", "retreat", "blocked_site")


class Fixture:
    def __init__(self):
        self.day = 1
        self.phase = "day"
        self.area = "home"
        self.hunger = 58
        self.stock = []
        self.placed = False
        self.index = 0

    def frame(self, *, exit_directions=(), safe_exits=(), risk="clear", site=None, craft=None,
              hand="empty", light="lit", resource=None):
        fields = {}

        def label(field, value, **info):
            fields[field] = {"value": value, "reason": "matched", "confidence": 1, **info}

        label("hud.day", str(self.day))
        label("hud.phase", self.phase)
        label("hud.health", "100")
        label("hud.hunger", str(self.hunger))
        label("hud.hand", hand)
        label("world.light", light)
        label("risk.level", risk)
        label("nav.area", self.area)
        for offset in range(4):
            slot = self.stock[offset] if offset < len(self.stock) else "empty"
            label(f"inventory.{offset + 1:02}", slot)
        for direction in exit_directions:
            label(f"nav.{direction}", "open")
        for direction in safe_exits:
            label(f"escape.{direction}", "safe")
        if self.area == "home":
            label("base.structure", "present" if self.placed else "absent")
        if site is not None:
            label("base.site", site, box={"left": 410, "top": 365, "right": 475, "bottom": 425})
        if craft is not None:
            label(f"craft.{craft}", "available")
        if resource is not None:
            left = 145 + self.day * 8 + self.index % 5 * 10
            label(f"resource.{resource}", "present",
                  box={"left": left, "top": 165, "right": left + 19, "bottom": 187})
        self.index += 1
        at = (self.index - 1) / 4
        return {"event": "vision", "result": "observed", "monotonic": at, "observed_at": at,
                "frame_id": f"frame-{self.index:03}", "fields": fields}


def itinerary(case):
    fixture = Fixture()
    fixture.stock = ["logs-2", "rocks-12"]
    if case == "blocked_site":
        yield fixture.frame(site="blocked", craft="build_fire_pit")
    yield fixture.frame(site="clear", craft="build_fire_pit")
    fixture.stock = []
    fixture.placed = True
    yield fixture.frame(exit_directions=("east",))
    fixture.area = "grove"
    yield fixture.frame(exit_directions=("north",))
    fixture.area = "ridge"
    yield fixture.frame(exit_directions=("south",))
    fixture.area = "grove"
    yield fixture.frame(exit_directions=("west",))
    fixture.area = "home"
    yield fixture.frame()

    for day in range(1, 11):
        fixture.day = day
        fixture.phase = "day"
        fixture.stock = []
        fixture.hunger = 34
        if case == "retreat" and day == 4:
            yield fixture.frame(exit_directions=("east",))
            fixture.area = "grove"
            yield fixture.frame(exit_directions=("west",), safe_exits=("west",), risk="near")
            fixture.area = "home"
            yield fixture.frame()
        yield fixture.frame(resource="berry_bush")
        fixture.stock = ["berries-1"]
        yield fixture.frame()
        fixture.stock = []
        fixture.hunger = 59
        yield fixture.frame(resource="sapling")
        fixture.stock = ["twigs-1"]
        yield fixture.frame(resource="sapling")
        fixture.stock = ["twigs-2"]
        yield fixture.frame(resource="grass")
        fixture.stock = ["twigs-2", "cut_grass-1"]
        yield fixture.frame(resource="grass")
        fixture.stock = ["twigs-2", "cut_grass-2"]
        yield fixture.frame(craft="craft_torch")
        fixture.stock = ["torch-1"]
        yield fixture.frame()
        fixture.phase = "dusk"
        yield fixture.frame()
        fixture.stock = []
        yield fixture.frame(hand="torch")
        fixture.phase = "night"
        yield fixture.frame(hand="torch")

    fixture.day = 11
    fixture.phase = "day"
    yield fixture.frame()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with args.output.open("x", encoding="utf-8") as output:
        for row in itinerary(args.case):
            print(json.dumps(row, ensure_ascii=False), file=output)


if __name__ == "__main__":
    main()
