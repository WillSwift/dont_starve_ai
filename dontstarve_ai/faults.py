"""专用双窗口故障实测。仅清理场景可构造真实输入后端。"""

import json
import os
from dataclasses import asdict, replace
from multiprocessing import get_context
from time import monotonic, sleep
from uuid import uuid4

from .capture import Capture, Frame, MSSCapture
from .control import Approval, Guard, Request, HEARTBEAT_TIMEOUT, MAX_AGE
from .diagnostics import Journal, p95_ms
from .receipt import input_tag, rehearsal_passed
from .windows import Binding, WinWindows, WindowUnavailable
from .worker import StopHotkey, receive_observation


CLEANUP = {"cleanup-key", "cleanup-mouse"}
EXPECTED = {
    "focus": "not_foreground", "resize": "geometry_or_binding_changed",
    "heartbeat": "heartbeat_timeout", "exit": "parent_exited", "hotkey": "emergency_stop",
    "cleanup-key": "cleanup_probe", "cleanup-mouse": "cleanup_probe",
}


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


class DenyInput:
    """任何到达发送出口的请求都导致实测失败。"""

    def __init__(self, windows):
        self.keyboard_target = windows.keyboard_target
        self.down = windows.is_pressed
        self.hits = windows.hits
        self.calls = []

    def attempted(self, *args):
        self.calls.append("unexpected_send")
        raise RuntimeError("unexpected_send")

    move = press = release = attempted


def _requester(pipe, identity, request_id):
    # 独立请求进程获取真实观测并提交待执行请求。只在收到已启用确认后异常退出。
    backend = MSSCapture()
    try:
        frame = Capture(Binding(WinWindows(), identity), backend.grab).sample()
        require(frame, "requester_capture_failed")
        frame = replace(frame, rgb=b"")
        now = monotonic()
        request = Request(request_id, "tap", frame, now + 0.4, key=65, created=now)
        pipe.send((now, frame, request, None))
        require(pipe.poll(4) and pipe.recv() == "armed", "requester_not_armed")
        os._exit(73)
    finally:
        backend.close()
        pipe.close()


def _arm(guard, frame, approval, observed):
    guard.binding.geometry = frame.snapshot.geometry
    guard.binding.revision = frame.snapshot.revision
    guard.beat(observed, frame)
    require(guard.arm(approval, confirmed=True, hotkey_ready=True), "arm_failed")


def _exit_trial(guard, identity, request_id, approval, hotkey, log):
    ctx = get_context("spawn")
    reader, writer = ctx.Pipe()
    sender = ctx.Process(target=_requester, args=(writer, identity, request_id))
    sender.start()
    writer.close()
    try:
        require(reader.poll(5), "requester_timeout")
        observation = receive_observation(reader, guard)
        require(observation, "requester_missing")
        observed, frame, pending, _ = observation
        require(pending.id == request_id and frame.snapshot.identity == identity, "wrong_requester")
        _arm(guard, frame, approval, observed)
        log("requester", "armed", requester_pid=sender.pid, frame_id=frame.id)
        reader.send("armed")
        while guard.state == "armed":
            if reader.poll(0.005):
                require(receive_observation(reader, guard) is None, "unexpected_request")
                break
            guard.tick(hotkey=hotkey)
    finally:
        reader.close()
        sender.join(5)
        log("requester", "exited", requester_pid=sender.pid, exit_code=sender.exitcode)
    require(sender.exitcode == 73, "wrong_exit_code")
    return pending


def _cleanup_trial(guard, request, hotkey, log):
    if guard.binding.identity.is_game:
        guard.stop("cleanup_probe_outside_rehearsal")
        return False
    # 在 Guard 登记成功按下之后、正常释放之前，注入一次停止故障。
    def interrupt():
        if hotkey.poll():
            return True
        if guard.held is not None:
            raise WindowUnavailable("cleanup_probe")
        return False

    guard.stop_requested = interrupt
    try:
        accepted = guard.execute(request)
    finally:
        guard.stop_requested = hotkey.poll
        for call in guard.backend.calls:
            log("cleanup_send", "recorded", **call)
    calls = guard.backend.calls
    expected = [0xC001, 2, 4] if request.action == "click" else [0, 2]
    require(not accepted and guard.lock_reason == "cleanup_probe", "missing_cleanup_fault")
    require([call["flags"] for call in calls] == expected and all(call["count"] == 1 for call in calls),
            "cleanup_packet_mismatch")


