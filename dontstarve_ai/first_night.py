"""首夜专用短轮。默认仅观察，监护端独占输入，决策端只读画面。"""

import argparse
from multiprocessing import get_context, parent_process
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import numpy as np

from .capture import Capture, MSSCapture
from .control import Approval, Guard, HEARTBEAT_TIMEOUT, Request
from .diagnostics import Journal
from .night_vision import Vision
from .win_input import WinInput, preflight
from .windows import Binding, WinWindows, WindowUnavailable
from .worker import StopHotkey


def decide(pipe, shared, beat, vision, kind):
    image = np.frombuffer(shared, np.uint8).reshape(720, 1280, 3)
    while True:
        beat.value = monotonic()
        if pipe.poll(.025):
            token = pipe.recv()
            if token is None:
                return
            pipe.send((token, vision.find(image, kind)))


def alarm(progress, finished, journal):
    parent = parent_process()
    progress.value = -1
    while not finished.value:
        stamp = progress.value
        if not parent.is_alive() or (stamp > 0 and monotonic()-stamp >= HEARTBEAT_TIMEOUT):
            import winsound
            winsound.MessageBeep(winsound.MB_ICONHAND)
            journal("alarm", "监护异常，请立即检查游戏暂停和按键状态")
            return
        sleep(.025)


def require(ok, reason):
    if not ok:
        raise WindowUnavailable(reason)


def send(binding, backend, hotkey, log, frame, deadline, point=None):
    """唯一输入出口。一次性 Esc 或已确认的单击，释放回执不作为游戏响应。"""
    require(not any(backend.down(k) for k in (1, 2, 16, 17, 18, 27, 91, 92, 65, 68, 83, 87)),
            "input_busy")
    check = preflight(binding.reader, frame.snapshot.identity, 27)
    require(check["focus_matches_target"] and check["sender_integrity"] is not None
            and check["target_integrity"] is not None
            and check["sender_integrity"] >= check["target_integrity"], "focus_or_integrity")
    guard = Guard(binding, backend, log)
    guard.game_click_ms = 70
    guard.stop_requested = hotkey.poll
    now = monotonic()
    guard.beat(frame.started, frame)
    action, key = ("click", None) if point else ("tap", 27)
    expiry = min(deadline, now+.3, frame.started+.45)
    require(expiry-now > .14, "insufficient_budget")
    require(guard.arm(Approval(action, expiry, key, point), confirmed=True, hotkey_ready=hotkey.ready),
            "arm_denied")
    x, y = point or (None, None)
    req = Request(uuid4().hex, action, frame, expiry, key=key, x=x, y=y, created=now)
    try:
        require(guard.execute(req), guard.lock_reason or "denied")
        while guard.held and guard.state == "armed":
            sleep(.005)
            guard.tick(hotkey=hotkey)
        require(guard.state == "armed" and not guard.report_error, guard.lock_reason or "failed")
    finally:
        guard.stop("one_shot")
    kind, code = ("mouse", 1) if point else ("key", 27)
    require(guard.last_release == (req.id, kind, code) and not guard.held and not backend.down(code)
            and not guard.report_error and not hotkey.poll(), "release_unconfirmed")


