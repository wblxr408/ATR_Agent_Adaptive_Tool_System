"""Compare client migration results against host-owned quality and cost criteria."""

from __future__ import annotations

import math
from collections.abc import Sequence
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from atr.capability_contract import record, validate
from atr.errors import ATRError
from atr.models import Json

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
