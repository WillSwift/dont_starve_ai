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


@pytest.mark.parametrize("exitcode,receipt,expected", [
    (0, ("move", 65), True), (0, ("old", 65), False), (0, ("move", 68), False),
    (0, None, False), (None, ("move", 65), False), (73, ("move", 65), False),
])
def test_release_requires_matching_receipt_and_clean_exit(exitcode, receipt, expected):
    from multiprocessing import Pipe

    client = object.__new__(worker.InputTest)
    client.connection = FakePipe()
    client.worker = SimpleNamespace(join=lambda timeout: None, exitcode=exitcode)
    client.release_reader, writer = Pipe(duplex=False)
    with writer:
        if receipt is not None:
            writer.send(receipt)
    assert client.close(pending=SimpleNamespace(id="move", key=65)) is expected
    assert client.connection.closed and client.release_reader.closed


@pytest.mark.parametrize("case", ["unavailable", "stop", "parent_closed"])
def test_worker_closes_without_sending_an_event(case, monkeypatch, tmp_path):
    identity = Identity(4, 5, 6, "python.exe", 7)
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
    worker._run(pipe, identity, Approval("tap", 2.0, key=65), tmp_path, "test", rehearsal_pid=5)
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


@pytest.mark.parametrize("key,ms,game", [(None, 200, True), (65, 501, True), (65, 0, True),
                                        (65, -10, True), (65, 0.1, True), (66, 100, True),
                                        (65, 200, False)])
def test_invalid_held_request_stops_before_backend(tmp_path, key, ms, game):
    identity = Identity(4, 5, 6, "dontstarve_steam.exe" if game else "python.exe", 7)
    pipe = FakePipe()
    worker._run(pipe, identity, Approval("hold", 2, key=key, hold_ms=ms), tmp_path, "test", game_hold=True)
    assert pipe.messages == [("failed", "invalid_hold_scope")] and pipe.closed


@pytest.mark.parametrize("approval", [Approval("tap", 12, key=65), Approval("hold", 12, key=68, hold_ms=200)])
def test_game_locked_before_loading_input_backend(approval, tmp_path):
    identity = Identity(4, 5, 6, "dontstarve_steam.exe", 7)
    pipe = FakePipe()
    worker._run(pipe, identity, approval, tmp_path, "test", game_hold=approval.action == "hold")
    assert pipe.messages == [("failed", "survival_pause_unverified")] and pipe.closed