def run(args):
    vision = Vision(args.pause)
    w = WinWindows()
    game, = w.candidates()
    ident = game.identity
    require(ident.is_game and (ident.hwnd, ident.pid, ident.started) == tuple(args.bind), "wrong_game")
    binding = Binding(w, ident)
    snap = binding.inspect()
    rect = snap.geometry.desktop_rect
    require((rect.width, rect.height, snap.geometry.dpi) == (1280, 720, 96), "layout")
    rid = uuid4().hex
    log = Journal(Path("runs") / ("night-" + rid), run_id=rid, mode="night")
    print(log.directory, flush=True)
    log("bind", args.mode, target=vars(ident), execute=args.execute)
    mss = MSSCapture()
    cap = Capture(binding, mss.grab)
    ctx = get_context("spawn")
    pipe, other = ctx.Pipe()
    shared = ctx.RawArray("B", 720*1280*3)
    beat, progress, finished = ctx.RawValue("d"), ctx.RawValue("d"), ctx.RawValue("i")
    planner = ctx.Process(target=decide, args=(other, shared, beat, vision, args.mode))
    watcher = ctx.Process(target=alarm, args=(progress, finished, log))
    hotkey = None
    last = 0.

    def check():
        if hotkey:
            require(not hotkey.poll() and hotkey.ready and watcher.is_alive(), "emergency_or_monitor")
            progress.value = monotonic()
        require(binding.inspect() == snap and w.keyboard_target(ident), "window_changed")

    def sample():
        nonlocal last
        while monotonic()-last < .125:
            check()
            sleep(.01)
        check()
        frame = cap.sample()
        require(frame and frame.snapshot == snap and 0 <= monotonic()-frame.started < .25, cap.status)
        last = frame.started
        rgb = np.frombuffer(frame.rgb, np.uint8).reshape(720, 1280, 3)
        state = vision.scene(rgb)
        log("scene", state, frame=frame.id)
        return frame, rgb, state

    def save(label):
        path = cap.save(log.directory)
        log("evidence", label, file=path.name)

    def choose(frame):
        np.frombuffer(shared, np.uint8)[:] = np.frombuffer(frame.rgb, np.uint8)
        pipe.send(frame.id)
        while not pipe.poll(.01):
            check()
            if (not planner.is_alive() or monotonic()-beat.value >= HEARTBEAT_TIMEOUT
                    or monotonic()-frame.started > .3):
                return None
        token, answer = pipe.recv()
        if token == frame.id and planner.is_alive() and 0 <= monotonic()-beat.value < HEARTBEAT_TIMEOUT:
            return answer

    def recover():
        for _ in range(2):
            frame, _, state = sample()
            require(state in ("paused", "playing"), "unknown_at_pause")
        if state == "playing":
            send(binding, backend, hotkey, log, frame, monotonic()+.4)
        count = 0
        end = monotonic()+1
        while monotonic() < end:
            _, _, state = sample()
            count = count+1 if state == "paused" else 0
            if count == 2:
                save("paused")
                log("pause", "confirmed")
                print("paused", flush=True)
                return
        raise WindowUnavailable("pause_unconfirmed")

    def harvest(deadline):
        previous = None
        for _ in range(2):
            frame, before, scene = sample()
            require(scene == "playing", "not_playing")
            try:
                answer = choose(frame)
            except (EOFError, BrokenPipeError):
                return "planner_exited"
            log("target", args.mode, match=answer, frame=frame.id)
            if not answer:
                save("no_target")
                return "no_target"
            if previous and max(abs(a-b) for a, b in zip(previous[:2], answer[:2])) > 4:
                return "unstable"
            previous = answer
        save("before")
        check()
        if not planner.is_alive() or monotonic()-beat.value >= HEARTBEAT_TIMEOUT:
            return "planner_lost"
        send(binding, backend, hotkey, log, frame, deadline, answer[:2])
        prior = None
        while monotonic() < deadline-.65:
            _, after, scene = sample()
            require(scene == "playing", "scene_changed")
            if not planner.is_alive() or monotonic()-beat.value >= HEARTBEAT_TIMEOUT:
                return "planner_lost"
            slot = vision.gained(before, after, args.mode)
            if slot is not None:
                save("inventory")
                if slot == prior:
                    log("inventory", args.mode, slot=slot+1)
                    return "inventory_changed"
            prior = slot
        save("timeout")
        return "unconfirmed"

    try:
        if args.execute:
            planner.start()
            watcher.start()
            end = monotonic()+10
            while not beat.value or not progress.value:
                require(monotonic() < end, "monitor_startup")
                sleep(.02)
            hotkey = StopHotkey(w.user)
            backend = WinInput(w)
        for _ in range(2):
            frame, image, state = sample()
            if args.execute:
                require(state == "paused" and image[677:716, 917:1090].mean() < 65, "pause_required")
        save("initial")
        if not args.execute:
            print(state, {k: vision.find(image, k) for k in vision.items})
            return
        require(planner.is_alive() and monotonic()-beat.value < HEARTBEAT_TIMEOUT, "planner_not_ready")
        check()
        deadline = monotonic() + (1.25 if args.mode == "pause" else 10)
        send(binding, backend, hotkey, log, frame, deadline)
        for _ in range(8):
            _, _, state = sample()
            if state == "playing":
                break
        require(state == "playing", "resume_unconfirmed")
        save("running")
        if args.mode == "pause":
            while monotonic() < deadline:
                sample()
            result = "deadline"
        else:
            result = harvest(deadline)
        log("decision", result)
        print(result, flush=True)
        recover()
    except BaseException as error:
        if args.execute:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONHAND)
        log("alarm", str(error))
        raise
    finally:
        finished.value = 1
        if hotkey:
            hotkey.close()
        mss.close()
        for child in (planner, watcher):
            if child.pid:
                if child is planner and child.is_alive():
                    pipe.send(None)
                child.join(.6)
                if child.is_alive():
                    child.terminate()
                    child.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bind", type=int, nargs=3, required=True)
    parser.add_argument("--pause", type=Path, required=True)
    parser.add_argument("--mode", choices=("pause", "grass", "sapling"), default="pause")
    parser.add_argument("--execute", action="store_true")
    run(parser.parse_args())
