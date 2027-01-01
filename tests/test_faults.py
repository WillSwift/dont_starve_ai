from types import SimpleNamespace

import pytest

from dontstarve_ai import faults, rehearsal
from dontstarve_ai.worker import receive_observation


@pytest.mark.parametrize("scenario", ["cleanup-key", "cleanup-mouse"])
def test_cleanup_needs_exact_separate_confirmation(monkeypatch, scenario):
    monkeypatch.setattr("builtins.input", lambda prompt: "ENABLE 10")
    monkeypatch.setattr(rehearsal, "run_rehearsal", lambda *a, **kw: pytest.fail("授权越界"))
    assert rehearsal.main(["--fault", scenario]) == 1


def test_missing_or_failed_trial_and_slow_p95_cannot_pass():
    records = [{"result": "passed", "latency_ms": 1.0} for _ in range(20)]
    assert faults.summarize("hotkey", records, 20)["result"] == "passed"
    assert faults.summarize("hotkey", records[:-1], 20)["result"] == "failed"
    records[0]["result"] = "failed"
    assert faults.summarize("focus", records, 20)["result"] == "failed"
    records[0]["result"] = "passed"
    records[0]["latency_ms"] = records[1]["latency_ms"] = 101
    assert faults.summarize("hotkey", records, 20)["result"] == "failed"


def test_heartbeat_summary_rechecks_each_deadline_even_if_original_record_passed():
    records = [{"result": "passed", "heartbeat_age_ms": 475} for _ in range(20)]
    assert faults.summarize("heartbeat", records, 20)["result"] == "passed"
    records[-1]["heartbeat_age_ms"] = 500.06
    summary = faults.summarize("heartbeat", records, 20)
    assert summary["result"] == "failed" and summary["failed"] == 1


@pytest.mark.parametrize("error", [EOFError(), BrokenPipeError(), OSError()])
def test_requester_disconnect_locks_before_return(error):
    error.winerror = 109
    def recv():
        raise error
    reasons = []
    assert receive_observation(SimpleNamespace(recv=recv), SimpleNamespace(stop=reasons.append)) is None
    assert reasons == ["parent_exited"]
