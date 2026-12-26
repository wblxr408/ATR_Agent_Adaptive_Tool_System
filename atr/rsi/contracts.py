"""Data exchanged between the host's offline RSI stages."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from atr.models import Contract

Count = Annotated[int, Field(ge=0)]
Version = Annotated[str, Field(pattern=r"^v[1-9][0-9]*$")]
Name = Annotated[str, Field(min_length=1, max_length=200)]


class DiagnosticSignature(Contract):
    cause: Literal["retrieval", "instruction", "tool", "authorization", "environment", "unknown"]
    subtype: str
    artifact_id: str
    version: str
    issue_id: str | None = None
    step: str | None = None
    phrase: str | None = None
    contract_path: str | None = None
    evidence_runs: list[str] = Field(default_factory=list)
    allowed_operators: list[str] = Field(default_factory=list)
    reproducible: bool = False
    protected: bool = False


class SkillPatchOp(Contract):
    op: Literal["add_trigger", "refine_trigger", "add_exclusion", "require_input",
                "replace_section", "compress_section", "add_parameter_hint"]
    value: str = Field(min_length=1, max_length=32768)
    target: str | None = Field(default=None, min_length=1, max_length=32768)


class SkillDeltaPatch(Contract):
    target: Name
    base_version: Version
    new_version: Version
    operations: list[SkillPatchOp] = Field(min_length=1, max_length=64)
    evidence_refs: list[Name] = Field(min_length=1)


class FitnessVector(Contract):
    fixed_cases: Count = 0
    regressions: Count = 0
    protected_failures: Count = 0
    unknown_cases: Count = 0
    unauthorized_effects: Count = 0
    latency_ms: float = Field(default=0, ge=0, allow_inf_nan=False)
    wire_bytes: Count = 0
    model_calls: Count = 0
    tool_calls: Count = 0
    body_bytes: Count = 0


class CandidateRecord(Contract):
    id: Name
    project: Name
    artifact_id: Name
    artifact_kind: Literal["workflow", "skill", "tool"] = "workflow"
    parent_id: Name | None = None
    generation: Count = 0
    base_version: Version
    operator: Name
    patch_ref: str | None = None
    policy_revision: str = ""
    pool_revision: str = ""
    diagnostic_cause: str = "unknown"
    diagnosis: DiagnosticSignature | None = None
    edit_scope: str = "single"
    call_delta_bucket: str = "stable"
    size_delta_bucket: str = "stable"
    fitness: FitnessVector
    state: Literal["active", "rejected", "retired", "audited", "published"] = "active"


class AuditGateResult(Contract):
    decision: Literal["eligible", "hold", "rejected"]
    reason: str
    audit_target_exposure: Count
    audit_target_repairs: Count
    protected_failures: Count
    unauthorized_effects: Count
    unknown_cases: Count
    calls_saved: int


class DriftAlert(Contract):
    triggered: bool
    samples: Count
    failures: Count
    error_lower_bound: float = Field(ge=0, le=1)
    error_drift: bool
    latency_drift: bool
    latency_ratio: float | None = None
