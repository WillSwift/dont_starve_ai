import json
import subprocess
import sys
from pathlib import Path

import pytest

from dontstarve_ai import __main__ as cli


ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ROOT / "scenarios" / "v0.4"


def task_report(number):
    args = [sys.executable, "-B", "-m", "dontstarve_ai", "task-replay", "--catalog",
            str(SCENARIOS / "catalog.json"), "--trace", str(SCENARIOS / f"opening-{number}.jsonl"),
            "--recipe", "craft_axe", "--slots", "3"]
    return json.loads(subprocess.run(args, cwd=ROOT, check=True, capture_output=True, encoding="utf-8").stdout)


def export(report, tmp_path, action=3, extra=None):
    source = tmp_path / "report.json"
    source.write_text(json.dumps(report), encoding="utf-8")
    proof = tmp_path / "proof"
    argv = ["action-proof", "--report", str(source), "--action-id", str(action), "--output", str(proof)]
    return [*argv, *(extra or [])], proof


def test_exported_task_action_confirms_in_standalone_v03_cli(tmp_path):
    report = task_report(1)
    options, proof = export(report, tmp_path)
    command = [sys.executable, "-B", "-m", "dontstarve_ai"]
    subprocess.run(command + options, cwd=ROOT, check=True, capture_output=True)
    run = subprocess.run(command + ["action-replay", "--intent", str(proof / "intent.json"),
                                    "--trace", str(proof / "trace.jsonl")],
                         cwd=ROOT, check=True, capture_output=True, encoding="utf-8")
    result = json.loads(run.stdout)
    assert result["status"] == "confirmed"
    baseline, effect = result["events"]
    assert baseline["frame_id"] == "frame-3" and effect["frame_id"] == "frame-4"
    assert effect["observed_effect"] == {"stock.twigs": "0", "stock.flint": "0", "stock.axe": "1"}


@pytest.mark.parametrize("problem,expected", [
    ("missing_evidence", "缺少实际基准或确认标签"),
    ("changed_label", "无法独立确认"),
    ("same_frame", "无法独立确认"),
    ("late_frame", "无法独立确认"),
])
def test_export_cannot_fill_missing_or_invalid_confirmation(tmp_path, capsys, problem, expected):
    report = task_report(1)
    confirmed = next(row for row in report["events"] if row["event"] == "action.confirmed" and row["action_id"] == 3)
    if problem == "missing_evidence":
        del confirmed["observed_effect"]
    elif problem == "changed_label":
        confirmed["observed_effect"]["stock.axe"] = "0"
    elif problem == "same_frame":
        confirmed["frame_id"] = "frame-3"
    else:
        confirmed["monotonic"] += 4
    options, proof = export(report, tmp_path)
    assert cli.main(options) == 1
    assert expected in capsys.readouterr().err
    assert not proof.exists()


def test_failed_action_has_no_exportable_proof(tmp_path, capsys):
    options, proof = export(task_report(3), tmp_path, action=1)
    assert cli.main(options) == 1
    assert "完整的单次确认记录" in capsys.readouterr().err
    assert not proof.exists()


def test_nested_report_selector_and_no_overwrite(tmp_path):
    report = {"mode": "offline_synthetic", "retreats": [task_report(1)]}
    options, proof = export(report, tmp_path, extra=["--section", "retreat.1"])
    assert cli.main(options) == 0
    original = (proof / "trace.jsonl").read_bytes()
    assert cli.main(options) == 1
    assert (proof / "trace.jsonl").read_bytes() == original
