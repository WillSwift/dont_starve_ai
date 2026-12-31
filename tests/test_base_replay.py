import json
import subprocess
import sys
from pathlib import Path

import pytest

from dontstarve_ai import __main__ as cli
from dontstarve_ai.action_replay import Sample
from dontstarve_ai.navigation import step_toward


ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ROOT / "scenarios" / "v0.6"


def argv(path):
    return ["base-replay", "--catalog", str(SCENARIOS / "catalog.json"), "--policy",
            str(SCENARIOS / "policy.json"), "--trace", str(path), "--slots", "4"]


def visual(i, *, area="home", stock=None, extra=None, captured=None):
    slots = stock if stock is not None else ["empty"] * 4
    fields = {f"inventory.{index:02}": {"value": item, "reason": "matched"} for index, item in enumerate(slots, 1)}
    fields.update({key: {"value": value, "reason": "matched"}
                   for key, value in {"nav.area": area, "risk.level": "clear", **(extra or {})}.items()})
    return {"event": "vision", "result": "observed", "frame_id": f"frame-{i}", "monotonic": i / 4,
            "observed_at": i / 4 if captured is None else captured, "fields": fields}


def build_site(index):
    row = visual(index, stock=["logs-2", "rocks-12", "empty", "empty"],
                 extra={"base.structure": "absent", "base.site": "clear", "craft.build_fire_pit": "available"})
    row["fields"]["base.site"]["box"] = {"left": 100, "top": 80, "right": 120, "bottom": 130}
    return row


def replay(tmp_path, capsys, rows, *, expected=2):
    trace = tmp_path / "trace.jsonl"
    trace.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def forbidden():
        pytest.fail("基地回放尝试初始化 Windows 窗口 API")

    assert cli.main(argv(trace), windows_factory=forbidden) == expected
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("name,status,code", [
    ("base-circuit", "completed", 0), ("early-retreat", "retreated", 2), ("guarded-return", "completed", 0),
])
def test_base_circuits_through_cli(name, status, code):
    command = [sys.executable, "-B", "-m", "dontstarve_ai", *argv(SCENARIOS / f"{name}.jsonl")]
    result = subprocess.run(command, cwd=ROOT, capture_output=True, encoding="utf-8")
    assert result.returncode == code, result.stderr
    report = json.loads(result.stdout)
    assert report["mode"] == "offline_synthetic" and report["status"] == status
    assert report["built_frame_id"] and report["return_frame_id"]
    assert bool(report["visited_frame_id"]) == (code == 0)
    plans = [row for row in report["events"] if row["event"] == "planned"]
    building = next(row for row in plans if row["kind"] == "build")
    assert building["target"]["left"] == 415
    assert building["intent"]["expected"] == {
        "stock.logs": "0", "stock.rocks": "0", "base.structure": "present", "nav.area": "home",
    }
    if name != "base-circuit":
        assert any(row["event"] == "cancelled" and row["reason"] == "danger" for row in report["events"])
        escape = next(row for row in plans if row["kind"] == "retreat")
        assert "safe" in escape["intent"]["preconditions"].values()


def test_placing_requires_correlated_structure_and_inventory(tmp_path, capsys):
    report = replay(tmp_path, capsys, [
        build_site(0),
        visual(1, stock=["logs-2", "rocks-12", "empty", "empty"], extra={"base.structure": "present"}),
        {"event": "tick", "monotonic": 1.25},
    ])
    assert report["built_frame_id"] is None
    assert report["reason"] == "target_or_route_changed"


def test_no_safe_exit_rejects_open_but_unverified_path(tmp_path, capsys):
    report = replay(tmp_path, capsys, [
        visual(0, area="grove", extra={"risk.level": "near", "nav.west": "open",
                                       "escape.west": "unsafe", "escape.north": "safe"}),
    ])
    assert report["status"] == "stopped" and report["reason"] == "no_safe_exit"
    assert all(row["event"] != "planned" for row in report["events"])


def test_safety_rechecked_if_previously_safe_exit_disappears(tmp_path, capsys):
    report = replay(tmp_path, capsys, [
        visual(0, area="grove", extra={"risk.level": "near", "nav.west": "open", "escape.west": "safe"}),
        visual(1, area="grove", extra={"risk.level": "near", "nav.west": "open", "escape.west": "unsafe"}),
        visual(2, extra={"base.structure": "present"}),
    ])
    assert report["reason"] == "no_safe_exit"
    assert any(row.get("reason") == "exit_no_longer_safe" for row in report["events"])
    assert all(row["event"] != "action.confirmed" for row in report["events"])


def test_base_return_needs_fresh_structure_marker(tmp_path, capsys):
    report = replay(tmp_path, capsys, [
        build_site(0),
        visual(1, extra={"base.structure": "present", "nav.east": "open"}),
        visual(2, area="grove", extra={"nav.north": "open"}),
        visual(3, area="ridge", extra={"nav.south": "open"}),
        visual(4, area="grove", extra={"nav.west": "open"}),
        visual(5, extra={"base.structure": None}),
    ])
    assert report["built_frame_id"] == "frame-1"
    assert report["visited_frame_id"] == "frame-3"
    assert report["status"] == "waiting" and report["reason"] == "base_marker_unverified"
    assert report["return_frame_id"] is None


def test_unknown_risk_discards_in_flight_build_and_delayed_replan(tmp_path, capsys):
    report = replay(tmp_path, capsys, [
        build_site(0), visual(1, captured=0.2, extra={"risk.level": None}),
        {**build_site(2), "observed_at": 0.24},
    ])
    assert report["reason"] == "risk_or_area_unknown"
    assert len([row for row in report["events"] if row["event"] == "planned"]) == 1
    assert report["built_frame_id"] is None


def test_safe_route_does_not_return_to_same_area_to_use_blocked_exit():
    areas = {"start": {"east": "loop", "west": "way"}, "loop": {"west": "start"},
             "way": {"south": "home"}, "home": {"north": "way"}}
    sample = Sample("position", 0, {"nav.area": "start", "nav.east": "open", "nav.west": "open",
                                   "escape.east": "safe", "escape.west": "safe"})
    assert step_toward(areas, sample, "home", safe=True) == ("west", "way")
    sample.fields["escape.west"] = "unsafe"
    assert step_toward(areas, sample, "home", safe=True) is None


def test_vision_failure_terminates_and_clears_inventory(tmp_path, capsys):
    result = replay(tmp_path, capsys, [
        build_site(0), {"event": "vision", "result": "capture_unavailable", "monotonic": 0.1},
        visual(1, extra={"base.structure": "present"}),
    ])
    assert result["inventory"] is None
    assert (result["status"], result["reason"]) == ("stopped", "safety_stop")
    assert result["built_frame_id"] is None
