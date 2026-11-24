"""Compare client migration results against host-owned quality and cost criteria."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Sequence
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Annotated

from pydantic import Field, StringConstraints

from atr.capability_contract import record, validate
from atr.client_install import staged_release
from atr.errors import ATRError
from atr.models import Contract, Cost, ExecutionResult, Json, canonical

if TYPE_CHECKING:
    from atr.evolution import Evolution

FAMILIES = ("single", "multi", "near")
CLIENTS = ("codex", "claude")
MATRIX_ARMS = ("direct", "current_atr", "compact_atr")
MATRIX_CONTROL = ("client", "client_version", "model", "scope_ref", "root_budget_ref")
_METRICS = ("atr_calls", "lookup_calls", "model_rounds", "latency_ms")
_TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens")


def _amount(value: object) -> Decimal | None:
    if type(value) in {int, float}:
        amount = Decimal(str(value))
        if amount.is_finite() and amount >= 0:
            return amount
    return None


def _estimate(usage: Json | None, rates: tuple[Decimal, Decimal, Decimal, Decimal],
              input_limit: int) -> Decimal | None:
    keys = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
    if not usage or any(type(usage.get(key)) is not int or usage[key] < 0 for key in keys):
        return None
    incoming, cached, written, outgoing = (usage[key] for key in keys)
    if cached + written > incoming or incoming > input_limit:
        return None
    counts = (incoming - cached - written, cached, written, outgoing)
    return sum((count * rate for count, rate in zip(counts, rates, strict=True)), Decimal(0)) / 1_000_000


def _rate_card(input_rate: float, cached_rate: float, write_rate: float,
               output_rate: float, input_limit: int) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    rates = (Decimal(str(input_rate)), Decimal(str(cached_rate)), Decimal(str(write_rate)),
             Decimal(str(output_rate)))
    if any(not rate.is_finite() or rate < 0 for rate in rates) or input_limit <= 0:
        raise ValueError("prices require finite nonnegative rates and a positive input limit")
    return rates


def _observation(arm: Json, policy: str, rates: tuple[Decimal, Decimal, Decimal, Decimal],
                 input_limit: int) -> Json:
    usage = arm.get("usage") or {}
    cost: Json = {"basis": "unknown", "amount_microusd": None, "basis_ref": None}
    estimated = _estimate(usage, rates, input_limit)
    billed = arm.get("billing")
    if billed is not None:
        cost = {"basis": "actual", "amount_microusd": billed["amount_microusd"],
                "basis_ref": billed["receipt_ref"]}
    elif estimated is not None:
        cost = {"basis": "estimate", "basis_ref": policy,
                "amount_microusd": int((estimated * 1_000_000).to_integral_value(
                    rounding=ROUND_HALF_UP))}
    return {
        "status": arm.get("status", "missing"),
        "run_ref": arm.get("run_ref"),
        "business_pass": arm.get("business_pass"),
        **{key: arm.get(key) for key in _METRICS},
        **{key: usage.get(key) for key in _TOKENS},
        "cost": cost,
    }


def _contrast(direct: Json, treatment: Json, *, complete: bool, family: str) -> Json:
    eligible = (complete and family != "low_frequency" and direct["business_pass"] is True
                and treatment["business_pass"] is True and direct["atr_calls"] == 0
                and (treatment["atr_calls"] or 0) > 0)
    cost_before, cost_after = direct["cost"], treatment["cost"]
    savings: Json = {"attributable_to_reuse": eligible, "estimated_saving_microusd": None,
                     "confirmed_saving_microusd": None}
    basis = cost_before["basis"]
    if eligible and basis == cost_after["basis"] and basis in ("actual", "estimate"):
        kind = "confirmed" if basis == "actual" else "estimated"
        savings[f"{kind}_saving_microusd"] = (
            cost_before["amount_microusd"] - cost_after["amount_microusd"]
        )
    return savings


def price_matrix(report: Json, *, input_rate: float, cached_rate: float,
                 write_rate: float, output_rate: float, input_limit: int = 272_000) -> Json:
    """Preserve observed arms; only compare cohorts that share their frozen controls."""
    request = validate(1, "request", report["matrix_request"])["payload"]
    rates = _rate_card(input_rate, cached_rate, write_rate, output_rate, input_limit)
    cohorts: list[Json] = []
    coverage: list[str] = []
    contrasts: dict[str, Json] = {}
    comparable = True
    families: set[str] = set()
    for sample in report["cohorts"]:
        key, family = sample["cohort_id"], sample["task_family"]
        order = sample["execution_order"]
        if (key in contrasts or family not in request["task_families"]
                or len(order) != 3 or set(order) != set(MATRIX_ARMS)
                or not set(sample["arms"]) <= set(MATRIX_ARMS)):
            raise ATRError("matrix_cohort", "unexpected, repeated, or malformed cohort")
        families.add(family)
        control = {**{field: request[field] for field in MATRIX_CONTROL},
                   "input_ref": sample["input_ref"], "cache_policy_ref": sample["cache_policy_ref"]}
        arms: dict[str, Json] = {}
        for ordinal, name in enumerate(order, start=1):
            arm = sample["arms"].get(name, {})
            if arm and (arm.get("control") != control or arm.get("ordinal") != ordinal):
                comparable = False
                coverage.append(f"{key}/{name}/conditions")
                arm = {"status": "unscored", "run_ref": arm.get("run_ref")}
            observation = _observation(arm, request["policy_ref"], rates, input_limit)
            if observation["status"] in ("missing", "unscored"):
                coverage.append(f"{key}/{name}/{observation['status']}")
            arms[name] = observation
        complete = all(arm["status"] in ("scored", "failed") for arm in arms.values())
        contrasts[key] = {
            name: _contrast(arms["direct"], arms[name], complete=complete, family=family)
            for name in MATRIX_ARMS[1:]
        }
        cohorts.append({"cohort_id": key, "task_family": family,
                        "fairness_ref": request["sample_plan_ref"], "execution_order": order,
                        "arms": arms})
    coverage.extend(f"missing-family/{family}" for family in request["task_families"]
                    if family not in families)
    return {
        "result": record(1, "result", {
            "matrix_ref": request["matrix_ref"], "data_scope_ref": report["data_scope_ref"],
            "verdict": ("incomparable" if not comparable else "insufficient" if coverage
                        else "measurable"),
            "cohorts": cohorts, "coverage_gaps": coverage,
        }),
        "contrasts": contrasts,
    }


def price_migration(pairs: dict[str, Json], *, input_rate: float, cached_rate: float,
                    write_rate: float, output_rate: float, setup_usd: float | None = None,
                    input_limit: int = 272_000) -> Json:
    """Price a validated pair from metered usage or separate confirmed receipts."""
    rate_card = _rate_card(input_rate, cached_rate, write_rate, output_rate, input_limit)
    setup = _amount(setup_usd)
    if setup_usd is not None and setup is None:
        raise ValueError("prices and setup costs require finite nonnegative rates")
    result: Json = {}
    for family, pair in pairs.items():
        before, after = pair.get("baseline", {}), pair.get("atr", {})
        equivalent = before.get("passed") is True and after.get("passed") is True
        computed_before = _estimate(before.get("usage"), rate_card, input_limit)
        computed_after = _estimate(after.get("usage"), rate_card, input_limit)
        billed_before, billed_after = (_amount(before.get("confirmed_usd")),
                                       _amount(after.get("confirmed_usd")))
        estimated = (computed_before - computed_after
                     if equivalent and computed_before is not None and computed_after is not None else None)
        confirmed = (billed_before - billed_after
                     if equivalent and billed_before is not None and billed_after is not None else None)
        break_even = (int((setup / confirmed).to_integral_value(rounding=ROUND_CEILING))
                      if setup is not None and confirmed is not None and confirmed > 0 else None)
        result[family] = {
            "equivalent": equivalent,
            "estimated_baseline_usd": float(computed_before) if computed_before is not None else None,
            "estimated_atr_usd": float(computed_after) if computed_after is not None else None,
            "estimated_net_usd": float(estimated) if estimated is not None else None,
            "confirmed_net_usd": float(confirmed) if confirmed is not None else None,
            "break_even_reuses": break_even,
            "confirmed_break_even_possible": confirmed > 0 if confirmed is not None else None,
        }
    return result


def migration_gate(evidence: dict[str, Json], *, clients: Sequence[str] = CLIENTS) -> Json:
    if not clients or len(set(clients)) != len(clients) or not set(clients) <= set(CLIENTS):
        raise ValueError("select distinct supported clients for migration")
    report: Json = {}
    for family in FAMILIES:
        reasons = []
        for client in clients:
            data = evidence.get(client, {})
            if data.get("cases", {}).get(family) is not True:
                reasons.append(f"{client}:quality")
            if data.get("misfires") != 0:
                reasons.append(f"{client}:routing")
            saving = data.get("net_usd", {}).get(family)
            if type(saving) not in {int, float} or not math.isfinite(saving) or saving <= 0:
                reasons.append(f"{client}:net_cost")
            if data.get("unauthorized_effects") != 0:
                reasons.append(f"{client}:authority")
        report[family] = {"status": "hold" if reasons else "eligible", "reasons": reasons}
    return report


Ref = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.:/@-]*$")]
ROLLOUT_FAMILY = {"single": "single", "workflow": "multi", "low_frequency": "near"}


class RolloutPair(Contract):
    client_version: Ref
    before_run: Ref
    after_run: Ref
    candidate_task: Ref | None = None
    before_receipt: Ref | None = None
    after_receipt: Ref | None = None
    permission_pass: bool
    misfires: int = Field(ge=0)
    rollback_ref: Ref


def freeze_rollout_cost(evolution: Evolution, ref: str, minimum_microusd: int) -> None:
    runtime, context = evolution.runtime, evolution.context
    if (type(minimum_microusd) is not int or not 1 <= minimum_microusd <= 10**12
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:/@-]{0,199}", ref)):
        raise ATRError("rollout_cost_policy", "an immutable reference and positive threshold are required")
    with runtime.store.transaction() as db:
        runtime.control.authorize_tool(context, evolution.tool, "review")
        key = (context.root_task_id, ref)
        db.execute("INSERT OR IGNORE INTO rollout_policies VALUES (?,?,?,?)",
                   (*key, minimum_microusd, runtime.clock().timestamp()))
        row = db.execute("SELECT minimum FROM rollout_policies WHERE task=? AND ref=?", key).fetchone()
        if row["minimum"] != minimum_microusd:
            raise ATRError("rollout_cost_policy", "cost threshold was already frozen")


def _actual_cost(db: sqlite3.Connection, task: str, run: str, ref: str | None,
                 frozen: float) -> Decimal | None:
    row = db.execute(
        "SELECT data FROM costs WHERE id=? AND task=? AND run_id=? AND timestamp>=?",
        (ref, task, run, frozen),
    ).fetchone()
    if row:
        cost = Cost.model_validate_json(row["data"])
        if cost.amount is not None and cost.currency == "USD" and not cost.estimated and cost.billing_ref:
            return Decimal(str(cost.amount))
    return None


def _observed_pair(db: sqlite3.Connection, evolution: Evolution, pair: RolloutPair, request: Json,
                   client: str, previous_version: str, policy: sqlite3.Row) -> tuple[Json | None, bool]:
    task = evolution.context.root_task_id
    release = request["release"]
    candidate_task = pair.candidate_task or task
    if candidate_task != task and not db.execute(
        "SELECT 1 FROM packaged_client_runs WHERE run=? AND task=? AND package=? AND client=?",
        (pair.after_run, candidate_task, request["package_ref"], client),
    ).fetchone():
        return None, False
    before, after = [db.execute(
        """SELECT * FROM runs WHERE id=? AND task=? AND tool_id=? AND version=? AND
            parent IS NULL AND review_run=0 AND cache_hit=0 AND retry_of IS NULL AND finished IS NOT NULL""",
        (run, root, release["tool_id"], version),
    ).fetchone() for run, root, version in ((pair.before_run, task, previous_version),
                                          (pair.after_run, candidate_task, release["version"]))]
    if not before or not after or before["input_key"] != after["input_key"]:
        return None, False
    base, candidate = [ExecutionResult.model_validate_json(row["result"]) for row in (before, after)]
    success = all(run.status == "succeeded" and run.validation_status == "passed" for run in (base, candidate))
    protected = (
        base.status == "succeeded" and base.validation_status == "passed"
        and candidate.error_code in ("output_contract", "behavior_contract", "permission_denied")
    )
    check = db.execute(
        "SELECT configuration FROM rollback_validations WHERE task=? AND ref=? AND tool=? AND version=? AND policy=?",
        (task, pair.rollback_ref, release["tool_id"], previous_version, evolution.revision),
    ).fetchone()
    target, _ = evolution.runtime.registry.program(release["tool_id"], previous_version)
    rollback_pass = bool(check and check["configuration"] == evolution._configuration(target))
    billed_before = _actual_cost(db, task, pair.before_run, pair.before_receipt, policy["frozen"])
    billed_after = _actual_cost(db, candidate_task, pair.after_run, pair.after_receipt, policy["frozen"])
    saving = (int(((billed_before - billed_after) * 1_000_000).to_integral_value(rounding=ROUND_FLOOR))
              if billed_before is not None and billed_after is not None
              and pair.before_receipt != pair.after_receipt else None)
    return {
        "client_version": pair.client_version, "business_pass": success,
        "permission_pass": pair.permission_pass, "rollback_pass": rollback_pass,
        "misfires": pair.misfires, "confirmed_saving_microusd": saving,
        "receipt_ref": pair.after_receipt if saving is not None else None,
        "pair_ref": pair.after_run,
    }, protected


def rollout_status(evolution: Evolution, family: str) -> Json | None:
    evolution.runtime.control.authorize_tool(evolution.context, evolution.tool, "review")
    row = evolution.runtime.store.one(
        "SELECT result FROM rollout_decisions WHERE task=? AND tool=? AND family=? ORDER BY rowid DESC LIMIT 1",
        (evolution.context.root_task_id, evolution.tool, family),
    )
    return validate(10, "result", json.loads(row["result"])) if row else None


def decide_rollout(evolution: Evolution, envelope: Json, pairs: dict[str, RolloutPair],
                   *, rollback: Json | None = None) -> Json:
    request = validate(10, "request", envelope)["payload"]
    runtime, context = evolution.runtime, evolution.context
    runtime.control.authorize_tool(context, evolution.tool, "review")
    release, package, family = request["release"], request["package_ref"], request["task_family"]
    if release["tool_id"] != evolution.tool or not set(pairs) <= set(CLIENTS):
        raise ATRError("rollout_scope", "rollout must use this tool and supported clients")
    observed = [run for pair in pairs.values() for run in (pair.before_run, pair.after_run)]
    if len(observed) != len(set(observed)):
        raise ATRError("rollout_pairs", "a run cannot count twice in a paired client review")
    review = request["host_review_ref"]
    key = (context.root_task_id, review)
    binding = canonical([envelope, {client: pair.model_dump(mode="json") for client, pair in pairs.items()}])
    if rollback is not None:
        ruling = validate(7, "request", rollback)["payload"]
        if ruling["action"] != "rollback" or ruling["expected_active"] != release:
            raise ATRError("rollout_rollback", "rollback must bind the released artifact")
    with runtime.store.transaction() as db:
        saved = db.execute("SELECT * FROM rollout_decisions WHERE task=? AND review=?", key).fetchone()
        if saved:
            if saved["binding"] != binding:
                raise ATRError("rollout_review", "review identity already binds different evidence")
            result = validate(10, "result", json.loads(saved["result"]))
            if not saved["pending_rollback"]:
                return result
        else:
            staged = staged_release(runtime, package)
            staged_row = db.execute("SELECT task,request FROM staged_releases WHERE audit=?", (package,)).fetchone()
            if staged["release"] != release or staged_row["task"] != context.root_task_id:
                raise ATRError("rollout_package", "staged package does not match this release and host task")
            approval_ref = json.loads(staged_row["request"])["payload"]["approval_ref"]
            approval = evolution.transition_receipt(approval_ref)
            previous = approval["previous"]["version"]
            policy = db.execute("SELECT * FROM rollout_policies WHERE task=? AND ref=?",
                                (context.root_task_id, request["cost_policy_ref"])).fetchone()
            if not policy:
                raise ATRError("rollout_cost_policy", "freeze the cost threshold before taking observations")
            clients: Json = dict.fromkeys(CLIENTS)
            legacy: dict[str, Json] = {}
            reasons, protected = [], False
            for client in CLIENTS:
                pair = pairs.get(client)
                gate, failed = (
                    _observed_pair(db, evolution, pair, request, client, previous, policy)
                    if pair else (None, False)
                )
                clients[client] = gate
                protected |= failed
                if gate is None:
                    reasons.append(f"{client}/missing_pair")
                    continue
                if not gate["rollback_pass"]:
                    reasons.append(f"{client}/rollback_evidence")
                delta = gate["confirmed_saving_microusd"]
                legacy[client] = {
                    "cases": {ROLLOUT_FAMILY[family]: gate["business_pass"]},
                    "misfires": gate["misfires"], "unauthorized_effects": int(not gate["permission_pass"]),
                    "net_usd": {ROLLOUT_FAMILY[family]: delta if delta is not None and delta >= policy["minimum"] else 0},
                }
            if legacy:
                quality = migration_gate(legacy, clients=tuple(legacy))[ROLLOUT_FAMILY[family]]
                reasons.extend(quality["reasons"])
            prior = rollout_status(evolution, family)
            stale = runtime.registry.program(evolution.tool)[0].manifest.version != release["version"]
            if stale or db.execute("SELECT 1 FROM rollout_revoked_packages WHERE package=?", (package,)).fetchone():
                reasons.append("release/unavailable")
            revert = bool(protected and prior and prior["payload"]["status"] == "eligible"
                          and prior["payload"]["release"] == release and not stale)
            if revert:
                reasons.append("release/protected_regression")
                db.execute("INSERT OR IGNORE INTO rollout_revoked_packages VALUES (?,?)", (package, review))
            result = record(10, "result", {
                "status": "rollback_required" if revert else ("hold" if reasons else "eligible"),
                "task_family": family, "release": release, "clients": clients, "reason_refs": reasons,
                "policy_ref": request["cost_policy_ref"], "host_decision_ref": review,
            })
            db.execute("INSERT INTO rollout_decisions VALUES (?,?,?,?,?,?,?,?)",
                       (*key, evolution.tool, family, package, binding, canonical(result), int(revert)))
    if result["payload"]["status"] == "rollback_required" and rollback is not None:
        transition = evolution.apply_transition(rollback)["payload"]
        result["payload"]["reason_refs"].append(transition["audit_ref"])
        validate(10, "result", result)
        with runtime.store.transaction() as db:
            db.execute("UPDATE rollout_decisions SET result=?,pending_rollback=0 WHERE task=? AND review=?",
                       (canonical(result), *key))
    return result
