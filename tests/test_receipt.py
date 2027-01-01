import ctypes as c
import os
import threading
from types import SimpleNamespace

import pytest

from dontstarve_ai import rehearsal
from dontstarve_ai.receipt import RehearsalIme, decode_ime_down, decode_receipt, input_tag, rehearsal_passed
from dontstarve_ai.win_input import Input, WinInput
from dontstarve_ai.windows import Identity, WinWindows


@pytest.mark.parametrize("layer", ["queue", "window"])
def test_complete_pair_fails_if_bystander_receives_event_or_key_is_still_down(layer):
    down = decode_receipt(0x100, 65, 0, click=False)
    up = decode_receipt(0x101, 65, 0, click=False)
    events = [(1, "window", 1, down, True), (2, "window", 1, up, True)]
    assert rehearsal.check_receipts(False, events, {2}, True) == "target_receipt_check"
    assert rehearsal.check_receipts(False, events, {2}, False) == "release_not_confirmed"
    assert rehearsal.check_receipts(False, events[:1], {2}, True) == "target_receipt_mismatch"
    events.append((3, layer, 2, up, True))
    assert rehearsal.check_receipts(False, events, {2}, True) == "bystander_received_input"


def test_pressed_uses_high_bit_only():
    windows = object.__new__(WinWindows)
    windows.key_state = lambda key: -32768 if key == 65 else 1
    assert windows.is_pressed(65)
    assert not windows.is_pressed(1)


def test_bystander_probe_checks_both_layers_and_window_identity():
    target = Identity(1, os.getpid(), 11, "python.exe", 22)
    side = Identity(3, os.getpid(), 11, "python.exe", 22)
    windows = SimpleNamespace(identity=lambda hwnd: side, visible=lambda hwnd: True, iconic=lambda hwnd: False)
    handles = {1, 2, 3, 4}
    queue = SimpleNamespace(error=None, probed=handles.copy())
    receipts = SimpleNamespace(error=None, probed=handles.copy())

    def ready():
        return rehearsal.observer_ready(windows, target, side, handles, queue, receipts)

    assert ready()
    for layer in (queue, receipts):
        layer.probed.remove(4)
        assert not ready()
        layer.probed.add(4)
        layer.error = RuntimeError()
        assert not ready()
        layer.error = None
    windows.iconic = lambda hwnd: True
    assert not ready()
    windows.iconic = lambda hwnd: False
    windows.identity = lambda hwnd: target
    assert not ready()


@pytest.mark.parametrize("layer", ["queue", "window"])
def test_bystander_never_counts_as_target(layer):
    assert rehearsal.receipt_name(layer, True, "up", True) == "bystander_input"
    assert rehearsal.receipt_name(layer, False, "up", True) == "bystander_input_diagnostic"
    assert rehearsal.receipt_name(layer, True, "ime_down", False) == "target_input_diagnostic"
    assert (rehearsal.receipt_name(layer, True, "up", False) == "target_input") == (layer == "window")


def test_system_key_or_missing_or_duplicate_phases_do_not_pass():
    down = decode_receipt(0x100, 65, 0x1e0001, click=False)
    up = decode_receipt(0x101, 65, 0xc01e0001, click=False)
    assert down.scan_code == up.scan_code == 0x1e
    assert rehearsal_passed(False, [down, up])
    assert not rehearsal_passed(False, [])
    assert not rehearsal_passed(False, [down])
    assert not rehearsal_passed(False, [down, down, up])
    assert not rehearsal_passed(False, [up, down])
    alt_a = decode_receipt(0x104, 65, 0x1e0001, click=False)
    assert not rehearsal_passed(False, [alt_a, up])
    assert decode_receipt(0x100, 66, 0, click=False) is None


def test_ime_down_requires_tag_and_cannot_replace_a_down():
    def unexpected(hwnd):
        pytest.fail("不应查询其他按键或未标记消息")

    for message, key, tagged, click in [(0x100, 0xe5, False, False), (0x101, 0xe5, True, False),
                                       (0x100, 65, True, False), (0x100, 0xe5, True, True)]:
        assert decode_ime_down(1, message, key, 0, click=click, tagged=tagged, original_key=unexpected) is None
    for original, expected in [(65, True), (66, False), (0xe5, None), (0, None)]:
        event = decode_ime_down(1, 0x100, 0xe5, 0x1e0001, click=False, tagged=True,
                                original_key=lambda hwnd: original)
        assert event.ime_original_is_a is expected
        assert event.phase == "ime_down" and event.scan_code == 0x1e
        assert not rehearsal_passed(False, [event, decode_receipt(0x101, 65, 0, click=False)])


