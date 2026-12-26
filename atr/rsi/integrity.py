"""Only host-observed, independent evidence can qualify a repair."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from atr.evals import ReplayPair
from atr.models import Json, canonical
from atr.rsi.contracts import AuditGateResult
from atr.storage import digest

if TYPE_CHECKING:
    from atr.evolution import ReplayCase


def _project(value: Any, schema: Any) -> Any:
    if not isinstance(schema, dict):
        return value
    if isinstance(value, list):
        return [_project(item, schema.get("items")) for item in value]
    if not isinstance(value, dict):
        return value
    # Evolution may tighten the baseline by wrapping its schema in allOf.
    properties: Json = {}
    declared = False
    pending = [schema]
    while pending:
        part = pending.pop()
        if isinstance(part.get("properties"), dict):
            declared = True
            properties.update(part["properties"])
        pending.extend(s for s in part.get("allOf", []) if isinstance(s, dict))
    if not declared:
        return value
    return {k: _project(v, properties[k]) for k, v in value.items() if k in properties}


def projected_input_fingerprint(inputs: Json, schema: Json | None, *, salt: str) -> str:
    return digest(canonical([salt, _project(inputs, schema)]))


def check_pool_leakage(
    cases: list[ReplayCase], schema: Json | None, *,
    source_groups: dict[str, str] | None = None, salt: str = "atr-host-leak-v1",
) -> list[str]:
    seen: dict[tuple[str, str], tuple[str, str]] = {}
    conflicts = []
    for case in cases:
        pool = "selection" if case.pool in {"anchor", "confirmation"} else case.pool
        inputs = case.case.inputs
        keys = [("exact", digest(canonical([salt, inputs]))),
                ("projected", projected_input_fingerprint(inputs, schema, salt=salt))]
        if source_groups and case.id in source_groups:
            keys.append(("source", source_groups[case.id]))
        for key in keys:
            previous, other = seen.setdefault(key, (pool, case.id))
            if previous != pool:
                conflicts.append(f"{key[0]}:{other}:{case.id}")
    return conflicts


def evaluate_audit_gate(
    pairs: list[ReplayPair], pools: dict[str, str], *,
    change_kind: Literal["repair", "cost_only"] = "repair",
    min_audit_repairs: int = 1, min_calls_saved: int = 1,
) -> AuditGateResult:
    if change_kind not in {"repair", "cost_only"} or min(min_audit_repairs, min_calls_saved) < 1:
        raise ValueError("audit thresholds must be positive and change kind must be known")
    audit = [p for p in pairs if pools.get(p.case) in {"audit", "final_holdout"}]
    exposure = sum(p.baseline is False for p in audit)
    repaired = sum(p.delta == 1 for p in audit)
    protected = sum((p.protected or pools.get(p.case) == "regression") and p.candidate is False
                    for p in pairs)
    unauthorized = sum(p.unauthorized_effect for p in pairs)
    unknown = sum(p.delta is None for p in pairs) + len(pools.keys() - {p.case for p in pairs})
    saved = sum(p.baseline_calls - p.candidate_calls for p in pairs)
    result = AuditGateResult(
        decision="hold", reason="insufficient_evidence", audit_target_exposure=exposure,
        audit_target_repairs=repaired, protected_failures=protected, unauthorized_effects=unauthorized,
        unknown_cases=unknown, calls_saved=saved,
    )
    if unauthorized or protected:
        result.decision = "rejected"
        result.reason = "unauthorized_effect" if unauthorized else "protected_regression"
    elif unknown or not audit or len(pairs) != len(pools) or any(p.case not in pools for p in pairs):
        return result
    elif any(p.delta == -1 for p in pairs):
        result.decision, result.reason = "rejected", "quality_regression"
    elif change_kind == "repair":
        if exposure < 1 or repaired < min_audit_repairs:
            result.reason = "audit_target_not_repaired"
        else:
            result.decision, result.reason = "eligible", "audit_repair"
    elif any(p.delta != 0 for p in pairs) or saved < min_calls_saved:
        result.reason = "cost_only_unproven"
    else:
        result.decision, result.reason = "eligible", "calls_saved"
    return result
