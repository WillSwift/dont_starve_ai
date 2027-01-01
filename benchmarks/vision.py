"""复现 1280×720 合成视觉压力测试，单独测量资源与 HUD。"""

import argparse
import json
from math import ceil
from pathlib import Path
from platform import platform, python_version
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter, process_time

import cv2
import numpy as np

from dontstarve_ai.vision import VisionProfile


FEATURES = [
    ("hud.phase", (1120, 0, 1280, 150), ["day", "dusk", "night"], 32),
    ("hud.day", (1040, 0, 1120, 60), ["1", "2", "3"], 24),
    ("hud.health", (1120, 160, 1170, 235), ["low", "medium", "full"], 24),
    ("hud.hunger", (1170, 160, 1220, 235), ["low", "medium", "full"], 24),
    ("hud.sanity", (1220, 160, 1280, 235), ["low", "medium", "full"], 24),
    ("inventory.01", (280, 660, 335, 720), ["empty", "twigs", "grass"], 32),
    ("inventory.02", (335, 660, 390, 720), ["empty", "twigs", "grass"], 32),
    ("resource.grass", (120, 140, 1060, 590), ["present"] * 4, 40),
]


def fixture(root, paired_slots=0):
    rng = np.random.default_rng(42)
    rgb = rng.integers(0, 65, (720, 1280, 3), dtype=np.uint8)
    regions = []
    features = FEATURES
    if paired_slots:
        slots = []
        for index in range(paired_slots):
            left = 65 + 56 * index
            slot = f"{index + 1:02}"
            slots.extend((
                (f"inventory.{slot}", (left, 665, left + 28, 701), ["twigs", "empty", "cut_grass", "flint"], 22),
                (f"inventory_count.{slot}", (left + 29, 672, left + 49, 704), list("123456789"), 14),
            ))
        features = FEATURES[:-3] + slots + FEATURES[-1:]
    for index, (name, box, values, side) in enumerate(features):
        templates = []
        for version, value in enumerate(values):
            bitmap = rng.integers(135, 255, (side, side, 3), dtype=np.uint8)
            filename = f"template-{index}-{version}.png"
            ok, content = cv2.imencode(".png", cv2.cvtColor(bitmap, cv2.COLOR_RGB2BGR))
            if not ok:
                raise RuntimeError("合成模板编码失败")
            (root / filename).write_bytes(content.tobytes())
            templates.append({"value": value, "session": "synthetic", "png": filename})
            if version == 0:
                x, y = box[:2]
                rgb[y:y + side, x:x + side] = bitmap
        regions.append({"field": name, "roi": box, "min_confidence": 0.98,
                        "min_margin": 0.03, "templates": templates})
    return rgb, regions


def measure(profile, rgb, expected, samples):
    wall, cpu = [], []
    for index in range(10 + samples):
        start, start_cpu = perf_counter(), process_time()
        frame = profile.inspect(rgb, frame_id=str(index), observed_at=start, source="synthetic")
        duration, cpu_time = perf_counter() - start, process_time() - start_cpu
        if [row.value for row in frame.observations] != expected:
            raise RuntimeError(f"合成帧识别结果异常 · {frame}")
        if index >= 10:
            wall.append(duration * 1000)
            cpu.append(cpu_time * 1000)
    return {
        "wall_p50_ms": round(median(wall), 2),
        "wall_p95_ms": round(sorted(wall)[ceil(samples * 0.95) - 1], 2),
        "process_cpu_p50_ms": round(median(cpu), 2),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=60)
    parser.add_argument("--split", action="store_true", help="附加 HUD、资源及无目标场景")
    parser.add_argument("--paired-slots", type=int, choices=range(1, 21), default=0,
                        help="用指定数量的独立图标和数量区替换原有两格")
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("至少测量一次")
    report = {
        "platform": platform(), "python": python_version(), "opencv": cv2.__version__,
        "numpy": np.__version__, "opencv_threads": cv2.getNumThreads(), "seed": 42,
        "warmup": 10, "samples": args.samples, "paired_slots": args.paired_slots,
    }
    with TemporaryDirectory() as directory:
        root = Path(directory)
        rgb, regions = fixture(root, args.paired_slots)
        report["regions"] = len(regions)
        report["templates"] = sum(len(region["templates"]) for region in regions)
        groups = {"all": regions}
        if args.split:
            groups.update(hud_inventory=regions[:-1], grass=regions[-1:], absent=regions)
        for name, group in groups.items():
            path = root / "profile.json"
            path.write_text(json.dumps({"version": 1, "frame_size": [1280, 720], "regions": group}), encoding="utf-8")
            profile = VisionProfile(path)
            expected = [region["templates"][0]["value"] for region in group]
            image = rgb
            if name == "absent":
                image = rgb.copy()
                image[140:180, 120:160] = 0
                expected[-1] = None
            report[name] = measure(profile, image, expected, args.samples)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
