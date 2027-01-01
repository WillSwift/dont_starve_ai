import json
import subprocess
import sys
from pathlib import Path

import pytest

from dontstarve_ai import __main__ as cli


ROOT = Path(__file__).resolve().parents[1]
CASE_ROOT = ROOT / "scenarios" / "v0.6"


def generate(case, trace):
    subprocess.run([sys.executable, "-B", str(CASE_ROOT / "generate_expedition.py"), "--case", case,
                    "--output", str(trace)], cwd=ROOT, check=True, capture_output=True, encoding="utf-8")
    return [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]


def args(trace, survival=None):
    return ["expedition-replay", "--catalog", str(CASE_ROOT / "expedition-catalog.json"),
            "--base-policy", str(CASE_ROOT / "policy.json"),
            "--survival-policy", str(survival or CASE_ROOT / "expedition-survival.json"), "--trace", str(trace),
            "--slots", "4"]


def edit_trace(trace, rows):
    trace.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@pytest.mark.parametrize("case", ["routine", "retreat", "blocked_site"])
def test_ten_synthetic_nights_after_base_handoff(tmp_path, case):
    trace = tmp_path / "trace.jsonl"
    generate(case, trace)
    result = subprocess.run([sys.executable, "-B", "-m", "dontstarve_ai", *args(trace)],
                            cwd=ROOT, check=True, capture_output=True, encoding="utf-8")
    data = json.loads(result.stdout)
    assert (data["status"], data["reason"]) == ("completed", "base_and_ten_nights_confirmed")
    assert data["base"]["status"] == "completed"
    assert [row["day"] for row in data["survival"]["confirmed_nights"]] == list(range(1, 11))
    assert data["survival"]["confirmed_actions"]["eat"] == 10
    assert data["survival"]["confirmed_actions"]["equip_light"] == 10
    transitions = [row["event"] for row in data["transitions"]]
    assert transitions[0] == "base_to_survival" and transitions[-1] == "completed"
    if case == "retreat":
        assert transitions == ["base_to_survival", "survival_to_retreat", "retreat_to_survival", "completed"]
        assert data["retreats"][0]["reason"] == "confirmed_base_reached"
        assert data["retreats"][0]["return_frame_id"] == data["transitions"][2]["frame_id"]
        assert any(row.get("reason") == "danger" and row["event"] == "preempted" for row in data["survival"]["events"])
    else:
        assert data["retreats"] == []


def test_dark_and_danger_terminate_before_retreat_intent(tmp_path, capsys):
    path = tmp_path / "trace.jsonl"
    rows = generate("retreat", path)
    danger = next(row for row in rows if row["fields"]["risk.level"]["value"] == "near")
    danger["fields"]["world.light"]["value"] = "dark"
    edit_trace(path, rows)
    assert cli.main(args(path)) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["reason"] == "danger_without_visible_light"
    assert report["retreats"] == []


def test_missing_night_cannot_be_inferred_from_later_day(tmp_path, capsys):
    path = tmp_path / "trace.jsonl"
    rows = generate("routine", path)
    edit_trace(path, [row for row in rows if (
        row["fields"]["hud.day"]["value"], row["fields"]["hud.phase"]["value"]
    ) != ("7", "night")])
    assert cli.main(args(path)) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["reason"] == "phase_missing"
    assert [row["day"] for row in report["survival"]["confirmed_nights"]] == list(range(1, 7))


def test_dark_before_base_handoff_does_not_issue_escape(tmp_path, capsys):
    path = tmp_path / "trace.jsonl"
    rows = generate("routine", path)
    rows[2]["fields"]["risk.level"]["value"] = "near"
    rows[2]["fields"]["world.light"]["value"] = "dark"
    edit_trace(path, rows)
    assert cli.main(args(path)) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["reason"] == "danger_without_visible_light"
    assert all(row.get("kind") != "retreat" for row in report["base"]["events"])


def test_graphs_from_different_configs_are_rejected(tmp_path, capsys):
    path = tmp_path / "trace.jsonl"
    generate("routine", path)
    policy = json.loads((CASE_ROOT / "expedition-survival.json").read_text(encoding="utf-8"))
    policy["areas"]["home"] = {"north": "grove"}
    mismatch = tmp_path / "different-policy.json"
    mismatch.write_text(json.dumps(policy), encoding="utf-8")
    assert cli.main(args(path, mismatch)) == 1
    assert "区域图必须一致" in capsys.readouterr().err


def test_terminal_health_cancels_retreat_without_next_action(tmp_path, capsys):
    path = tmp_path / "trace.jsonl"
    rows = generate("retreat", path)
    danger = next(i for i, row in enumerate(rows) if row["fields"]["risk.level"]["value"] == "near")
    rows[danger + 1]["fields"]["hud.health"]["value"] = "0"
    edit_trace(path, rows)
    assert cli.main(args(path)) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["reason"] == "no_health"
    retreat = data["retreats"][0]
    assert retreat["status"] == "stopped" and retreat["return_frame_id"] is None
    assert sum(row["event"] == "planned" for row in retreat["events"]) == 1


def test_gap_during_base_prevents_later_expedition_handoff(tmp_path, capsys):
    path = tmp_path / "trace.jsonl"
    rows = generate("routine", path)
    for row in rows[1:]:
        row["monotonic"] += 3
        row["observed_at"] += 3
    edit_trace(path, rows)
    assert cli.main(args(path)) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["reason"] == "evidence_gap"
    assert not any(row["event"] == "base_to_survival" for row in report["transitions"])
