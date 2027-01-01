"""以替身驱动游戏验收入口。任何真实窗口或系统发送调用都会使测试失败。"""

import json
from functools import partial
from types import SimpleNamespace

import pytest

from dontstarve_ai import __main__ as cli, worker
from dontstarve_ai.capture import Capture
from dontstarve_ai.windows import Candidate, Geometry, Identity, Rect, WindowUnavailable


@pytest.mark.parametrize("args", [["--hold", "A"], ["--hold", "A", "--hold-ms", "501"],
                                 ["--hold", "A", "--hold-ms", "0"], ["--tap", "A", "--hold-ms", "1"],
                                 ["--hold", "A", "--hold-ms", "200", "--click", "1", "2"]])
def test_cli_rejects_invalid_hold_before_binding(args):
    with pytest.raises(SystemExit) as error:
        cli.parse_args(["input-test", "--hwnd", "16", *args])
    assert error.value.code == 2


@pytest.mark.parametrize("case", ["tap", "click", "hold", "focus_loss", "stop", "stuck", "decline",
                                  "game_locked", "game_click"])
def test_game_cli_single_request_and_fresh_evidence(monkeypatch, tmp_path, case):
    monkeypatch.chdir(tmp_path)
    now = [0.0]
    clock = lambda: now[0]
    monkeypatch.setattr(cli, "monotonic", clock)
    monkeypatch.setattr(cli, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(cli, "Capture", partial(Capture, clock=clock))
    monkeypatch.setattr(cli, "MSSCapture", lambda: SimpleNamespace(grab=lambda _: bytes(120 * 90 * 3),
                                                                  close=lambda: None))
    identity = Identity(16, 77, 11, "dontstarve_steam.exe" if case.startswith("game_") else "python.exe", 5)
    requests = []
    replies = [("ready", None)]
    heartbeats = []

    def geometry(hwnd):
        if case == "focus_loss" and requests:
            raise WindowUnavailable("foreground_lost")
        return Geometry(Rect(10, 10, 130, 100), 96)

    def update(frame, request):
        if request is not None:
            requests.append(request)
            if request.action == "hold":
                replies.append(("holding", request.id))
            else:
                replies.append(("sent", request.id))
        else:
            heartbeats.append(frame.id)
            if case == "stop":
                replies.append(("stopped", "emergency_stop"))
            elif clock() >= requests[0].created + 0.2:
                replies.append(("sent", requests[0].id))

    def responses():
        messages = replies.copy()
        replies.clear()
        return messages

    def sender(target, approval, journal, *, game_hold):
        assert target == identity and game_hold == (approval.action == "hold")
        return SimpleNamespace(worker=SimpleNamespace(exitcode=None), responses=responses,
                               update=update, close=lambda: None)

    windows = SimpleNamespace(candidates=lambda: [Candidate(identity, "替身")], identity=lambda _: identity,
                              visible_geometry=geometry, is_pressed=lambda _: case == "stuck")
    monkeypatch.setattr(worker, "InputTest", sender)
    monkeypatch.setattr("builtins.input", lambda _: "NO" if case == "decline" else "ENABLE")
    args = {"tap": ["--tap", "A"], "click": ["--click", "40", "50"]}.get(case, ["--hold", "D", "--hold-ms", "200"])
    if case == "game_click":
        args = ["--click", "40", "50"]
    passed = case in {"tap", "hold", "click"}
    assert cli.main(["input-test", "--hwnd", "16", *args], windows_factory=lambda: windows) == int(not passed)
    if case in {"decline", "game_locked", "game_click"}:
        assert not requests and not (tmp_path / "runs").exists()
        return
    assert len(requests) == 1
    directory, = (tmp_path / "runs").iterdir()
    rows = [json.loads(s) for s in (directory / "input-test.jsonl").read_text(encoding="utf-8").splitlines()]
    if case == "hold":
        assert len(heartbeats) >= 3 and requests[0].hold_ms == 200
    if passed:
        assert rows[-1]["result"] == "awaiting_review"
        assert rows[-1]["frame_started"] >= requests[0].created + 0.5
        assert rows[-1]["before"] != rows[-1]["after"]
        assert len(list(directory.glob("*.png"))) == 2
    else:
        assert all(row["result"] != "awaiting_review" for row in rows)
