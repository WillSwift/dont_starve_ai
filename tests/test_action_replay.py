import json
import subprocess
import sys
from pathlib import Path

import pytest

from dontstarve_ai import __main__ as cli


def visual(at, frame, pocket, *, phase="day", started=None, reason="matched"):
    return {
        "monotonic": at, "frame_id": frame, "event": "vision", "result": "observed",
        "observed_at": at if started is None else started, "source": "capture",
        "fields": {
            "hud.phase": {"value": phase, "reason": "matched"},
            "inventory.01": {"value": pocket, "reason": reason},
        },
    }


def elapsed(at):
    return {"event": "tick", "monotonic": at}


def paths(tmp_path, events, **settings):
    job = {
        "version": 1, "intent": "collect_twigs",
        "preconditions": {"hud.phase": "day", "inventory.01": "empty"},
        "expected": {"inventory.01": "twigs"}, "timeout_seconds": 1, "max_retries": 1,
        **settings,
    }
    intent = tmp_path / "intent.json"
    intent.write_text(json.dumps(job), encoding="utf-8")
    trace = tmp_path / "observe.jsonl"
    trace.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")
    return ["action-replay", "--intent", str(intent), "--trace", str(trace)]


def test_module_cli_retries_then_confirms_from_newer_visual_state(tmp_path):
    events = [
        visual(0.25, "baseline", "empty"), elapsed(1.25),
        visual(1.5, "retry-baseline", "empty"),
        visual(1.75, "effect", "twigs"), elapsed(4),
    ]
    project = Path(cli.__file__).resolve().parents[1]
    args = paths(tmp_path, events)
    result = subprocess.run(
        [sys.executable, "-B", "-m", "dontstarve_ai", *args],
        cwd=project, check=True, capture_output=True, encoding="utf-8",
    )
    output = json.loads(result.stdout)
    assert output["mode"] == "offline_replay" and output["status"] == "confirmed"
    assert output["attempts"] == 2
    intent, timeout, retry, confirmation = output["events"]
    assert [row["event"] for row in output["events"]] == ["intent", "timeout", "retry", "confirmed"]
    assert (intent["frame_id"], intent["deadline"], timeout["monotonic"]) == ("baseline", 1.25, 1.25)
    assert retry["baseline"]["inventory.01"] == "empty"
    assert (confirmation["frame_id"], confirmation["observed_at"]) == ("effect", 1.75)


def test_old_duplicate_unknown_and_stale_frames_cannot_confirm(tmp_path, capsys):
    events = [
        visual(1, "start", "empty", started=0.8),
        visual(1.125, "before-attempt", "twigs", started=0.95),
        visual(1.25, "start", "twigs"),
        visual(1.5, "conflict", "twigs", reason="conflicting"),
        visual(1.75, "stale", "twigs", started=1.1),
        elapsed(2),
    ]
    assert cli.main(paths(tmp_path, events, max_retries=0)) == 2
    output = json.loads(capsys.readouterr().out)
    assert [row["event"] for row in output["events"]] == ["intent", "timeout", "stopped"]
    assert output["reason"] == "retry_limit"


@pytest.mark.parametrize("events,reason", [
    ([visual(1.5, "late", "twigs")], "effect_seen_after_timeout"),
    ([visual(1.5, "invalid", "empty", phase="night")], "preconditions_changed"),
    ([elapsed(1.25), elapsed(2.5)], "retry_evidence_timeout"),
    ([{"monotonic": 0.75, "event": "vision", "result": "capture_unavailable"}], "visual_state_lost"),
])
def test_replay_stops_safely_without_issuing_another_intent(tmp_path, capsys, events, reason):
    assert cli.main(paths(tmp_path, [visual(0.25, "start", "empty"), *events])) == 2
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "stopped" and output["reason"] == reason
    assert output["attempts"] == 1


def test_replay_requires_complete_effect_and_accepts_it_at_deadline(tmp_path, capsys):
    before = visual(1, "before", "empty")
    before["fields"]["inventory.02"] = {"reason": "matched", "value": "empty"}
    partial = visual(1.5, "partial", "twigs")
    complete = visual(2, "complete", "twigs", started=1.875)
    complete["fields"]["inventory.02"] = {"reason": "matched", "value": "berries"}
    args = paths(tmp_path, [before, partial, complete],
                 expected={"inventory.01": "twigs", "inventory.02": "berries"})
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["events"][-1]["frame_id"] == "complete"


def test_selected_start_frame_and_incomplete_log(tmp_path, capsys):
    events = [visual(0, "earlier", "empty"), visual(0.125, "selected", "empty"), elapsed(0.25)]

    def forbidden():
        pytest.fail("离线动作回放尝试初始化 Windows 窗口 API")

    assert cli.main(
        [*paths(tmp_path, events), "--start-frame", "selected"], windows_factory=forbidden,
    ) == 2
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "awaiting_effect"
    assert output["reason"] == "trace_ended_awaiting_effect"
    assert output["events"][0]["frame_id"] == "selected"


@pytest.mark.parametrize("events,error", [
    ([visual(0.5, "frame", "empty"), elapsed(0.25)], "回放时间"),
    ([
        {**visual(0, "frame", "empty"), "run_id": "run-1"},
        {**visual(0.5, "next", "empty"), "run_id": "run-2"},
    ], "一次观察运行"),
])
def test_replay_rejects_inconsistent_logs(tmp_path, capsys, events, error):
    assert cli.main(paths(tmp_path, events)) == 1
    assert error in capsys.readouterr().err
