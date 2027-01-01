"""对已审核的 720p 场景做一次双向移动验证。默认只提供画面比较。"""

from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from .capture import Capture, MSSCapture
from .control import Approval, Request
from .diagnostics import Journal
from .windows import Binding, WinWindows, WindowUnavailable


def shift(first, second):
    import cv2
    import numpy as np

    def gray(rgb):
        return cv2.cvtColor(rgb[90:590, 110:1070], cv2.COLOR_RGB2GRAY)

    a, b = gray(first), gray(second)
    pts = cv2.goodFeaturesToTrack(a, 180, 0.01, 18)
    if pts is None or len(pts) < 24:
        raise WindowUnavailable("too_few_landmarks")
    new, ok, errors = cv2.calcOpticalFlowPyrLK(a, b, pts, None)
    good = (ok.ravel() == 1) & (errors.ravel() < 16)
    vectors = (new - pts).reshape(-1, 2)[good]
    if len(vectors) < 24:
        raise WindowUnavailable("landmarks_lost")
    # 斜视地面随纵向深度出现视差。用分布在画面各处的地标拟合中心位移。
    source = pts.reshape(-1, 2)[good]
    matrix, mask = cv2.estimateAffine2D(source, source + vectors, ransacReprojThreshold=2.5)
    if matrix is None or not np.isfinite(matrix).all() or np.max(abs(matrix[:, :2] - np.eye(2))) > 0.12:
        raise WindowUnavailable("uncertain_scene_motion")
    estimate = matrix @ np.array([480, 250, 1]) - [480, 250]
    agree = mask.ravel().astype(bool)
    coverage = np.ptp(source[agree], axis=0) if agree.any() else (0, 0)
    if agree.sum() < 0.55 * len(pts) or coverage[0] < 420 or coverage[1] < 180:
        raise WindowUnavailable("uncertain_scene_motion")
    return dict(dx=float(estimate[0]), dy=float(estimate[1]), matches=int(agree.sum()), points=len(pts))


def check_scene(rgb, ref):
    import cv2

    hud = cv2.absdiff(rgb[6:165, 1090:], ref[6:165, 1090:]).mean()
    world = cv2.absdiff(rgb[100:600, 200:1000], ref[100:600, 200:1000]).mean()
    if hud > 12 or world > 32:
        raise WindowUnavailable("scene_changed")


def verify_motion(direction, movement, rest):
    if direction not in ("A", "D"):
        raise WindowUnavailable("unknown_direction")
    dx = movement["dx"] * (1 if direction == "A" else -1)
    if not 3 <= dx <= 110 or abs(movement["dy"]) > max(3, dx * 0.35):
        raise WindowUnavailable("direction_not_confirmed")
    if max(abs(rest["dx"]), abs(rest["dy"])) > 1.5:
        raise WindowUnavailable("stop_not_confirmed")


def stable_count(direction, movement, rest, previous, elapsed):
    """只允许延长观察，要求连续两个稳定区间。"""
    if not 0 <= elapsed <= 2.25:
        raise WindowUnavailable("stop_not_confirmed")
    try:
        verify_motion(direction, movement, rest)
    except WindowUnavailable as error:
        if str(error) != "stop_not_confirmed" or elapsed >= 2.25:
            raise
        return 0
    return previous + 1


def replay_motion(direction, frames, progress, journal):
    """用按释放后时间排序的离线画面复核一次移动，缺帧不算停稳。"""
    if len(frames) < 3:
        return "stop_not_confirmed"
    start, still, *following = frames
    if start[0] != 0 or not still[0] >= 0.65:
        raise WindowUnavailable("invalid_replay_timing")
    stable = 0
    for elapsed, current in following:
        if not elapsed >= still[0] + 0.45:
            raise WindowUnavailable("invalid_replay_timing")
        progress()
        movement = shift(start[1], still[1])
        rest = shift(still[1], current)
        journal("motion", "offline", direction=direction, movement=movement, rest=rest,
                elapsed=elapsed)
        stable = stable_count(direction, movement, rest, stable, elapsed)
        if stable == 2:
            return "motion_verified"
        still = elapsed, current
    return "stop_not_confirmed"