@pytest.fixture
def ime_fixture():
    contexts = {1: 101, 2: None, 3: 103}
    ime = object.__new__(RehearsalIme)
    ime.saved = {}

    def owner(hwnd, pid):
        c.cast(pid, c.POINTER(c.c_ulong))[0] = os.getpid() if hwnd != 3 else os.getpid() + 1
        return threading.get_native_id()

    def associate(hwnd, context):
        old, contexts[hwnd] = contexts[hwnd], context
        return old

    ime.window_pid = owner
    ime.associate = associate
    ime.get = contexts.get
    ime.release = lambda hwnd, context: context == contexts[hwnd]
    return ime, contexts


def test_ime_isolation_restores_original_and_detects_reassociation(ime_fixture):
    ime, contexts = ime_fixture
    ime.detach([1, 2, 1])
    assert ime.isolated() and contexts == {1: None, 2: None, 3: 103}
    contexts[1] = 105
    assert not ime.isolated()
    assert ime.restore() and contexts == {1: 101, 2: None, 3: 103}


def test_ime_foreign_window_is_untouched_and_partial_setup_can_be_restored(ime_fixture):
    ime, contexts = ime_fixture
    with pytest.raises(RuntimeError, match="window_mismatch"):
        ime.detach([1, 3])
    assert contexts[3] == 103
    assert ime.restore() and contexts[1] == 101


def test_ime_restore_must_be_verified(ime_fixture):
    ime, contexts = ime_fixture
    ime.detach([1])
    ime.associate = lambda hwnd, context: None
    assert not ime.restore()


def test_mouse_client_coordinates_are_signed():
    bad = decode_receipt(0x201, 0, 0xffff0000, click=True)
    assert (bad.x, bad.y) == (0, -1)
    down = decode_receipt(0x201, 0, 90 << 16 | 120, click=True)
    up = decode_receipt(0x202, 0, 91 << 16 | 119, click=True)
    assert rehearsal_passed(True, [down, up])
    assert not rehearsal_passed(True, [bad, up])
    double_click = decode_receipt(0x203, 0, 90 << 16 | 120, click=True)
    assert not rehearsal_passed(True, [double_click, up])


def test_virtual_key_packets_are_tagged_without_changing_input_mode():
    backend = object.__new__(WinInput)
    backend.tag = input_tag("867e4afe09824487b3eb709fe98524fd")
    backend.calls = []
    payloads = []

    def fake_send(number, pointer, size):
        event = c.cast(pointer, c.POINTER(Input)).contents
        assert number == 1 and size == 40
        payload = event.data.key
        payloads.append((event.kind, payload.key, payload.scan, payload.flags, payload.tag))
        return 1

    backend.send = fake_send
    assert backend._button("key", 65, releasing=False)
    assert backend._button("key", 65, releasing=True)
    assert payloads == [(1, 65, 0, 0, backend.tag), (1, 65, 0, 2, backend.tag)]
    assert [call["count"] for call in backend.calls] == [1, 1]


def test_diagnose_does_not_prompt_or_select_live_mode(monkeypatch):
    def unexpected_prompt(*args):
        pytest.fail("只读诊断意外要求输入授权")

    monkeypatch.setattr("builtins.input", unexpected_prompt)
    calls = []

    def fake_run(click, *, diagnose):
        calls.append((click, diagnose))
        return 0

    monkeypatch.setattr(rehearsal, "run_rehearsal", fake_run)
    assert rehearsal.main(["--diagnose"]) == 0
    assert calls == [(False, True)]


def test_batch_needs_matching_count_confirmation(monkeypatch):
    answers = iter(["ENABLE", "ENABLE 15", "ENABLE 14"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    calls = []
    monkeypatch.setattr(rehearsal, "run_rehearsal",
                        lambda click, samples: calls.append((click, samples)) or 0)
    assert rehearsal.main(["--samples", "14"]) == 1
    assert rehearsal.main(["--samples", "14"]) == 1
    assert rehearsal.main(["--samples", "14", "--click"]) == 0
    assert calls == [(True, 14)]
