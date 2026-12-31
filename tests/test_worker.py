from types import SimpleNamespace

import pytest

from dontstarve_ai import win_input, worker
from dontstarve_ai.control import Approval
from dontstarve_ai.windows import Identity


class FakePipe:
    def __init__(self):
        self.messages = []
        self.closed = False

    def send(self, message):
        self.messages.append(message)

    def poll(self, timeout):
        return True

    def recv(self):
        raise EOFError

    def close(self):
        self.closed = True


@pytest.mark.parametrize("case", ["unavailable", "stop", "parent_closed"])
def test_worker_closes_without_sending_an_event(case, monkeypatch, tmp_path):
    identity = Identity(4, 5, 6, r"C:\Steam\dontstarve_steam.exe", 7)
    hotkey = SimpleNamespace(
        ready=case != "unavailable",
        poll=lambda: case == "stop",
        received=1.0 if case == "stop" else None,
        close=lambda: None,
    )
    monkeypatch.setattr(worker, "WinWindows", lambda: SimpleNamespace(user=None, identity=lambda _: identity))
    monkeypatch.setattr(worker, "StopHotkey", lambda _: hotkey)
    monkeypatch.setattr(worker, "monotonic", lambda: 1.0)
    monkeypatch.setattr(win_input, "WinInput", lambda _: object())
    pipe = FakePipe()
    worker._run(pipe, identity, Approval("tap", 2.0, key=65), tmp_path, "test")
    assert pipe.closed
    journal = (tmp_path / "input-test.jsonl").read_text(encoding="utf-8")
    if case == "unavailable":
        assert pipe.messages == [("failed", "hotkey_unavailable")]
    else:
        assert pipe.messages[0] == ("ready", None)
    expected = {"unavailable": "hotkey_unavailable", "stop": "emergency_stop", "parent_closed": "parent_exited"}
    assert expected[case] in journal
    assert "os_inserted" not in journal


def test_responses_retains_last_message_when_windows_pipe_closes():
    test = object.__new__(worker.InputTest)
    messages = iter([("sent", "one")])

    def poll():
        return True

    def read():
        try:
            return next(messages)
        except StopIteration:
            error = OSError("closed")
            error.winerror = 109
            raise error from None

    test.connection = SimpleNamespace(poll=poll, recv=read)
    assert test.responses() == [("sent", "one")]


@pytest.mark.parametrize("samples,rehearsal_pid", [(0, 5), (16, 5), (2, None), (2, 5)])
def test_batch_denied_outside_rehearsal_scope(tmp_path, samples, rehearsal_pid):
    identity = Identity(4, 5, 6, "dontstarve_steam.exe", 7)
    pipe = FakePipe()
    worker._run(pipe, identity, Approval("tap", 2, key=65), tmp_path, "test",
                rehearsal_pid=rehearsal_pid, samples=samples)
    assert pipe.messages == [("failed", "invalid_sample_scope")]
