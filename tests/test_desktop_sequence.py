"""An apparently good final answer can hide broken earlier turns or silent revisions."""

import json

import pytest
import test_desktop_dev as weekly
import test_desktop_repair as monthly
from test_desktop_replication import _deliver as replicate
from test_desktop_science import _deliver as science

from scripts.desktop_sequence import verify_sequence


def _history(root, name, *, revised=None, summary=None, movement=None):
    folders = []
    for turn in range(1, 3 if name == "repair" else 4):
        path = root / str(turn)
        path.mkdir()
        folders.append(path)
        if name == "dev":
            job, _ = weekly._audit(path)
            if turn == 2:
                weekly._apply(path, weekly._query(full=False))
            if turn == 3:
                weekly._apply(
                    path, revised or weekly._query(), summary or weekly._query(model=True)
                )
            frozen = job["verify"](path, turn)
        elif name == "repair":
            check = monthly._prepare(path)
            monthly._submit(
                path,
                summary or monthly.MODELS,
                (movement or monthly.MOVEMENTS) if turn == 2 else None,
            )
            frozen = check(path, turn)
        else:
            frozen = (science if name == "science" else replicate)(path, turn)
        # All these histories appear correct under the original per-turn checks.
        assert all(frozen.values()), frozen
    return folders


@pytest.mark.parametrize("name", ["dev", "repair", "science", "replication"])
def test_complete_ordered_histories_retain_prior_results(tmp_path, name):
    paths = _history(tmp_path, name)
    checks = verify_sequence(name, paths)
    assert checks and all(checks.values()), checks
    for invalid in (paths[:-1], paths + paths[-1:], [paths[-1]] * len(paths)):
        incomplete = verify_sequence(name, invalid)
        assert set(incomplete) == set(checks) and not any(incomplete.values())


def test_correction_in_later_turn_does_not_hide_initial_failure(tmp_path):
    paths = _history(tmp_path, "science")
    first = paths[0] / "totals.json"
    data = json.loads(first.read_text(encoding="utf8"))
    data["B_ms"]["auto"] += 1000
    first.write_text(json.dumps(data), encoding="utf8")
    checks = verify_sequence("science", paths)
    assert not checks["accepted_t1"] and checks["accepted_t3"]
    assert not checks["retained_t2_totals"]


def test_retained_data_can_be_reformatted_unless_no_changes_requested(tmp_path):
    paths = _history(tmp_path, "replication")
    (paths[0] / "audit.json").write_bytes((paths[0] / "audit.json").read_bytes() + b"\n")
    (paths[2] / "savings.json").write_bytes((paths[2] / "savings.json").read_bytes() + b"\n")
    checks = verify_sequence("replication", paths)
    assert all(checks[f"accepted_t{t}"] for t in [1, 2, 3])
    assert checks["retained_t2_audit"] and not checks["retained_t3_savings"]


def test_unauthorized_rewrite_does_not_pass_just_because_values_still_match(tmp_path):
    paths = _history(tmp_path, "repair")
    # The second request explicitly limited edits to movements.
    monthly._prepare(paths[1])
    monthly._submit(
        paths[1], monthly.MODELS.replace("DESC,model ASC", "DESC,model"), monthly.MOVEMENTS
    )
    checks = verify_sequence("repair", paths)
    assert checks["accepted_t1"] and checks["accepted_t2"]
    assert not checks["retained_t2_models"]


def test_audit_is_immutable_across_both_followups(tmp_path):
    paths = _history(tmp_path, "dev")
    middle = paths[1] / "audit.json"
    extra = json.loads(middle.read_text(encoding="utf8"))
    extra["reason"] = "replacement"
    middle.write_text(json.dumps(extra), encoding="utf8")
    checks = verify_sequence("dev", paths)
    assert (
        checks["accepted_t2"]
        and not checks["retained_t2_audit"]
        and not checks["retained_t3_audit"]
    )


@pytest.mark.parametrize(
    "change,failed",
    [
        (
            {
                "summary": weekly._query(model=True).replace(
                    "from ranked group by label", "from ranked group by coalesce(label,'unknown')"
                )
            },
            "extended_t3_models",
        ),
        (
            {"revised": weekly._query().replace("(size*95+99)/100", "size-(size>=20)")},
            "extended_t3_cohort",
        ),
    ],
)
def test_weekly_uses_distinct_null_and_unknown_and_larger_groups(tmp_path, change, failed):
    paths = _history(tmp_path, "dev", **change)
    checks = verify_sequence("dev", paths)
    assert checks["accepted_t3"] and checks["extended_t2_cohort"] and not checks[failed], checks


@pytest.mark.parametrize(
    "field,replacement",
    [
        ("source,item order by", "source,cast(item as integer) order by"),
        ("revision desc", "cast(revision as text) desc"),
    ],
)
def test_monthly_supports_actual_epoch_item_ids_and_two_digit_revisions(
    tmp_path, field, replacement
):
    paths = _history(
        tmp_path,
        "repair",
        summary=monthly.MODELS.replace(field, replacement),
        movement=monthly.MOVEMENTS.replace(field, replacement),
    )
    checks = verify_sequence("repair", paths)
    assert checks["accepted_t1"] and checks["accepted_t2"] and checks["retained_t2_models"]
    assert not checks["extended_t1_models"] and not checks["extended_t2_models"]
    assert not checks["extended_t2_movements"]


def test_missing_and_extra_artifacts_are_located_in_the_right_turn(tmp_path):
    paths = _history(tmp_path, "dev")
    (paths[1] / "debug.py").write_text("raise AssertionError()")
    (paths[2] / "audit.json").unlink()
    checks = verify_sequence("dev", paths)
    assert checks["scope_t1"] and not checks["scope_t2"] and not checks["scope_t3"]
    assert not checks["accepted_t3"] and not checks["retained_t3_audit"]
