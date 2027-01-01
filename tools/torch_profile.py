"""用用户提供的材料、配方、装备截图生成本地只读诊断配置。"""

import argparse
import json
from pathlib import Path

from dontstarve_ai.vision import VisionProfile, load_json


def calibrate(profile, sources, origin, session):
    if profile.get("frame_size") != [1280, 720]:
        raise ValueError("火炬校准需要 1280×720 客户区")
    regions = {row["field"]: row for row in profile["regions"]}

    def add(field, index, value, roi=None):
        if roi is not None:
            if field in regions:
                raise ValueError(f"配置已包含火炬区域 · {field}")
            regions[field] = dict(field=field, roi=roi, min_confidence=0.987, min_margin=0.01, templates=[])
        if field not in regions:
            raise ValueError(f"需要基础识别区域 · {field}")
        region = regions[field]
        region["templates"].append(dict(value=value, session=session, png=sources[index],
                                        source_origin=origin, source_roi=region["roi"]))

    for index, hunger in enumerate(("132", "131", "128")):
        add("hud.hunger", index, hunger)
        add("hud.phase", index, "day")
        add("hud.day", index, "1")
        add("world.light", index, "lit")
    add("inventory.01", 0, "cut_grass-2")
    add("inventory.02", 0, "twigs-2")
    add("craft.craft_torch", 1, "available", [246, 230, 373, 349])
    add("ui.torch_build", 1, "visible", [248, 439, 373, 484])
    add("hud.hand", 2, "torch")
    add("hud.torch_percent", 2, "99", [880, 698, 912, 716])
    profile["regions"] = list(regions.values())
    return profile


def extend_torch_profile(profile, sources, origin, session):
    """三张复核图依次为缺草、齐料和手持。沿用 720p 固定界面位置。"""
    regions = {row["field"]: row for row in profile["regions"]}

    def sample(index, value, roi):
        return dict(value=value, session=session, png=sources[index], source_origin=origin, source_roi=roi)

    materials = [t for name in ("inventory.01", "inventory.02") for t in regions[name]["templates"]
                 if t["value"] in {"cut_grass-1", "cut_grass-2", "twigs-1", "twigs-2"}]
    materials.append(sample(0, "torch-1", [188, 682, 218, 712]))
    for name, region in regions.items():
        if name.startswith("inventory."):
            left, top, right, bottom = region["roi"]
            region["roi"] = [left - 2, top, right + 2, bottom]
            region["templates"] = [t for t in region["templates"] if t["value"] == "empty"] + materials
            region["min_confidence"] = 0.90
            region["min_margin"] = 0.012
    for field, value in (("craft.craft_torch", "blocked"), ("hud.hand", "torch"),
                         ("hud.torch_percent", "95")):
        region = regions[field]
        region["templates"].append(sample(0 if value == "blocked" else 2, value, region["roi"]))
    return profile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("images", type=Path, nargs=3, help="按材料、配方、装备顺序传入 PNG")
    parser.add_argument("--session", required=True)
    parser.add_argument("--review", action="store_true", help="在火炬配置上补充缺草、齐料和手持 95% 的复核组")
    parser.add_argument("--origin", type=int, nargs=2, default=[2, 31])
    args = parser.parse_args()
    folder = args.base.resolve().parent
    if args.output.resolve().parent != folder:
        parser.error("新配置须与基础配置同目录")
    sources = [file.resolve().relative_to(folder).as_posix() for file in args.images]
    build = extend_torch_profile if args.review else calibrate
    config = build(load_json(args.base), sources, args.origin, args.session)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(config, stream, ensure_ascii=False, indent=2)
    try:
        print(VisionProfile(args.output).fingerprint)
    except (ValueError, OSError):
        args.output.unlink()
        raise


if __name__ == "__main__":
    main()
