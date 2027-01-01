import pytest

from dontstarve_ai.pause_rehearsal import motion_samples

from dontstarve_ai.movement_check import check_scene, replay_motion, shift, stable_count, verify_motion
from dontstarve_ai.windows import WindowUnavailable


def test_replay_cannot_borrow_release_from_another_request(tmp_path):
    import json

    log = tmp_path / "sample.jsonl"
    release = dict(event="input_release", result="os_inserted", released_at=1, run_id="one", request_id="a")
    motion = dict(event="motion", result="measured", direction="D", released=True, monotonic=2.5,
                  run_id="one", request_id="b", before="before", stopped="still", after="after")
    log.write_text(json.dumps(release) + "\n" + json.dumps(motion), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid_motion_evidence"):
        list(motion_samples(log))


def test_stability_requires_consecutive_intervals_within_budget():
    moved = dict(dx=20, dy=0)
    stable = dict(dx=1.5, dy=0)
    drift = dict(dx=2.27, dy=0)
    assert stable_count("A", moved, stable, 0, 1.2) == 1
    assert stable_count("A", moved, drift, 1, 1.7) == 0
    with pytest.raises(WindowUnavailable, match="stop_not_confirmed"):
        stable_count("A", moved, stable, 1, 2.26)


def test_replay_requires_two_separate_rest_periods():
    np = pytest.importorskip("numpy")
    start = np.random.default_rng(3).integers(0, 256, (720, 1280, 3), dtype=np.uint8)
    end = np.roll(start, 12, axis=1)
    frames = [(0, start), (0.65, end), (1.2, end.copy()), (1.7, end.copy())]
    beats = []

    def check(samples):
        return replay_motion("A", samples, lambda: beats.append(1), lambda *args, **kwargs: None)

    assert check(frames[:3]) == "stop_not_confirmed"
    assert check(frames) == "motion_verified"
    assert len(beats) == 3
    with pytest.raises(WindowUnavailable, match="invalid_replay_timing"):
        check(frames[:3] + [frames[2]])


def test_reviewed_scene_rejects_overlay_and_requires_stop():
    np = pytest.importorskip("numpy")
    scene = np.random.default_rng(1).integers(60, 180, size=(720, 1280, 3), dtype=np.uint8)
    with pytest.raises(WindowUnavailable, match="scene_changed"):
        check_scene(scene // 4, scene)
    with pytest.raises(WindowUnavailable, match="landmarks"):
        shift(scene * 0, scene * 0)
    movement = shift(scene, np.roll(scene, 12, axis=1))
    rest = shift(scene, scene)
    verify_motion("A", movement, rest)
    cv = pytest.importorskip("cv2")
    near_far = cv.warpAffine(scene, np.float32([[1, 0.02, 8], [0, 1, 0]]), (1280, 720))
    assert shift(scene, near_far)["dx"] == pytest.approx(14.8, abs=1)
    with pytest.raises(WindowUnavailable, match="direction"):
        verify_motion("D", movement, rest)
    with pytest.raises(WindowUnavailable, match="stop"):
        verify_motion("A", movement, movement)
