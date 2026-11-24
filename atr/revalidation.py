"""Host review of the pinned artifacts affected by a change."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import ValidationError

from atr.capability_contract import record, validate
from atr.control.authority import TaskContext
from atr.errors import ATRError
from atr.models import Dependency, Json, ReviewReport, canonical

if TYPE_CHECKING:
    from atr.service import Runtime

INDEX = "registry/pinned-dependencies/v1"
RULES = "host/selective-review/v1"


def roots_for(runtime: Runtime, signal: str, changed: str, task: str,
              client_artifacts: dict[str, list[Dependency]]) -> list[Dependency]:
    if signal == "client_change":
        return client_artifacts.get(changed, [])
    if signal == "transient_failure":
        return []
    tool, _, version = changed.partition("@")
    try:
        affected = Dependency(tool_id=tool, version=version)
    except ValidationError as exc:
        raise ATRError("change_reference", "an artifact change requires tool@version") from exc
    if signal == "recurrent_failure":
        observations = runtime.store.rows(
            """SELECT json_extract(result,'$.error_code') AS error FROM runs
                WHERE tool_id=? AND version=? AND task=? AND parent IS NULL
                    AND review_run=0 AND finished IS NOT NULL
                ORDER BY finished DESC,rowid DESC LIMIT 2""",
            (tool, version, task),
        )
        if (len(observations) != 2 or observations[0] != observations[1]
                or observations[0]["error"] not in ("output_contract", "behavior_contract")):
            return []
    return [affected]


def revalidate(runtime: Runtime, envelope: Json, context: TaskContext,
               client_artifacts: dict[str, list[Dependency]]) -> Json:
    payload = validate(8, "request", envelope)["payload"]
    task = context.root_task_id
    runtime.control.authenticate(context, payload["root_budget_ref"])
    if payload["index_ref"] != INDEX or payload["rules_ref"] != RULES:
        raise ATRError("revalidation_policy", "review index and rules must match the host policy")
    key = (task, payload["change_id"])
    binding = canonical([envelope, {
        name: [artifact.model_dump(mode="json") for artifact in artifacts]
        for name, artifacts in client_artifacts.items() if name == payload["changed_ref"]
    }])
    with runtime.store.transaction() as db:
        saved = db.execute(
            "SELECT request,result FROM revalidations WHERE task=? AND change_id=?", key,
        ).fetchone()
        if saved:
            if saved["request"] != binding:
                raise ATRError("change_conflict", "change identity is already bound")
            if not saved["result"]:
                raise ATRError("revalidation_pending", "change already has a running or uncertain review")
            return validate(8, "result", json.loads(saved["result"]))
        roots = roots_for(runtime, payload["signal"], payload["changed_ref"], task, client_artifacts)
        targets = runtime.lifecycle.revalidation_targets(
            roots, include_roots=payload["signal"] != "dependency_change",
        )
        db.execute("INSERT INTO revalidations(task,change_id,request) VALUES (?,?,?)", (*key, binding))
    case_refs: list[str] = []
    details: list[Json] = []
    held = len(targets) > 100
    for target in targets[:100] if not held else ():
        try:
            report = runtime._tool_review(target.tool_id, target.version, context=context, diagnostic=True)
        except ATRError as exc:
            held = True
            details.append({"artifact": target.model_dump(mode="json"), "reason": exc.code})
            continue
        assert isinstance(report, ReviewReport)
        details.append(report.model_dump(mode="json", exclude={"checked_at"}))
        case_refs.extend(item["run_id"] for item in report.evidence)
        held |= not report.passed
        if len(case_refs) >= 100:
            held = True
            break
    result = record(8, "result", {
        "action": "hold" if held else ("replay" if targets else "no_action"),
        "change_id": key[1], "affected_versions": [target.model_dump(mode="json") for target in targets[:100]],
        "case_refs": case_refs[:100], "decision_ref": f"revalidation/{uuid4().hex}",
        "host_approval_ref": None,
    })
    with runtime.store.transaction() as db:
        db.execute("UPDATE revalidations SET result=?,details=? WHERE task=? AND change_id=?",
                   (canonical(result), canonical(runtime.redactor.data(details)), *key))
    return result
