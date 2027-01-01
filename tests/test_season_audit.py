import json
import subprocess
import sys
from pathlib import Path
from shutil import copytree

import pytest

from dontstarve_ai import __main__ as cli


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "scenarios" / "v1.0"


@pytest.fixture
def world_dir(tmp_path):
    return copytree(FIXTURES, tmp_path / "worlds")


def edit(world_dir, name, transform):
    path = world_dir / f"{name}.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows = transform(rows)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def audit(world_dir, capsys, *, expected=2):
    def forbidden():
        pytest.fail("四季合成审阅尝试启动桌面后端")

    assert cli.main(["season-audit", "--manifest", str(world_dir / "season-audit.json")],
                    windows_factory=forbidden) == expected
    output = capsys.readouterr()
    return output.err if expected == 1 else json.loads(output.out)


def test_season_audit_through_cli_preserves_failed_world():
    run = subprocess.run(
        [sys.executable, "-B", "-m", "dontstarve_ai", "season-audit", "--manifest",
         str(FIXTURES / "season-audit.json")], cwd=ROOT, capture_output=True, check=True, encoding="utf-8",
    )
    result = json.loads(run.stdout)
    assert result["mode"] == "offline_synthetic" and result["completed_worlds"] == 2
    first, second, failed = result["worlds"]
    assert [row["season"] for row in first["milestones"]] == ["autumn", "winter", "spring", "summer", "autumn"]
    assert [row["season"] for row in second["milestones"]] == ["spring", "summer", "autumn", "winter", "spring"]
    assert [row["day"] for row in second["milestones"]] == [1, 3, 5, 7, 9]
    assert failed["reason"] == "day_discontinuity" and failed["failure"]["last_verified_day"] == 3


def test_four_seasons_without_next_cycle_still_pending(world_dir, capsys):
    edit(world_dir, "spring_start", lambda rows: rows[:-1])
    result = audit(world_dir, capsys)
    assert result["completed_worlds"] == 1 and not result["passed"]
    assert result["worlds"][1]["reason"] == "next_day_unverified"


def test_unknown_and_stale_frames_do_not_fill_daily_gap(world_dir, capsys):
    def expired(rows):
        rows[3]["observed_at"] = 0.7
        return rows

    edit(world_dir, "autumn_start", expired)
    result = audit(world_dir, capsys)
    failed = result["worlds"][0]
    assert failed["reason"] == "day_discontinuity"
    assert failed["verified_days"] == 3


@pytest.mark.parametrize("defect,reason", [
    ("season", "season_mismatch"), ("health", "no_health"), ("loss", "evidence_lost"), ("clock", "evidence_gap"),
])
def test_failure_reasons_preserve_last_verified_day(world_dir, capsys, defect, reason):
    def change(rows):
        item = rows[2]
        if defect == "season":
            item["fields"]["hud.season"]["value"] = "summer"
        elif defect == "health":
            item["fields"]["hud.health"]["value"] = "0"
        elif defect == "loss":
            rows[2] = {**item, "result": "capture_unavailable"}
        else:
            return rows[:2] + [{**item, "monotonic": 2, "observed_at": 2}]
        return rows

    edit(world_dir, "autumn_start", change)
    failed = audit(world_dir, capsys)["worlds"][0]
    assert failed["reason"] == reason and failed["failure"]["last_verified_day"] == 2


@pytest.mark.parametrize("defect,text", [
    ("content", "轨迹内容重复"), ("run", "运行 ID 缺失或重复"), ("frame", "同一观测帧"),
])
def test_cannot_count_the_same_evidence_twice(world_dir, capsys, defect, text):
    if defect == "content":
        (world_dir / "spring_start.jsonl").write_bytes((world_dir / "autumn_start.jsonl").read_bytes())
    elif defect == "run":
        edit(world_dir, "spring_start", lambda rows: [{**row, "run_id": "synthetic-autumn_start"} for row in rows])
    else:
        edit(world_dir, "spring_start", lambda rows: [{**rows[0], "frame_id": "autumn_start-1"}, *rows[1:]])
    assert text in audit(world_dir, capsys, expected=1)
