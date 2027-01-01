import json
import subprocess
import sys
from pathlib import Path

import pytest

from dontstarve_ai import __main__ as cli


ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ROOT / "scenarios" / "v0.5"


def argv(trace, policy=None):
    return ["survival-replay", "--catalog", str(SCENARIOS / "catalog.json"),
            "--policy", str(policy or SCENARIOS / "policy.json"), "--trace", str(trace), "--slots", "4"]


def visual(index, day=1, phase="day", *, hunger=50, health=100, light="lit", hand="empty", slots=None,
           area="meadow", exits=(), extra=None):
    inventory = slots if slots is not None else ("empty",) * 4
    raw = {
        "hud.day": str(day), "hud.phase": phase, "hud.hunger": str(hunger) if hunger is not None else None,
        "hud.health": str(health) if health is not None else None, "world.light": light, "hud.hand": hand,
        "nav.area": area, **{f"nav.{direction}": "open" for direction in exits},
        **{f"inventory.{i:02}": item for i, item in enumerate(inventory, 1)},
    }
    fields = {name: {"value": value, "reason": "matched", "confidence": 1} for name, value in raw.items()}
    fields.update(extra or {})
    return {"event": "vision", "result": "observed", "frame_id": f"frame-{index}",
            "monotonic": index / 4, "observed_at": index / 4, "fields": fields}


def test_torch_preview_requires_materials_recipe_and_button_in_one_frame():
    from dontstarve_ai.survival_policy import SurvivalPreview
    from dontstarve_ai.visual_state import GameState, Observation
    from dontstarve_ai.windows import Rect

    planner = SurvivalPreview(SCENARIOS / "catalog.json", SCENARIOS / "policy.json", 4)
    evidence = visual(1, hunger=132, slots=("cut_grass-2", "twigs-2", "empty", "empty"))
    fields = {key: Observation(key, **row) for key, row in evidence["fields"].items()}

    def evaluate():
        return planner.evaluate(GameState("one", 1, "png", "observed", fields))["action"]

    assert evaluate() is None
    fields["craft.craft_torch"] = Observation("craft.craft_torch", "available", "matched", 1)
    fields["ui.torch_build"] = Observation("ui.torch_build", None, "low_confidence")
    assert evaluate() is None
    fields["ui.torch_build"] = Observation("ui.torch_build", "visible", "matched", 1, Rect(3, 4, 9, 8))
    assert evaluate() == {"kind": "craft", "subject": "craft_torch",
                          "target": {"left": 3, "top": 4, "right": 9, "bottom": 8}}
    fields["inventory.01"] = Observation("inventory.01", "cut_grass-1", "matched", 1)
    fields["resource.grass"] = Observation("resource.grass", "present", "matched", 1, Rect(1, 1, 5, 5))
    assert evaluate() is None


def test_torch_diagnosis_with_spare_and_unknown_lighting():
    from dontstarve_ai.survival_policy import SurvivalPreview
    from dontstarve_ai.visual_state import GameState, Observation
    from dontstarve_ai.windows import Rect

    preview = SurvivalPreview(SCENARIOS / "catalog.json", SCENARIOS / "policy.json", 4)
    values = {"inventory.01": "torch-1", "inventory.02": "cut_grass-1", "inventory.03": "twigs-2",
              "inventory.04": "empty", "hud.hand": "empty", "hud.torch_percent": "95",
              "craft.craft_torch": "blocked", "ui.torch_build": None}

    def diagnose():
        fields = {k: Observation(k, v, "matched", 1, Rect(1, 1, 7, 7)) for k, v in values.items()}
        result = preview.evaluate(GameState("frame", 1, "png", "observed", fields))
        assert result["action"] is None
        return result["torch"]

    short = diagnose()
    assert short["status"] == "materials_missing" and short["hand_percent"] is None
    assert short["materials"] == {"cut_grass": 1, "twigs": 2}
    values["inventory.02"] = "cut_grass-2"
    assert diagnose()["status"] == "blocked"
    values["craft.craft_torch"] = "available"
    assert diagnose()["status"] == "unconfirmed"
    values["ui.torch_build"] = "visible"
    assert diagnose()["status"] == "available"
    values.update({"inventory.02": "empty", "inventory.03": "empty", "hud.hand": "torch",
                   "craft.craft_torch": None, "ui.torch_build": None})
    held = diagnose()
    assert held["status"] == "equipped" and held["hand_percent"] == "95"
    assert held["stored_torches"] == 1
    values["inventory.01"] = None
    assert diagnose()["status"] == "inventory_unknown"