def _watch(pipe, guard, hotkey, scenario, log):
    pipe.send(("armed", None))
    while guard.state == "armed":
        guard.tick(hotkey=hotkey)
        if guard.state != "armed":
            break
        if scenario == "hotkey" and pipe.poll(0.005):
            fresh = pipe.recv()
            require(fresh and fresh.snapshot == guard.frame.snapshot, "hotkey_target_changed")
            guard.beat(fresh.started, fresh)
        else:
            sleep(0.01)
    log("watchdog", "observed", foreground=guard.binding.reader.foreground(),
        heartbeat=guard.heartbeat, blocked_at=guard.blocked_at, reason=guard.lock_reason,
        geometry=asdict(guard.binding.geometry) if guard.binding.geometry else None)


def _trial(pipe, windows, identity, side, hotkey, scenario, deadline, rid, frame, log):
    mouse = scenario == "cleanup-mouse"
    approval = Approval("click", deadline, point=(120, 90)) if mouse else Approval("tap", deadline, key=65)
    require(not hotkey.poll() and hotkey.ready, "hotkey_unavailable_or_stopped")
    require(windows.identity(identity.hwnd) == identity and windows.identity(side.hwnd) == side
            and windows.keyboard_target(identity), "window_identity_or_focus")
    backend = DenyInput(windows)
    if scenario in CLEANUP:
        from .win_input import WinInput, preflight
        check = preflight(windows, identity, approval.key)
        log("preflight", "checked", **check)
        require(check["sender_integrity"] is not None
                and check["sender_integrity"] == check["target_integrity"]
                and check["focus_matches_target"], "preflight_failed")
        require(not any(windows.is_pressed(k) for k in (16, 17, 18, 91, 92)), "modifier_down")
        backend = WinInput(windows)
        backend.tag = input_tag(rid)
    guard = Guard(Binding(windows, identity), backend, log)
    guard.stop_requested = hotkey.poll
    try:
        if scenario == "exit":
            pending = _exit_trial(guard, identity, rid, approval, hotkey, log)
        else:
            _arm(guard, frame, approval, frame.started)
            now = monotonic()
            pending = Request(rid, approval.action, frame, now + 0.4, key=approval.key,
                              x=120 if mouse else None, y=90 if mouse else None, created=now)
            if scenario in CLEANUP:
                _cleanup_trial(guard, pending, hotkey, log)
            else:
                _watch(pipe, guard, hotkey, scenario, log)
        require(guard.state == "locked" and guard.lock_reason == EXPECTED[scenario],
                f"wrong_lock_reason:{guard.lock_reason}")
        require(not guard.held and not guard.cleanup_reported and not guard.report_error, "release_unconfirmed")
        if scenario == "focus":
            require(windows.foreground() == side.hwnd, "unexpected_foreground")
        if scenario == "resize":
            require(guard.binding.geometry != frame.snapshot.geometry, "geometry_unchanged")
        if scenario == "hotkey":
            require(hotkey.received is not None, "missing_hotkey")
            log("wm_hotkey", "received", payload=hotkey.payload, received_at=hotkey.received)
            hotkey_id, modifiers, key = hotkey.payload
            require(hotkey_id == hotkey.ID and modifiers in (3, 0x4003) and key == 0x79,
                    "unexpected_hotkey")
        else:
            require(not hotkey.poll(), "emergency_stop")
        # 对已锁定的同一个 Guard 重新提交意图，额外使用拒绝出口兜底。
        probe = DenyInput(windows)
        guard.backend = probe
        rejected = not guard.execute(replace(pending, id=uuid4().hex, expires=monotonic()+0.25))
        require(rejected and not probe.calls and not guard.report_error and guard.state == "locked"
                and guard.approval is None, "post_lock_dispatch")
        return dict(reason=guard.lock_reason, blocked_at=guard.blocked_at,
                    received_at=hotkey.received, post_lock_calls=len(probe.calls),
                    calls=len(backend.calls), held=False, rejected=rejected,
                    heartbeat_age_ms=(guard.blocked_at - guard.heartbeat)*1000)
    finally:
        if guard.state != "locked":
            guard.stop("trial_aborted")
        if guard.held:
            log("manual_release", "required", held_code=guard.held.key)


