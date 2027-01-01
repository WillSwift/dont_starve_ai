import json
from threading import Event
from types import SimpleNamespace

import pytest

from dontstarve_ai.audio import AudioBuffer, AudioMonitor, Endpoint, Loopback
from dontstarve_ai.diagnostics import Benchmark, Journal, write_input_report


def test_journal_correlates_records(tmp_path):
    journal = Journal(tmp_path, run_id="demo")
    journal("input_result", "rejected", request_id="one", reason="not_foreground")
    journal("screenshot", "saved", frame_id="frame-1")
    rows = [json.loads(line) for line in journal.path.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["run_id"] == rows[1]["run_id"] == "demo"
    assert rows[0]["reason"] == "not_foreground"
    assert rows[1]["frame_id"] == "frame-1"
    assert rows[0]["monotonic"] <= rows[1]["monotonic"]
    journal.path = tmp_path
    with pytest.raises(OSError):
        journal("run", "finished")


def test_benchmark_metrics():
    times = iter([1.0, 3.0])
    cpu = iter([0.4, 1.4])
    bench = Benchmark(lambda: next(times), lambda: next(cpu), lambda: 4)
    bench.frame(SimpleNamespace(started=0.0, published=0.04))
    bench.frame(SimpleNamespace(started=1.0, published=1.06))
    bench.frame(None)
    bench.working(60 * 2**20, 10 * 2**20)
    report = bench.report()
    assert report["invalid_frames"] == 1
    metrics = report["metrics"]
    assert metrics["fps"]["actual"] == 1
    assert metrics["capture_p95_ms"]["actual"] == pytest.approx(60)
    assert metrics["cpu_percent"]["actual"] == pytest.approx(12.5)
    assert metrics["peak_working_mib"]["actual"] == 70
    assert metrics["stop_p95_ms"]["result"] == "未测"


def test_input_report_distinguishes_submission_and_receipt(tmp_path):
    journal = Journal(tmp_path, run_id="one")
    source = Journal(tmp_path, run_id="one", mode="input-test")
    source("input_result", "os_inserted", request_id="action", submit_latency_ms=18)
    source("emergency_stop", "blocked", stop_latency_ms=4)
    write_input_report(journal)
    report = json.loads((tmp_path / "input-report.json").read_text(encoding="utf-8"))
    assert report["metrics"]["input_submit_p95_ms"]["actual"] == 18
    assert report["metrics"]["input_received_p95_ms"]["result"] == "未测"
    assert report["metrics"]["stop_p95_ms"]["actual"] == 4


def test_input_report_excludes_failed_and_ime_receipts(tmp_path):
    journal = Journal(tmp_path, run_id="one", mode="input-test")
    for request, result, phases in [("ime", "failed", ["ime_down", "up"]),
                                    ("partial", "failed", ["up"]),
                                    ("full", "passed", ["down", "up"])]:
        for phase in phases:
            journal("target_input", "received", request_id=request, layer="window", tag_matches=True,
                    phase=phase, receive_latency_ms=20 if phase == "up" else 10)
        journal("rehearsal", result, request_id=request, target_phases=phases)
    write_input_report(journal)
    report = json.loads((tmp_path / "input-report.json").read_text(encoding="utf-8"))
    metric = report["metrics"]["input_received_p95_ms"]
    assert metric["samples"] == 1 and metric["actual"] == 20


def test_audio_overflow_silence_and_malformed_block():
    buffer = AudioBuffer(Endpoint(0, "mix", 10, 1), seconds=1, clock=lambda: 8.0)
    buffer.accept(bytes(12), 6)
    buffer.accept(b"\x01\x00" * 6, 6)
    buffer.accept(b"\x00", 1)
    blocks = buffer.drain()
    assert len(blocks) == 1 and blocks[0].sequence == 2
    assert blocks[0].source == "endpoint_mix" and not blocks[0].game_attributed
    assert not blocks[0].silent and blocks[0].discontinuous
    assert buffer.counters()[0] == 2
    buffer.accept(bytes(8), 4)
    assert buffer.drain()[0].silent
    assert buffer.drain() == []


@pytest.mark.parametrize("cause", ["inactive", "format_changed"])
def test_audio_failure_releases_stream_and_device(cause):
    device = {"index": 1, "name": "mix", "defaultSampleRate": 48000,
              "maxInputChannels": 2, "isLoopbackDevice": True}
    calls = []
    stream = SimpleNamespace(
        is_active=lambda: cause != "inactive", close=lambda: calls.append("close"),
    )
    api = SimpleNamespace(
        get_loopback_device_info_generator=lambda: [device],
        get_device_info_by_index=lambda _: dict(device, defaultSampleRate=44100),
        open=lambda **kw: stream, terminate=lambda: calls.append("terminate"),
    )
    backend = Loopback(SimpleNamespace(PyAudio=lambda: api, paInt16=8))
    backend.open(1)
    with pytest.raises(RuntimeError, match=cause):
        backend.read()
    backend.close()
    assert calls == ["close", "terminate"]


@pytest.mark.parametrize("blocking", [True, False])
def test_monitor_discards_old_data_and_releases_without_waiting_for_driver(blocking):
    entered, resume = Event(), Event()
    endpoint = Endpoint(10, "mix", 48000, 2)
    buffer = AudioBuffer(endpoint)
    buffer.accept(bytes(64), 16)
    calls = []

    def check():
        entered.set()
        if blocking:
            resume.wait(3)
        raise OSError("endpoint_lost")

    device = SimpleNamespace(open=lambda i: calls.append(i), buffer=buffer, check=check,
                             close=lambda: calls.append("closed"))
    now = [1.0]
    monitor = AudioMonitor(lambda: device, clock=lambda: now[0])
    try:
        assert monitor.open(10) == endpoint
        assert entered.wait(1)
        if blocking:
            now[0] += 0.51
        else:
            assert monitor.closed.wait(1)
        with pytest.raises(RuntimeError, match="timeout" if blocking else "endpoint_lost"):
            monitor.read()
        assert buffer.drain() == []
        with pytest.raises(RuntimeError, match="audio_not_open"):
            monitor.read()
        with pytest.raises(RuntimeError, match="already_used"):
            monitor.open(10)
    finally:
        resume.set()
        assert monitor.closed.wait(1)
        monitor.close()
    assert calls == [10, "closed"]
