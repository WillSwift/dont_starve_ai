import pytest

from dontstarve_ai.movement_check import check_scene, shift, verify_motion
from dontstarve_ai.windows import WindowUnavailable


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
