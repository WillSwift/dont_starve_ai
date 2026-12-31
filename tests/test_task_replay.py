import json
import subprocess
import sys
from pathlib import Path

import pytest

from dontstarve_ai import __main__ as cli
from dontstarve_ai.planning_knowledge import Catalog


ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ROOT / "scenarios" / "v0.4"
CATALOG = SCENARIOS / "catalog.json"


def command(trace, slots=3, catalog=CATALOG):
    return ["task-replay", "--catalog", str(catalog), "--trace", str(trace),
            "--recipe", "craft_axe", "--slots", str(slots)]


def observed(at, frame, slots, *, target=None, craft=None, captured=None, extra=None):
    fields = {f"inventory.{i:02}": {"value": value, "reason": "matched", "confidence": 1}
              for i, value in enumerate(slots, 1)}
    if craft is not None:
        fields["craft.craft_axe"] = {"value": craft, "reason": "matched"}
    if target is not None:
        fields["resource.sapling"] = {
            "value": "present", "reason": "matched",
            "box": dict(left=target, top=50, right=target + 20, bottom=72),
        }
    fields.update(extra or {})
    return {
        "event": "vision", "result": "observed", "monotonic": at,
        "observed_at": at if captured is None else captured, "frame_id": frame, "fields": fields,
    }


def run_trace(tmp_path, capsys, events, *, slots=3, expected=2):
    trace = tmp_path / "trace.jsonl"
    trace.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")

    def forbidden():
        pytest.fail("离线任务回放尝试初始化 Windows 窗口 API")

    assert cli.main(command(trace, slots=slots), windows_factory=forbidden) == expected
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("number,order", [
    (1, ["sapling", "ground_flint", "craft_axe"]),
    (2, ["ground_flint", "sapling", "craft_axe"]),
    (3, ["sapling", "ground_flint", "sapling", "craft_axe"]),
])
def test_openings_via_module_entrypoint(number, order):
    argv = [sys.executable, "-B", "-m", "dontstarve_ai", *command(SCENARIOS / f"opening-{number}.jsonl")]
    run = subprocess.run(argv, cwd=ROOT, capture_output=True, check=True, encoding="utf-8")
    report = json.loads(run.stdout)
    assert report["mode"] == "offline_synthetic"
    assert report["status"] == "completed"
    assert report["inventory"] == {"axe": 1}
    assert report["confirmed_gathers"] == 2
    plans = [event for event in report["events"] if event["event"] == "planned"]
    assert [plan["subject"] for plan in plans] == order
    assert plans[0]["target"]["left"] > 0
    assert plans[-1]["intent"]["expected"] == {"stock.twigs": "0", "stock.flint": "0", "stock.axe": "1"}
    confirmed = [event for event in report["events"] if event["event"] == "action.confirmed"]
    for item in confirmed:
        plan = plans[item["action_id"] - 1]
        assert item["frame_id"] != plan["frame_id"] and item["observed_at"] > plan["monotonic"]
    if number == 3:
        assert any(row.get("reason") == "target_lost" for row in report["events"])


@pytest.mark.parametrize("inventory,craft,target,reason", [
    (["twigs", "empty", "empty"], None, 30, "inventory_unknown"),
    (["twigs-5", "empty", "empty"], None, 30, "inventory_unknown"),
    (["filler-1", None, "empty"], None, 30, "inventory_unknown"),
    (["filler-1", "filler-1", "filler-1"], None, 30, "inventory_full"),
    (["twigs-1", "flint-1", "empty"], "blocked", None, "craft_blocked"),
    (["twigs-1", "flint-1", "empty"], None, None, "craft_unknown"),
    (["empty", "empty", "empty"], None, None, "resource_not_visible"),
])
def test_unknown_full_and_blocked_wait(tmp_path, capsys, inventory, craft, target, reason):
    out = run_trace(tmp_path, capsys, [observed(0, "start", inventory, target=target, craft=craft)])
    assert out["status"] == "waiting" and out["reason"] == reason
    assert out["actions"] == 0


