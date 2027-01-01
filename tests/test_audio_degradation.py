"""端点故障后检查只读观察循环的后续帧、诊断和静默降级。"""

import json
from functools import partial
from types import SimpleNamespace

import pytest

from dontstarve_ai import __main__ as cli, audio, diagnostics
from dontstarve_ai.capture import Capture
from dontstarve_ai.windows import Candidate, Geometry, Identity, Rect


@pytest.mark.parametrize("cause", ["inactive", "audio_health_timeout", "permission_lost", "format_changed"])
def test_video_survives_stream_loss(tmp_path, monkeypatch, cause):
    now = [0.0]
    clock = lambda: now[0]
    identity = Identity(16, 20, 1, "dontstarve_steam.exe", 30)
    rect = Rect(0, 0, 1280, 720)
    windows = SimpleNamespace(candidates=lambda: [Candidate(identity, "受控替身")],
                              identity=lambda _: identity, visible_geometry=lambda _: Geometry(rect, 96))
    device = audio.Endpoint(10, "mix", 48000, 2)
    buffer = audio.AudioBuffer(device, clock=clock)
    buffer.accept(bytes(64), 16)
    actions = []
    sampled = []

    def grab(area):
        sampled.append(clock())
        return bytes(area.width * area.height * 3)

    def read():
        actions.append("read")
        if actions.count("read") == 1:
            return buffer.drain()
        raise OSError(cause)

    def open_device(index):
        actions.append(index)
        return device

    monitor = SimpleNamespace(buffer=buffer, open=open_device, read=read, failure=cause,
                              close=lambda: actions.append("close") or True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(audio, "AudioMonitor", lambda: monitor)
    monkeypatch.setattr(cli, "monotonic", clock)
    monkeypatch.setattr(cli, "sleep", lambda seconds: now.__setitem__(0, now[0]+seconds))
    monkeypatch.setattr(cli, "Capture", partial(Capture, clock=clock))
    monkeypatch.setattr(cli, "Benchmark", partial(diagnostics.Benchmark, clock=clock))
    monkeypatch.setattr(cli, "MSSCapture", lambda: SimpleNamespace(grab=grab, close=lambda: None))
    monkeypatch.setattr(cli, "WorkingSet", lambda: lambda: 100)
    assert cli.main(["observe", "--hwnd", "16", "--delay", "0", "--seconds", "1",
                     "--audio-device", "10"], windows_factory=lambda: windows) == 0
    assert actions == [10, "read", "read", "close"]
    directory, = (tmp_path / "runs").iterdir()
    rows = [json.loads(line) for line in (directory / "observe.jsonl").read_text(encoding="utf-8").splitlines()]
    failure, = [row for row in rows if row["result"] == "interrupted"]
    assert failure["reason"] == cause and failure["requires_reselection"] and not failure["game_attributed"]
    report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    assert report["context"]["audio_failed"] and report["context"]["audio_blocks"] == 1
    assert report["context"]["audio_discontinuities"] == 1 and report["context"]["completed"]
    assert not report["context"]["acceptance_eligible"] and len(sampled) == report["valid_frames"] == 8
    assert sampled[-1] > 0.85 and all("input" not in row["event"] for row in rows)
    assert {p.name for p in directory.iterdir()} == {"report.json", "observe.jsonl"}


def test_disabled_endpoint_even_if_audio_driver_remains_active():
    endpoint = audio.Endpoint(10, "mix", 48000, 2)
    history = []
    def check():
        history.append("check")
        if len(history) > 1:
            raise RuntimeError("audio_endpoint_unavailable_state_2")

    stream = SimpleNamespace(buffer=audio.AudioBuffer(endpoint), open=lambda _: endpoint,
                             check=lambda: None, close=lambda: history.append("stream_closed"))
    state = SimpleNamespace(check=check, close=lambda: history.append("monitor_closed"))
    sound = audio.AudioMonitor(lambda: stream, state_factory=lambda name: state)
    assert sound.open(10) == endpoint
    assert sound.closed.wait(2)
    with pytest.raises(RuntimeError, match="unavailable_state_2"):
        sound.read()
    assert history == ["check", "check", "stream_closed", "monitor_closed"]
