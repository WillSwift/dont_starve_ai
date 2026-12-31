import json
from dataclasses import asdict
from pathlib import Path

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from dontstarve_ai import __main__ as cli
from dontstarve_ai.action_replay import Sample, trace_events
from dontstarve_ai.inventory import Inventory
from dontstarve_ai.planning_knowledge import Catalog
from dontstarve_ai.vision import VisionProfile


ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "scenarios" / "v0.4" / "catalog.json"


def profile_for(tmp_path, *, digit_label="2", include_icon=True):
    rng = np.random.default_rng(601)
    rows = []
    patches = []
    fields = [
        ("inventory.01", ["twigs"]),
        ("inventory_count.01", ["1", digit_label]),
        ("inventory.02", ["flint-1", "empty"]),
        ("inventory.03", ["empty", "axe-1"]),
        ("craft.craft_axe", ["available"]),
    ]
    for index, (field, labels) in enumerate(fields):
        left = index * 10
        templates = []
        images = []
        for version, label in enumerate(labels):
            patch = rng.integers(70, 255, (7, 8, 3), dtype=np.uint8)
            name = f"template-{index}-{version}.png"
            ok, encoded = cv2.imencode(".png", cv2.cvtColor(patch, cv2.COLOR_RGB2BGR))
            assert ok
            (tmp_path / name).write_bytes(encoded.tobytes())
            templates.append({"value": label, "png": name, "session": "synthetic-calibration"})
            images.append(patch)
        if index or include_icon:
            rows.append({"field": field, "roi": [left, 0, left + 8, 7], "min_confidence": 0.98,
                         "min_margin": 0.02, "templates": templates})
        patches.append(images)
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"version": 1, "frame_size": [50, 14], "regions": rows}), encoding="utf-8")
    return profile, patches


def traced_frame(profile, patches, variants, at, frame):
    rgb = np.zeros((14, 50, 3), dtype=np.uint8)
    for index, variant in enumerate(variants):
        left = index * 10
        rgb[:7, left:left + 8] = patches[index][variant]
    observed = profile.inspect(rgb, frame_id=frame, observed_at=at, source="synthetic")
    return {"event": "vision", "result": "observed", "monotonic": at, "observed_at": at, "frame_id": frame,
            "fields": {item.field: asdict(item) for item in observed.observations}}


def test_two_png_regions_drive_actual_craft_replay(tmp_path, capsys):
    profile_path, patches = profile_for(tmp_path)
    profile = VisionProfile(profile_path)
    first = traced_frame(profile, patches, [0, 1, 0, 0, 0], 0, "before")
    second = traced_frame(profile, patches, [0, 0, 1, 1, 0], 0.5, "after")
    trace = tmp_path / "trace.jsonl"
    trace.write_text(json.dumps(first) + "\n" + json.dumps(second) + "\n", encoding="utf-8")

    def forbidden():
        pytest.fail("合成回放尝试初始化 Windows 窗口 API")

    assert cli.main(["task-replay", "--catalog", str(CATALOG), "--recipe", "craft_axe", "--slots", "3",
                     "--trace", str(trace)], windows_factory=forbidden) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["inventory"] == {"twigs": 1, "axe": 1}
    plan, *_ = report["events"]
    assert plan["intent"]["preconditions"]["inventory.01"] == "twigs-2"
    assert plan["intent"]["expected"]["stock.twigs"] == "1"
    assert first["fields"]["inventory.01"]["value"] == "twigs"


@pytest.mark.parametrize("icon,digit,reason,expected", [
    ("twigs", "2", "matched", "twigs-2"),
    ("twigs-2", "2", "matched", "twigs-2"),
    ("twigs-2", None, "low_confidence", "twigs-2"),
    ("empty", None, "low_confidence", "empty"),
    ("twigs-2", "1", "matched", None),
    ("twigs-2", None, "conflicting", None),
    ("twigs-2", None, "invalid_evidence", None),
    ("empty", "1", "matched", None),
    ("twigs", None, "low_confidence", None),
    ("twigs", "5", "matched", None),
])
def test_slot_quantity_requires_consistent_visible_evidence(icon, digit, reason, expected):
    sample = Sample("a", 0, {"inventory.01": icon, "inventory_count.01": digit},
                    reasons={"inventory_count.01": reason})
    inventory = Inventory.read(sample, ("inventory.01",), Catalog.load(CATALOG))
    if expected is None:
        assert inventory is None
    else:
        assert inventory.slots == {"inventory.01": expected}


def test_count_from_another_frame_is_not_reused(tmp_path):
    trace = tmp_path / "trace.jsonl"
    trace.write_text('''{"event":"vision","result":"observed","monotonic":0,"observed_at":0,"frame_id":"first","fields":{"inventory_count.01":{"value":"2","reason":"matched"}}}
{"event":"vision","result":"observed","monotonic":0.25,"observed_at":0.25,"frame_id":"second","fields":{"inventory.01":{"value":"twigs","reason":"matched"}}}
''', encoding="utf-8")
    catalog = Catalog.load(CATALOG)
    assert all(Inventory.read(event.sample, ("inventory.01",), catalog) is None for event in trace_events(trace))


@pytest.mark.parametrize("kwargs,message", [
    ({"digit_label": "0"}, "库存数量标签"),
    ({"include_icon": False}, "需要对应的库存格"),
])
def test_count_regions_reject_invalid_labels_and_missing_base_slot(tmp_path, kwargs, message):
    profile, _ = profile_for(tmp_path, **kwargs)
    with pytest.raises(ValueError, match=message):
        VisionProfile(profile)


def test_twenty_paired_slots_fit_profile_region_limit(tmp_path):
    profile, _ = profile_for(tmp_path)
    settings = json.loads(profile.read_text(encoding="utf-8"))
    icon, count = settings["regions"][:2]
    settings["regions"] = [
        {**original, "field": f"{prefix}.{slot:02}"}
        for slot in range(1, 21)
        for prefix, original in [("inventory", icon), ("inventory_count", count)]
    ]
    profile.write_text(json.dumps(settings), encoding="utf-8")
    assert len(VisionProfile(profile).fields) == 40
