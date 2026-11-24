"""Host-only typed delivery over the existing run and authorization tables."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from atr.capability_contract import record, validate
from atr.control.authority import TaskContext
from atr.errors import ATRError
from atr.models import ExecuteRequest, ExecutionResult, Json

if TYPE_CHECKING:
    from atr.service import Runtime

EffectLookup = Callable[[str, str, Json], tuple[str, int] | None]


def deliver(runtime: Runtime, envelope: Json, approved: ExecuteRequest, context: TaskContext,
            lookup: EffectLookup | None) -> Json:
    payload = validate(6, "request", envelope)["payload"]
    binding = payload["binding"]
    operation = str(binding["authorization_ref"])
    business_key = str(binding["business_key"])
    target = str(payload["effect_target_ref"])
    action = payload["action"]

    def reply(status: str, run_ref: str, count: int | None, receipt: str) -> Json:
        return record(6, "result", {
            "status": status, "business_key": business_key, "run_ref": run_ref,
            "effect_count": count, "requires_manual_reconcile": count is None,
            "replay_allowed": False, "receipt_ref": receipt,
        })

    def reject(reason: str) -> Json:
        return reply("rejected", operation, 0, f"rejected/{reason}/{operation}")

    try:
        task = runtime.control.authenticate(context, approved.root_task_id)
        rule = runtime.control.operation(context, approved)
        authority = runtime.store.one(
            "SELECT business_key FROM operation_authority WHERE id=? AND task=?",
            (operation, context.root_task_id),
        )
        program = approved.program
        if program is None and approved.tool_id and approved.version:
            program, _ = runtime.registry.program(approved.tool_id, approved.version)
    except ATRError as exc:
        return reject(exc.code)
    if (not authority or not program or approved.operation_id != operation
            or authority["business_key"] != business_key
            or binding["root_task_id"] != context.root_task_id
            or binding["scope_ref"] != context.root_task_id
            or binding["input_ref"] != runtime.control.payload(approved)
            or datetime.fromisoformat(binding["deadline"]) != datetime.fromtimestamp(task["expires"], UTC)
            or binding["artifact"] != {"tool_id": program.manifest.id,
                                       "version": program.manifest.version}):
        return reject("binding_mismatch")
    manifest = program.manifest
    external = manifest.side_effect == "external_write"
    if external:
        if (len(rule.adapter_calls) != 1 or rule.adapter_calls[0].capability != target
                or rule.adapter_calls[0].max_calls != 1
                or rule.expected_changes):
            return reject("effect_target_mismatch")
    elif target != manifest.id:
        return reject("effect_target_mismatch")

    row = runtime.store.one(
        "SELECT id,result,finished FROM runs WHERE task=? AND operation=? AND parent IS NULL",
        (context.root_task_id, operation),
    )
    if row is None:
        if action != "first_delivery":
            return reject("delivery_not_observed")
        run = runtime.execute(approved, context=context)
        if not run.run_id:
            return reject(run.error_code or "execution_rejected")
    else:
        run = ExecutionResult.model_validate_json(row["result"])
    run_id = run.run_id
    saved = runtime.store.one("SELECT * FROM effect_resolutions WHERE root_run=?", (run_id,))
    if saved:
        return reply("deduped" if saved["effects"] else "verified_no_effect",
                     run_id, int(saved["effects"]), str(saved["receipt"]))
    if run.status == "running":
        return reply("unknown_effect", run_id, None, f"pending/{run_id}")
    dispatched = runtime.store.one(
        "SELECT 1 AS found FROM effect_dispatches WHERE root_run=? AND target=?", (run_id, target),
    )
    if run.status == "succeeded":
        if external and dispatched:
            count = 1
        elif manifest.side_effect == "workspace_write":
            count = int(bool(rule.expected_changes))
        else:
            count = 0
        return reply("deduped" if row else "applied", run_id, count, f"run/{run_id}")
    uncertain = external or run.error_code == "interrupted_unknown_effects"
    if not uncertain:
        return reply("verified_no_effect", run_id, 0, f"run/{run_id}")
    if action != "reconcile" or not external or lookup is None:
        return reply("unknown_effect", run_id, None, f"pending/{run_id}")
    observation = lookup(target, business_key, approved.inputs)
    if observation is None:
        return reply("unknown_effect", run_id, None, f"pending/{run_id}")
    receipt, count = observation
    if (type(count) is not int or count not in (0, 1)
            or payload["effect_receipt_ref"] not in (None, receipt)):
        raise ATRError("effect_receipt", "independent receipt does not resolve this effect")
    result = reply("deduped" if count else "verified_no_effect", run_id, count, receipt)
    with runtime.store.transaction() as db:
        db.execute("INSERT OR IGNORE INTO effect_resolutions VALUES (?,?,?,?)",
                   (run_id, target, receipt, count))
        confirmed = db.execute(
            "SELECT receipt,effects FROM effect_resolutions WHERE root_run=?", (run_id,),
        ).fetchone()
        if (confirmed["receipt"], confirmed["effects"]) != (receipt, count):
            raise ATRError("effect_receipt", "a different receipt already resolved this effect")
    return result