def replay(tmp_path, capsys, events, *, expected=2):
    trace = tmp_path / "trace.jsonl"
    trace.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")

    def forbidden():
        pytest.fail("离线生存回放尝试初始化窗口 API")

    assert cli.main(argv(trace), windows_factory=forbidden) == expected
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("number,destination", [(1, "grove"), (2, "meadow"), (3, "ridge")])
def test_three_synthetic_nights_via_module_entrypoint(number, destination):
    args = [sys.executable, "-B", "-m", "dontstarve_ai", *argv(SCENARIOS / f"opening-{number}.jsonl")]
    run = subprocess.run(args, cwd=ROOT, capture_output=True, check=True, encoding="utf-8")
    report = json.loads(run.stdout)
    assert (report["mode"], report["status"], report["reason"]) == (
        "offline_synthetic", "completed", "three_nights_observed",
    )
    assert [row["day"] for row in report["confirmed_nights"]] == [1, 2, 3]
    assert all(row["light_frame_id"] != row["dawn_frame_id"] for row in report["confirmed_nights"])
    assert report["confirmed_actions"]["craft"] == report["confirmed_actions"]["equip_light"] == 3
    assert report["confirmed_actions"]["explore"] >= 1 and report["confirmed_actions"]["eat"] >= 2
    first = next(row for row in report["events"] if row["event"] == "planned")
    assert (first["kind"], first["subject"]) == ("explore", destination)


def test_duplicate_or_overdue_frame_does_not_advance_night(tmp_path, capsys):
    night = visual(2, phase="night")
    night["observed_at"] = 0.1
    night["monotonic"] = 0.9
    result = replay(tmp_path, capsys, [
        visual(0), visual(1, phase="dusk"), night, visual(4, day=2),
    ])
    assert result["status"] == "stopped" and result["reason"] == "phase_missing"
    assert result["confirmed_nights"] == []


def test_arrival_requires_observed_correct_adjacent_zone(tmp_path, capsys):
    initial = visual(0, hunger=29, exits=("north", "east"))
    different_area = visual(1, hunger=29, area="grove")
    result = replay(tmp_path, capsys, [initial, different_area, {"event": "tick", "monotonic": 1}])
    planned = [row for row in result["events"] if row["event"] == "planned"]
    assert [row["subject"] for row in planned] == ["ridge"]
    assert result["confirmed_actions"] == {}
    assert any(row["event"] == "action.timeout" for row in result["events"])


def test_eat_requires_both_consumption_and_hunger_increase(tmp_path, capsys):
    result = replay(tmp_path, capsys, [
        visual(0, hunger=34, slots=("berries-1", "empty", "empty", "empty")),
        visual(1, hunger=34, extra={"effect.hunger_risen": {"value": "yes", "reason": "matched"}}),
        {"event": "tick", "monotonic": 1},
    ])
    assert result["reason"] == "action_timeout"
    assert result["confirmed_actions"].get("eat") is None


def test_night_at_risk_preempts_exploration(tmp_path, capsys):
    held = ("torch-1", "empty", "empty", "empty")
    result = replay(tmp_path, capsys, [
        visual(0, hunger=30, slots=held, exits=("east",)),
        visual(1, phase="dusk", hunger=30, slots=held),
        visual(2, phase="night", hunger=30, slots=held, light="dark"),
        visual(3, phase="night", hunger=30, hand="torch"),
    ])
    kinds = [row["kind"] for row in result["events"] if row["event"] == "planned"]
    assert kinds == ["explore", "equip_light"]
    assert any(row["event"] == "preempted" for row in result["events"])
    assert result["confirmed_actions"] == {"equip_light": 1}


