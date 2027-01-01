import json
import subprocess
import sys
from pathlib import Path
from shutil import copytree

import pytest

from dontstarve_ai.knowledge_audit import audit


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = {
    "date": "2027-01-01", "game_version": "synthetic-test", "conditions": "单元测试替身",
    "steps": ["构造记录"], "observations": "测试验证字段格式", "artifact": "synthetic-fixture",
}


@pytest.fixture
def local_knowledge(tmp_path):
    return copytree(ROOT / "knowledge", tmp_path / "knowledge")


def edit(directory, group, change):
    path = directory / f"{group}.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    change(rows)
    path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")


def test_repository_through_cli_is_valid_and_all_claims_remain_candidates():
    run = subprocess.run([sys.executable, "-B", "-m", "dontstarve_ai", "knowledge-check", "--directory", "knowledge"],
                         cwd=ROOT, capture_output=True, check=True, encoding="utf-8")
    info = json.loads(run.stdout)
    assert info["passed"]
    assert info["records"]["recipes"] >= 4
    assert info["statuses"]["待确认"] > 0
    assert info["eligible_ds_rog"] == []


@pytest.mark.parametrize("group,change,expected", [
    ("resources", lambda rows: rows[0]["output"].update(item_id="missing"), "依赖条目不存在"),
    ("recipes", lambda rows: rows[0].update(station="missing"), "依赖条目不存在"),
    ("recipes", lambda rows: rows[0]["ingredients"][0].update(quantity=False), "材料标识、数量或重复项有误"),
    ("items", lambda rows: rows[0].update(source_id="missing"), "关联来源不存在"),
    ("items", lambda rows: rows[0].update(edition="DST"), "条目版本与来源不一致"),
    ("items", lambda rows: rows[0].update(status="已验证"), "实机证据缺失"),
    ("sources", lambda rows: rows[0].update(received_on="2027-02-30"), "标题、位置、范围或日期无效"),
    ("strategies", lambda rows: rows[0]["depends_on"].append(rows[0]["id"]), "循环依赖"),
    ("resources", lambda rows: rows.append(rows[0]), "条目标识重复"),
])
def test_audit_detects_broken_knowledge_graph(local_knowledge, group, change, expected):
    edit(local_knowledge, group, change)
    details = audit(local_knowledge)
    assert not details["passed"]
    assert any(expected in issue for issue in details["errors"])
    assert not details["eligible_ds_rog"]


def test_verified_recipe_cannot_use_unverified_ingredients(local_knowledge):
    edit(local_knowledge, "recipes", lambda rows: rows[1].update(status="已验证", evidence=[EVIDENCE]))
    details = audit(local_knowledge)
    assert not details["passed"]
    assert any("craft_axe" in issue and "依赖尚未验证" in issue for issue in details["errors"])


def test_verified_shape_and_dependencies_report_eligible_ids(local_knowledge):
    def verify_items(items):
        for row in items:
            if row["id"] in {"twigs", "flint", "axe"}:
                row.update(status="已验证", evidence=[EVIDENCE])

    edit(local_knowledge, "items", verify_items)
    edit(local_knowledge, "recipes", lambda rows: rows[1].update(status="已验证", evidence=[EVIDENCE]))
    details = audit(local_knowledge)
    assert details["passed"] and details["eligible_ds_rog"] == ["axe", "craft_axe", "flint", "twigs"]


def test_unconfirmed_null_quantity_remains_valid_candidate(local_knowledge):
    edit(local_knowledge, "resources", lambda rows: rows[0]["output"].update(quantity=None))
    details = audit(local_knowledge)
    assert details["passed"] and not details["eligible_ds_rog"]