def run(identity, reference, *, confirmed=False):
    if not confirmed or not identity.is_game:
        raise ValueError("explicit_game_session_required")
    if identity.is_game:
        raise WindowUnavailable("survival_pause_unverified")
    import cv2
    import numpy as np
    from .worker import InputTest

    ref = cv2.imread(str(reference))
    if ref is None or ref.shape != (720, 1280, 3):
        raise ValueError("invalid_reviewed_frame")
    ref = cv2.cvtColor(ref, cv2.COLOR_BGR2RGB)
    windows = WinWindows()
    binding = Binding(windows, identity)
    snapshot = binding.inspect()
    rect = snapshot.geometry.desktop_rect
    if (rect.width, rect.height) != (1280, 720):
        raise WindowUnavailable("scene_size_changed")
    run_id = uuid4().hex
    journal = Journal(Path("runs") / run_id, run_id=run_id, mode="input-test")
    print(journal.directory, flush=True)
    backend = MSSCapture()
    capture = Capture(binding, backend.grab)
    deadline = monotonic() + 12

    def observe():
        frame = capture.sample()
        if not frame or frame.snapshot != snapshot or not windows.keyboard_target(identity):
            raise WindowUnavailable("target_or_focus_changed")
        rgb = np.frombuffer(frame.rgb, np.uint8).reshape(720, 1280, 3)
        check_scene(rgb, ref)
        return frame, rgb

    try:
        for direction, duration in (("A", 100), ("D", 200)):
            key = ord(direction)
            approval = Approval("hold", deadline, key=key, hold_ms=duration)
            worker = InputTest(identity, approval, journal, game_hold=True)
            request = sent_at = None
            ready = False
            still = reference_time = None
            stable_intervals = 0
            try:
                while monotonic() < deadline:
                    for state, detail in worker.responses():
                        if state == "ready":
                            ready = True
                        elif request and detail == request.id and state == "sent":
                            sent_at = monotonic()
                        elif not (request and detail == request.id and state == "holding"):
                            raise WindowUnavailable(str(detail))
                    if worker.worker.exitcode is not None and sent_at is None:
                        raise WindowUnavailable("missing_ack")
                    frame, rgb = observe()
                    if ready and request is None:
                        if any(windows.is_pressed(k) for k in b"WASD"):
                            raise WindowUnavailable("user_moving")
                        before = capture.save(journal.directory)
                        frame, start = observe()
                        now = monotonic()
                        request = Request(uuid4().hex, "hold", frame, now+0.25, key=key,
                                          hold_ms=duration, created=now)
                        worker.update(frame, request)
                    elif request and sent_at is None and worker.worker.exitcode is None:
                        worker.update(frame, None)
                    elif sent_at and frame.started > sent_at + 0.65:
                        if windows.is_pressed(key):
                            raise WindowUnavailable("key_still_down")
                        if still is None:
                            still = rgb
                            reference_time = frame.started
                            stopped = capture.save(journal.directory)
                        elif frame.started >= reference_time + 0.45:
                            end = capture.save(journal.directory)
                            movement = shift(start, still)
                            rest = shift(still, rgb)
                            journal("motion", "measured", request_id=request.id, direction=direction,
                                    movement=movement, rest=rest, before=str(before), stopped=str(stopped),
                                    after=str(end), released=True)
                            stable_intervals = stable_count(direction, movement, rest, stable_intervals,
                                                            frame.started - sent_at)
                            if stable_intervals >= 2:
                                break
                            still, reference_time, stopped = rgb, frame.started, end
                    sleep(0.05)
                else:
                    raise WindowUnavailable("motion_timeout")
            finally:
                released = worker.close(pending=request)
                if request is not None:
                    journal("release_receipt", "confirmed" if released else "unconfirmed",
                            request_id=request.id, key=key, exitcode=worker.worker.exitcode)
                    if not released:
                        raise WindowUnavailable("release_unconfirmed")
            if worker.worker.exitcode != 0:
                raise WindowUnavailable("worker_exit_failed")
            journal("movement", "verified", direction=direction, request_id=request.id)
        journal("session", "passed")
    except Exception as exc:
        journal("session", "failed", reason=str(exc))
        raise
    finally:
        backend.close()
