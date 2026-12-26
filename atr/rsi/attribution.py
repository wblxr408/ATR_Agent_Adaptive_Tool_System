"""Deterministic diagnostics over host traces, labelled routes and paired costs."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from itertools import zip_longest
from typing import Any

from atr.models import Json, Program
from atr.rsi.contracts import DiagnosticSignature


def references(value: Any) -> Iterator[tuple[str, str]]:
    """Match the singleton reference objects interpreted by Runtime._resolve."""
    if isinstance(value, dict):
        if len(value) == 1:
            key, path = next(iter(value.items()))
            if key in {"$input", "$step"} and isinstance(path, str):
                yield key, path
                return
        for child in value.values():
            yield from references(child)
    elif isinstance(value, list):
        for child in value:
            yield from references(child)


def extract_data_dependencies(program: Program) -> dict[str, set[str]]:
    """Input nodes retain their path. Step nodes name the producer of the output."""
    result: dict[str, set[str]] = {}
    for step in program.manifest.steps:
        deps: set[str] = set()
        for key, path in references(step.inputs):
            if key == "$input":
                deps.add(f"$input.{path}" if path else "$input")
            elif path:
                deps.add(path.partition(".")[0])
            else:
                deps.update(result)  # a reference to the entire previous output mapping
        result[step.name] = deps
    return result


def find_first_divergent_step(
    baseline_trace: Sequence[Json], candidate_trace: Sequence[Json],
) -> str | None:
    for left, right in zip_longest(baseline_trace, candidate_trace):
        step = (left or {}).get("step") or (right or {}).get("step")
        if not left or not right or left.get("step") != right.get("step"):
            return step
        if left.get("error") != right.get("error") or left.get("status") != right.get("status"):
            return step
        if left.get("output_ref", left.get("output")) != right.get("output_ref", right.get("output")):
            return step
    return None


def attribute_failure(
    program: Program, trace: Sequence[Json], error_code: str | None = None, *,
    expected_vs_actual: Json | None = None, routing_context: Json | None = None,
    cost_delta: Json | float | None = None,
) -> DiagnosticSignature:
    failed = next((item for item in trace if item.get("error")), {})
    comparison = expected_vs_actual or {}
    step = failed.get("step") or comparison.get("step")
    route = routing_context or {}
    codes = {error_code, *(entry.get("error") for entry in trace)}
    code = failed.get("error") or error_code
    diagnosis = DiagnosticSignature(
        cause="unknown", subtype="unknown", artifact_id=program.manifest.id,
        version=program.manifest.version, step=step, phrase=route.get("phrase", route.get("query")),
        evidence_runs=[item["run_id"] for item in trace if item.get("run_id")],
    )
    if codes & {"permission_denied", "permission_escalation", "authorization_denied", "denied"}:
        diagnosis.cause, diagnosis.subtype = "authorization", "denied"
        return diagnosis
    expected = route.get("expected", route.get("should_match"))
    actual = route.get("actual", route.get("matched"))
    if route.get("missing_inputs"):
        diagnosis.cause, diagnosis.subtype = "retrieval", "missing_precondition"
        diagnosis.allowed_operators = ["require_input", "DEFER"]
        return diagnosis
    if route.get("eligible", True) and isinstance(expected, bool) and isinstance(actual, bool):
        if expected != actual:
            diagnosis.cause = "retrieval"
            diagnosis.subtype = "false_negative" if expected else "false_positive"
            diagnosis.allowed_operators = [
                "add_trigger" if expected else "add_exclusion", "refine_trigger"]
            return diagnosis
    if cost_delta is not None:
        metrics = cost_delta if isinstance(cost_delta, dict) else {"cost": cost_delta}
        if metrics.get("quality_delta", 0) <= 0 and any(
            metrics.get(k, 0) > 0 for k in ("cost", "cost_usd", "latency_ms", "wire_bytes",
                                            "tool_calls", "model_calls")
        ):
            diagnosis.cause, diagnosis.subtype = "retrieval", "negative_roi"
            diagnosis.allowed_operators = ["DIRECT"]
            return diagnosis
    if code in {"environment_mismatch", "dependency_unavailable", "task_expired"}:
        diagnosis.cause, diagnosis.subtype = "environment", "stale"
        diagnosis.allowed_operators = ["revalidate"]
        return diagnosis
    if code in {"workflow_input", "input_binding", "missing_input"} or comparison.get("binding"):
        diagnosis.subtype = "input_binding"
        diagnosis.allowed_operators = ["rebind_input"]
        if not step and len(trace) < len(program.manifest.steps):
            diagnosis.step = program.manifest.steps[len(trace)].name
    elif code in {"schema_mismatch", "input_contract", "output_contract", "schema_validation"}:
        diagnosis.subtype = "schema_mismatch"
        diagnosis.allowed_operators = ["rebind_input", "apply_constraints"]
    elif code in {"transform_error", "behavior_contract", "native_exit"} or (
        "expected" in comparison and comparison["expected"] != comparison.get("actual")
    ):
        diagnosis.subtype = "transform_error"
        diagnosis.allowed_operators = ["rebind_input"]
    else:
        seen = set()
        for entry in trace:
            key = (entry.get("tool"), entry.get("version"), entry.get("input_id"))
            if code == "redundant_call" or (all(key) and key in seen):
                diagnosis.step = step or entry.get("step")
                diagnosis.subtype = "redundant_call"
                diagnosis.allowed_operators = ["remove_step"]
                break
            seen.add(key)
    if diagnosis.subtype != "unknown":
        diagnosis.cause = "tool"
    return diagnosis
