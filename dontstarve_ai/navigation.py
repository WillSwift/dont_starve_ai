"""查询合成相邻区域与当前帧可见的出口。"""

from collections import deque

from .action_replay import Sample
from .planning_knowledge import ID_PATTERN


DIRECTIONS = ("north", "east", "south", "west")


def area_graph(areas) -> dict[str, dict[str, str]]:
    if not isinstance(areas, dict) or not 1 <= len(areas) <= 32:
        raise ValueError("策略需要 1 至 32 个合成区域")
    for area, exits in areas.items():
        if not ID_PATTERN.fullmatch(area) or not isinstance(exits, dict):
            raise ValueError("区域标识或相邻表无效")
        for direction, neighbor in exits.items():
            if direction not in DIRECTIONS or not isinstance(neighbor, str) or neighbor == area or neighbor not in areas:
                raise ValueError(f"区域的方向或目的地无效 · {area}")
    return areas


def visible_exits(areas: dict[str, dict[str, str]], sample: Sample, *, safe=False):
    exits = areas.get(sample.fields.get("nav.area"), {})
    for direction in DIRECTIONS:
        if direction in exits and sample.fields.get(f"nav.{direction}") == "open" and (
            not safe or sample.fields.get(f"escape.{direction}") == "safe"
        ):
            yield direction, exits[direction]


def route_distance(areas: dict[str, dict[str, str]], start: str, goal: str, *, avoid: str | None = None) -> int | None:
    frontier = deque([(start, 0)])
    seen = {start, avoid}
    while frontier:
        area, length = frontier.popleft()
        if area == goal:
            return length
        for neighbor in areas[area].values():
            if neighbor not in seen:
                seen.add(neighbor)
                frontier.append((neighbor, length + 1))
    return None


def step_toward(areas: dict[str, dict[str, str]], sample: Sample, goal: str, *, safe=False) -> tuple[str, str] | None:
    origin = sample.fields.get("nav.area")
    routes = []
    for direction, neighbor in visible_exits(areas, sample, safe=safe):
        length = route_distance(areas, neighbor, goal, avoid=origin)
        if length is not None:
            routes.append((length, direction, neighbor))
    if not routes:
        return None
    _, direction, neighbor = min(routes, key=lambda row: row[0])
    return direction, neighbor
