"""用模拟窗口和时钟验证回执检查与下一次请求的先后关系。"""

import json
import os
import tkinter as tk
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dontstarve_ai import rehearsal
from dontstarve_ai.receipt import Receipt
from dontstarve_ai.windows import Identity


@pytest.mark.parametrize("case", ["success", "bystander", "missing_up", "unreleased", "mismatched_ack"])
def test_next_request_requires_complete_verified_sample(monkeypatch, tmp_path, case):
    monkeypatch.chdir(tmp_path)
    now = [0.0]
    monkeypatch.setattr(rehearsal, "monotonic", lambda: now[0])
    root, side, target_canvas, side_canvas = (Mock() for _ in range(4))
    for index, widget in enumerate((root, side, target_canvas, side_canvas), 1):
        widget.winfo_id.return_value = index
    root.focus_get.return_value = target_canvas
    monkeypatch.setattr(tk, "Tk", lambda: root)
    monkeypatch.setattr(tk, "Toplevel", lambda parent: side)
    monkeypatch.setattr(tk, "Canvas", lambda parent, **kw: target_canvas if parent is root else side_canvas)
    timers = []
    root.after.side_effect = lambda ms, callback: timers.append((now[0] + ms / 1000, callback))

    def loop():
        while not root.quit.called:
            timers.sort(key=lambda item: item[0])
            now[0], callback = timers.pop(0)
            callback()

    root.mainloop.side_effect = loop
    windows = Mock()
    windows.root.side_effect = lambda handle, flag: handle + 10
    windows.identity.side_effect = lambda h: Identity(h, os.getpid(), 1, "python.exe", 9)
    windows.visible.return_value = True
    windows.iconic.return_value = False
    windows.keyboard_target.return_value = True
    windows.keyboard_focus.return_value = 1
    windows.foreground.return_value = 11
    windows.is_pressed.return_value = case == "unreleased"
    monkeypatch.setattr(rehearsal, "WinWindows", lambda: windows)
    monkeypatch.setattr(rehearsal, "MSSCapture", Mock)
    capture = SimpleNamespace(status="live", sample=lambda: SimpleNamespace(snapshot=1))
    monkeypatch.setattr(rehearsal, "Capture", lambda *args: capture)
    observer = Mock(error=None, probed={1, 2, 3, 4, 11, 12})

    def listen(user, handles, *, click, accept):
        observer.record = accept
        return observer

    monkeypatch.setattr("dontstarve_ai.receipt.QueueReceipts", listen)
    monkeypatch.setattr("dontstarve_ai.receipt.WindowReceipts", listen)
    replies = [("ready", None)]
    requests = []

    def update(frame, request, *, verified=None):
        if request is None:
            return
        assert verified == (requests[-1] if requests else None)
        requests.append(request.id)
        replies.append(("sent", "wrong" if case == "mismatched_ack" else request.id))
        observer.record("window", 3, Receipt("down", 0x201, x=120, y=90), True)
        if case != "missing_up":
            observer.record("window", 3, Receipt("up", 0x202, x=120, y=90), True)
        if case == "bystander":
            observer.record("queue", 4, Receipt("down", 0x201, x=120, y=90), True)

    sender = Mock()
    sender.worker.exitcode = 0
    sender.responses.side_effect = lambda: [replies.pop(0)] if replies else []
    sender.update.side_effect = update
    monkeypatch.setattr(rehearsal, "InputTest", lambda *args, **kw: sender)
    assert rehearsal.run_rehearsal(True, samples=14) == int(case != "success")
    assert len(requests) == (14 if case == "success" else 1)
    report = json.loads(next(tmp_path.rglob("input-report.json")).read_text(encoding="utf-8"))
    assert report["metrics"]["input_received_p95_ms"]["samples"] == (14 if case == "success" else 0)