def _safety(pipe, identity, side, scenario, deadline, directory, run_id):
    journal = Journal(directory, run_id=run_id, mode="safety")
    rid = None
    def log(event, result, **data):
        journal(event, result, trial_id=rid, **data)

    hotkey = None
    try:
        require(identity.pid == side.pid == os.getppid() and not identity.is_game, "not_own_window")
        windows = WinWindows()
        hotkey = StopHotkey(windows.user)
        require(hotkey.ready, "hotkey_unavailable")
        pipe.send(("ready", os.getpid()))
        for index in range(10 if scenario in CLEANUP else 20):
            while not pipe.poll(0.01):
                require(not hotkey.poll() and monotonic() < deadline, "stopped_or_timeout")
            start = pipe.recv()
            while scenario == "hotkey" and isinstance(start, Frame):
                require(pipe.poll(12), "hotkey_session_timeout")
                start = pipe.recv()
            rid, frame = start
            require(monotonic() < deadline and frame.snapshot.identity == identity, "expired_or_wrong_target")
            log("trial", "started", scenario=scenario, index=index+1, pid=os.getpid())
            details = _trial(pipe, windows, identity, side, hotkey, scenario, deadline, rid, frame, log)
            log("trial", "blocked", **details)
            if scenario == "hotkey":
                hotkey.received = None
            pipe.send(("result", details))
    except Exception as exc:
        log("safety", "failed", reason=repr(exc))
        try:
            pipe.send(("failed", str(exc)))
        except OSError:
            pass
    finally:
        if hotkey:
            hotkey.close()
        pipe.close()


def summarize(scenario, records, expected):
    latencies = [row["latency_ms"] / 1000 for row in records if row.get("latency_ms") is not None]
    p95 = p95_ms(latencies)
    def valid(row):
        if row["result"] != "passed":
            return False
        if scenario == "heartbeat":
            age = row.get("heartbeat_age_ms")
            return age is not None and HEARTBEAT_TIMEOUT * 1000 <= age <= MAX_AGE * 1000
        return True

    passed = sum(valid(row) for row in records)
    ok = passed == len(records) == expected
    if scenario == "hotkey":
        ok = ok and len(latencies) == expected and p95 <= 100
    return dict(scenario=scenario, expected=expected, attempted=len(records), passed=passed,
                failed=len(records)-passed, stop_p95_ms=p95, result="passed" if ok else "failed")