def test_stale_duplicate_and_claimed_stock_cannot_confirm(tmp_path, capsys):
    empty = ["empty", "empty", "empty"]
    twigs = ["twigs-1", "empty", "empty"]
    forged = {"stock.twigs": {"value": "1", "reason": "matched", "confidence": 1}}
    out = run_trace(tmp_path, capsys, [
        observed(0, "start", empty, target=43),
        observed(0.2, "start", twigs, target=43),
        observed(0.85, "stale", twigs, target=43, captured=0.25),
        observed(0.9, "forged", ["twigs", "empty", "empty"], target=43, extra=forged),
        {"event": "tick", "monotonic": 1},
    ])
    assert out["inventory"] is None
    assert out["confirmed_gathers"] == 0
    assert out["actions"] == 1 and out["reason"] == "action_timeout"
    assert any(row["event"] == "action.timeout" for row in out["events"])


@pytest.mark.parametrize("stop", [
    {"event": "safety", "result": "stopped", "reason": "emergency_stop", "monotonic": 0.2},
    {"event": "vision", "result": "capture_unavailable", "monotonic": 0.2},
])
def test_stop_discards_evidence_and_does_not_restart(tmp_path, capsys, stop):
    out = run_trace(tmp_path, capsys, [
        observed(0, "start", ["empty", "empty", "empty"], target=43),
        stop,
        observed(0.5, "after", ["empty", "empty", "empty"], target=60),
    ])
    assert out["inventory"] is None and out["actions"] == 1
    assert (out["status"], out["reason"]) == ("stopped", "safety_stop")
    assert out["events"][-1]["evidence"] == stop.get("reason", stop["result"])


def test_repeated_failure_has_finite_replans(tmp_path, capsys):
    out = run_trace(tmp_path, capsys, [
        observed(i / 2, f"frame-{i}", ["empty", "empty", "empty"], target=40 if i % 2 == 0 else None)
        for i in range(12)
    ])
    assert (out["status"], out["reason"], out["actions"]) == ("stopped", "failure_limit", 3)


def test_confirmed_craft_can_use_slots_freed_by_consumption(tmp_path, capsys):
    out = run_trace(tmp_path, capsys, [
        observed(0, "start", ["twigs-1", "flint-1"], craft="available"),
        observed(0.5, "end", ["empty", "axe-1"]),
    ], slots=2, expected=0)
    assert out["status"] == "completed"


def test_seeing_tool_without_consumption_does_not_confirm_craft(tmp_path, capsys):
    out = run_trace(tmp_path, capsys, [
        observed(0, "start", ["twigs-1", "flint-1", "empty"], craft="available"),
        observed(0.5, "partial", ["twigs-1", "flint-1", "axe-1"]),
        {"event": "tick", "monotonic": 1},
        observed(1.25, "late", ["empty", "empty", "axe-1"]),
    ])
    assert out["status"] == "stopped" and out["reason"] == "tool_seen_without_confirmation"
    assert all(row["event"] != "action.confirmed" for row in out["events"])


def test_invalid_position_does_not_target_presence(tmp_path, capsys):
    result = run_trace(tmp_path, capsys, [
        observed(0, "start", ["empty", "empty", "empty"], target=-1),
    ])
    assert result["actions"] == 0 and result["reason"] == "resource_not_visible"


def test_timeout_has_no_inferred_inventory_or_follow_up(tmp_path, capsys):
    out = run_trace(tmp_path, capsys, [
        observed(0, "start", ["empty", "empty", "empty"]),
        {"event": "tick", "monotonic": 61},
    ])
    assert (out["status"], out["reason"], out["inventory"]) == ("stopped", "task_timeout", None)


@pytest.mark.parametrize("defect", ["mode", "reference", "quantity", "duplicate"])
def test_catalog_rejects_invalid_model(tmp_path, defect):
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    if defect == "mode":
        catalog["mode"] = "DS_ROG"
    elif defect == "reference":
        catalog["recipes"][0]["output"]["item_id"] = "unrecorded"
    elif defect == "quantity":
        catalog["resources"][0]["output"]["quantity"] = True
    else:
        catalog["resources"].append(catalog["resources"][0])
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(catalog), encoding="utf-8")
    with pytest.raises(ValueError):
        Catalog.load(path)


def test_replan_waits_for_capture_after_previous_failure(tmp_path, capsys):
    empty = ["empty", "empty", "empty"]
    out = run_trace(tmp_path, capsys, [
        observed(0, "first", empty, target=43),
        {"event": "tick", "monotonic": 1},
        observed(1.1, "queued_before_timeout", empty, target=43, captured=0.9),
        observed(1.25, "fresh", empty, target=65),
    ])
    plans = [row for row in out["events"] if row["event"] == "planned"]
    assert [row["frame_id"] for row in plans] == ["first", "fresh"]
