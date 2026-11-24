import json
import shutil
from pathlib import Path

import pytest

from atr.errors import ATRError

ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / "docs" / "atr-capability-todo"


@pytest.fixture
def plan_dir(tmp_path: Path) -> Path:
    copied = shutil.copytree(PLAN, tmp_path / "plan")
    for number in range(6, 11):
        (copied / "evidence" / f"ATR-{number:02}.json").unlink(missing_ok=True)
    return copied


def test_todo_reports_pending_capabilities_and_requires_verified_completion(plan_dir: Path) -> None:
    from scripts.validate_capability_todo import audit

    states = audit(plan_dir, PLAN)
    assert states["ATR-01"] == "done"
    assert states["ATR-05"] == "done"
    assert states["ATR-10"] == "todo"
    with pytest.raises(ATRError, match="ATR-10.*todo"):
        audit(plan_dir, PLAN, {"ATR-10"})


def test_todo_rejects_unreviewed_changes_even_when_the_plan_matches_schema(plan_dir: Path) -> None:
    from scripts.validate_capability_todo import audit

    path = plan_dir / "todo.json"
    plan = json.loads(path.read_text(encoding="utf-8"))
    plan["tasks"][5]["cases"][2]["expected"] = "许可无效时仍可以直接重新发送操作。"
    path.write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(ATRError, match="ATR-06.*baseline"):
        audit(plan_dir, PLAN)


def test_todo_rejects_cross_capability_result_and_unresolved_observations(plan_dir: Path) -> None:
    from scripts.validate_capability_todo import audit

    path = plan_dir / "evidence" / "ATR-05.json"
    proof = json.loads(path.read_text(encoding="utf-8"))
    proof["payload"]["result_refs"][0] = (
        "docs/atr-capability-todo/evidence/verification.json:runtime_results/ATR-04"
    )
    path.write_text(json.dumps(proof), encoding="utf-8")
    with pytest.raises(ATRError, match="ATR-05.*result"):
        audit(plan_dir, PLAN)

    proof["payload"]["result_refs"][0] = (
        "docs/atr-capability-todo/evidence/verification.json:runtime_results/ATR-05"
    )
    proof["payload"]["cases"]["A03"]["observed"]["business_record_ref"] = (
        "docs/atr-capability-todo/evidence/verification.json:acceptance/ATR-05/missing"
    )
    path.write_text(json.dumps(proof), encoding="utf-8")
    with pytest.raises(ATRError, match="ATR-05.*missing"):
        audit(plan_dir, PLAN)