def test_darkness_without_equip_evidence_stops_before_motion(tmp_path, capsys):
    result = replay(tmp_path, capsys, [
        visual(0), visual(1, phase="dusk"), visual(2, phase="night", light="dark", exits=("east",)),
    ])
    assert not any(row["event"] == "planned" for row in result["events"])
    assert result["status"] == "stopped" and result["reason"] == "unsafe_darkness"


def test_unverified_light_does_not_count_night(tmp_path, capsys):
    result = replay(tmp_path, capsys, [visual(0), visual(1, phase="dusk"),
                                       visual(2, phase="night", light=None), visual(3, day=2)])
    assert not result["confirmed_nights"]
    assert result["reason"] == "night_unverified"


def test_unknown_dawn_vitals_does_not_advance_day(tmp_path, capsys):
    result = replay(tmp_path, capsys, [visual(0), visual(1, phase="dusk"), visual(2, phase="night"),
                                       visual(3, day=2, health=None)])
    assert not result["confirmed_nights"] and result["status"] == "waiting"


@pytest.mark.parametrize("event,reason", [
    ({"event": "safety", "result": "stopped", "reason": "emergency_stop", "monotonic": 0.25}, "safety_stop"),
    ({"event": "vision", "result": "capture_unavailable", "monotonic": 0.25}, "safety_stop"),
    (visual(1, health=0), "no_health"),
    (visual(1, hunger=0), "no_hunger"),
    ({"event": "tick", "monotonic": 181}, "run_timeout"),
])
def test_terminal_events_stop_without_planning_again(tmp_path, capsys, event, reason):
    result = replay(tmp_path, capsys, [visual(0, exits=("east",)), event, visual(800, exits=("north",))])
    assert result["status"] == "stopped" and result["reason"] == reason
    assert len([row for row in result["events"] if row["event"] == "planned"]) == 1


def test_policy_rejects_dangling_route(tmp_path, capsys):
    data = json.loads((SCENARIOS / "policy.json").read_text(encoding="utf-8"))
    data["areas"]["meadow"]["east"] = "unmapped"
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps(data), encoding="utf-8")
    assert cli.main(argv(SCENARIOS / "opening-1.jsonl", policy=policy)) == 1
    assert "目的地无效" in capsys.readouterr().err


def test_valid_later_phase_cannot_fill_gap_in_living_evidence(tmp_path, capsys):
    result = replay(tmp_path, capsys, [
        visual(0), visual(3, health=None), visual(7, phase="dusk"),
    ])
    assert result["status"] == "stopped" and result["reason"] == "evidence_gap"
    assert result["last_living_at"] == 0 and result["max_evidence_gap_seconds"] == 1.5
    assert result["confirmed_nights"] == []


def test_visible_food_preempts_nonurgent_crafting_in_lit_dusk(tmp_path, capsys):
    stocks = ("twigs-2", "cut_grass-2", "berries-1", "empty")
    result = replay(tmp_path, capsys, [
        visual(0, hunger=55, slots=stocks,
               extra={"craft.craft_torch": {"value": "available", "reason": "matched"}}),
        visual(1, phase="dusk", hunger=9, slots=stocks),
    ])
    assert [row["kind"] for row in result["events"] if row["event"] == "planned"] == ["craft", "eat"]
    assert any(row.get("reason") == "hunger_priority" for row in result["events"])


def test_darkness_has_priority_over_urgent_food(tmp_path, capsys):
    result = replay(tmp_path, capsys, [
        visual(0, slots=("torch-1", "berries-1", "empty", "empty")),
        visual(1, phase="dusk", light="dark", hunger=9, slots=("torch-1", "berries-1", "empty", "empty")),
    ])
    assert [row["kind"] for row in result["events"] if row["event"] == "planned"] == ["equip_light"]