def run_fault(scenario, journal, root, side, origin, status, windows, identity, side_identity,
              side_handles, capture, ime, receipts, queue, events, monitor_ready):
    """接收窗口只负责测量与调度，发送和锁定检查在独立安全进程完成。"""
    cleanup = scenario in CLEANUP
    mouse = scenario == "cleanup-mouse"
    count = 10 if cleanup else 20
    deadline = monotonic() + (240 if scenario == "hotkey" else 60)
    ctx = get_context("spawn")
    pipe, child = ctx.Pipe()
    worker = ctx.Process(target=_safety, args=(child, identity, side_identity, scenario,
                                               deadline, journal.directory, journal.run_id))
    records = []
    closed = False

    def cancel():
        nonlocal closed
        closed = True

    def pump():
        root.update()
        require(not closed, "window_closed")
        require(monotonic() < deadline, "scenario_timeout")
        require(not queue.error and not receipts.error, "observer_failed")

    def wait_for(condition, seconds, reason):
        until = monotonic() + seconds
        while True:
            pump()
            if condition():
                return
            require(monotonic() < until, reason)
            sleep(0.005)

    def delay(seconds):
        until = monotonic() + seconds
        wait_for(lambda: monotonic() >= until, seconds + 1, "delay_timeout")

    def message(expected, seconds=5):
        wait_for(lambda: pipe.poll(), seconds, "worker_timeout")
        kind, data = pipe.recv()
        require(kind == expected, f"{kind}: {data}")
        return data

    def record_trial(index, rid, result, **fields):
        messages = [dict(at=at, layer=layer, hwnd=handle, tagged=tag, **asdict(event))
                    for at, layer, handle, event, tag in events if tag]
        fields.update(index=index, request_id=rid, messages=messages)
        journal("fault_trial", result, **fields)
        records.append(dict(result=result, **fields))

    root.protocol("WM_DELETE_WINDOW", cancel)
    side.protocol("WM_DELETE_WINDOW", cancel)
    journal("session", "started", scenario=scenario, receiver_pid=os.getpid(),
            target=identity.hwnd, bystander=side_identity.hwnd, count=count)
    print(f"演练 {scenario} · {journal.directory.resolve()}", flush=True)
    worker.start()
    child.close()
    rid = None
    failed = False
    try:
        worker_pid = message("ready")
        require(worker_pid == worker.pid, "safety_pid_mismatch")
        wait_for(lambda: monitor_ready() and windows.foreground() == identity.hwnd
                 and windows.keyboard_target(identity), 6, "target_not_ready")
        for index in range(1, count+1):
            rid = uuid4().hex
            events.clear()
            receipts.tag = queue.tag = input_tag(rid)
            origin.itemconfigure(status, text=f"第 {index} / {count} 次 · 正在准备")
            delay(0.15)
            require(ime is None or ime.isolated(), "ime_not_isolated")
            if scenario != "focus" or index == 1:
                require(monitor_ready(), "monitor_not_ready")
            require(not windows.is_pressed(1 if mouse else 65), "already_pressed")
            if scenario == "focus":
                side.withdraw()
                delay(0.05)
            frame = capture.sample()
            require(frame and windows.keyboard_target(identity), f"capture:{capture.status}")
            journal("pending", "prepared", request_id=rid, index=index, frame_id=frame.id,
                    geometry=asdict(frame.snapshot.geometry), foreground=windows.foreground())
            pipe.send((rid, replace(frame, rgb=b"")))
            if not cleanup and scenario != "exit":
                message("armed")
                if scenario == "resize":
                    root.geometry("500x240+100+100" if index % 2 else "480x240+100+100")
                if scenario == "focus":
                    require(windows.foreground() == identity.hwnd, "foreign_foreground")
                    side.deiconify()
                if scenario == "hotkey":
                    origin.itemconfigure(status, text=f"第 {index} / {count} 次 · 请按 Ctrl+Alt+F10")
                    while not pipe.poll():
                        pump()
                        fresh = capture.sample()
                        require(fresh, capture.status)
                        if not pipe.poll():
                            pipe.send(replace(fresh, rgb=b""))
                        delay(0.08)
            details = message("result", 12 if scenario == "exit" else 5)
            if scenario == "heartbeat":
                require(HEARTBEAT_TIMEOUT*1000 <= details["heartbeat_age_ms"] <= MAX_AGE*1000,
                        "heartbeat_outside_deadline")
            delay(0.55 if cleanup else 0.1)
            require(monitor_ready(), "monitor_lost")
            foreground = windows.foreground()
            require(foreground == (side_identity.hwnd if scenario == "focus" else identity.hwnd),
                    "unexpected_foreground")
            if scenario == "focus":
                side.withdraw()
                wait_for(lambda: windows.foreground() == identity.hwnd, 2, "focus_not_returned")
            tagged = [(layer, handle, event) for _, layer, handle, event, tag in events if tag]
            bystander = sum(handle in side_handles for _, handle, _ in tagged)
            require(not bystander, "bystander_received_input")
            if cleanup:
                for layer in ("queue", "window"):
                    require(rehearsal_passed(mouse, [e for stage, _, e in tagged if stage == layer]),
                            f"{layer}_receipt_mismatch")
            else:
                require(not tagged and details["calls"] == 0, "unexpected_input")
            released = not windows.is_pressed(1 if mouse else 65)
            require(released, "manual_release_required")
            latency = None
            if scenario == "hotkey":
                latency = (details["blocked_at"] - details["received_at"])*1000
                require(latency >= 0, "invalid_hotkey_latency")
                origin.itemconfigure(status, text="已阻断，请松开组合键")
                wait_for(lambda: not any(windows.is_pressed(k) for k in (17, 18, 121)),
                         4, "hotkey_still_down")
            record_trial(index, rid, "passed", foreground=foreground, released=released,
                         bystander=bystander, latency_ms=latency, **details)
            if cleanup and index < count:
                delay(0.6)
        worker.join(2)
        require(worker.exitcode == 0, "worker_exit_failed")
    except Exception as exc:
        failed = True
        if len(records) < count:
            record_trial(len(records)+1, rid, "failed", error=repr(exc))
        journal("session", "failed", reason=repr(exc))
        print(f"故障演练停止 · {exc}", flush=True)
    finally:
        pipe.close()
        worker.join(3)
        report = summarize(scenario, records, count)
        if failed or worker.exitcode != 0:
            report["result"] = "failed"
        report.update(run_id=journal.run_id, worker_exit=worker.exitcode,
                      evidence=["fault.jsonl", "safety.jsonl"])
        output = json.dumps(report, ensure_ascii=False, indent=2)
        (journal.directory / "fault-report.json").write_text(output + "\n", encoding="utf-8")
        print(output, flush=True)
    return int(report["result"] != "passed")
