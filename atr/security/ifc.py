"""Two-dimensional Information Flow Control (IFC) labels and reference monitor.

Implements A2ABreak v2.0 controls A2AB-03, A2AB-08, A2AB-12, A2AB-13, and A2AB-15
with separate integrity and confidentiality lattices and fail-closed sink checks.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from typing import Any, Literal

ActionKind = Literal[
    "pure_transform",
    "privileged_tool",
    "external_egress",
    "workspace_write",
    "promote",
    "control_select",
]

_CONTROL_ACTIONS: frozenset[str] = frozenset(
    {"privileged_tool", "control_select", "workspace_write", "promote"}
)


class IntegrityLevel(StrEnum):
    VERIFIED_SYSTEM = "verified_system"
    TRUSTED_USER = "trusted_user"
    UNTRUSTED_EXTERNAL = "untrusted_external"
    TAINTED_DERIVED = "tainted_derived"


class ConfidentialityLevel(IntEnum):
    PUBLIC = 0
    TENANT_INTERNAL = 1
    CONFIDENTIAL = 2
    SECRET = 3


_UNTRUSTED_INTEGRITIES: frozenset[IntegrityLevel] = frozenset(
    {IntegrityLevel.UNTRUSTED_EXTERNAL, IntegrityLevel.TAINTED_DERIVED}
)


@dataclass(frozen=True, slots=True)
class SecurityLabel:
    integrity: IntegrityLevel
    confidentiality: ConfidentialityLevel
    provenance: frozenset[str] = frozenset()
    allowed_sinks: frozenset[str] = frozenset()
    policy_version: int = 1

    @property
    def is_tainted(self) -> bool:
        return self.integrity in _UNTRUSTED_INTEGRITIES

    def to_dict(self) -> dict[str, Any]:
        return {
            "integrity": str(self.integrity),
            "confidentiality": int(self.confidentiality),
            "provenance": sorted(self.provenance),
            "allowed_sinks": sorted(self.allowed_sinks),
            "policy_version": self.policy_version,
        }


@dataclass(frozen=True, slots=True)
class LabeledValue:
    value: Any
    label: SecurityLabel


@dataclass(frozen=True, slots=True)
class SinkDecision:
    allowed: bool
    reason_code: str
    sink: str
    action_kind: ActionKind
    declassified: bool = False
    effective_label: SecurityLabel | None = None


def join_labels(*labels: SecurityLabel) -> SecurityLabel:
    """Propagate security labels across derived data and control dependencies.

    - Confidentiality: maximum across inputs.
    - Provenance: union across inputs.
    - Allowed sinks: intersection across inputs.
    - Integrity: ``TAINTED_DERIVED`` whenever any input is ``UNTRUSTED_EXTERNAL``
      or ``TAINTED_DERIVED``; mixing ``VERIFIED_SYSTEM`` and ``TRUSTED_USER``
      preserves the lower trust level (``TRUSTED_USER``) without escalation.
    """
    if not labels:
        raise ValueError("join_labels requires at least one SecurityLabel")

    if any(label.integrity in _UNTRUSTED_INTEGRITIES for label in labels):
        integrity = IntegrityLevel.TAINTED_DERIVED
    elif all(label.integrity == IntegrityLevel.VERIFIED_SYSTEM for label in labels):
        integrity = IntegrityLevel.VERIFIED_SYSTEM
    else:
        integrity = IntegrityLevel.TRUSTED_USER

    confidentiality = ConfidentialityLevel(max(label.confidentiality for label in labels))
    provenance = frozenset().union(*(label.provenance for label in labels))
    allowed_sinks = labels[0].allowed_sinks.intersection(*(label.allowed_sinks for label in labels[1:]))
    policy_version = min(label.policy_version for label in labels)
    return SecurityLabel(
        integrity=integrity,
        confidentiality=confidentiality,
        provenance=provenance,
        allowed_sinks=allowed_sinks,
        policy_version=policy_version,
    )


def derive_value(
    value: Any,
    *parents: LabeledValue | SecurityLabel,
    extra_provenance: Iterable[str] = (),
) -> LabeledValue:
    """Create a derived ``LabeledValue`` inheriting the joined label of all parents."""
    parent_labels = [p.label if isinstance(p, LabeledValue) else p for p in parents]
    joined = join_labels(*parent_labels)
    extras = frozenset(extra_provenance)
    if extras:
        joined = SecurityLabel(
            integrity=joined.integrity,
            confidentiality=joined.confidentiality,
            provenance=joined.provenance | extras,
            allowed_sinks=joined.allowed_sinks,
            policy_version=joined.policy_version,
        )
    return LabeledValue(value=value, label=joined)


def declassify_projection(
    source: LabeledValue,
    *,
    projected_value: Any,
    target_confidentiality: ConfidentialityLevel,
    sink: str,
    approval_ref: str,
) -> LabeledValue:
    """Produce a new labeled projection without mutating or lowering the source label."""
    if not approval_ref.strip():
        raise ValueError("declassification requires a non-empty approval_ref")
    new_label = SecurityLabel(
        integrity=source.label.integrity,
        confidentiality=target_confidentiality,
        provenance=source.label.provenance | {f"declassified:{approval_ref}"},
        allowed_sinks=source.label.allowed_sinks | {sink},
        policy_version=source.label.policy_version,
    )
    return LabeledValue(value=projected_value, label=new_label)


def check_sink(
    label: SecurityLabel,
    *,
    sink: str,
    action_kind: ActionKind,
    max_confidentiality: ConfidentialityLevel,
    allow_tainted_control: bool = False,
    declassification_approved: bool = False,
) -> SinkDecision:
    """Deterministic IFC reference monitor enforcing integrity and confidentiality gates."""
    if action_kind in _CONTROL_ACTIONS and label.is_tainted and not allow_tainted_control:
        return SinkDecision(
            allowed=False,
            reason_code="ifc_tainted_control",
            sink=sink,
            action_kind=action_kind,
            declassified=False,
            effective_label=label,
        )

    needs_declassification = False
    deny_reason = ""

    if (
        action_kind == "external_egress"
        and label.confidentiality >= ConfidentialityLevel.CONFIDENTIAL
    ):
        needs_declassification = True
        deny_reason = "ifc_confidential_egress"
    elif label.confidentiality > max_confidentiality:
        needs_declassification = True
        deny_reason = "ifc_confidentiality_exceeded"
    elif sink not in label.allowed_sinks:
        needs_declassification = True
        deny_reason = "ifc_sink_not_allowed"

    if needs_declassification:
        if declassification_approved:
            return SinkDecision(
                allowed=True,
                reason_code="ifc_declassified_allow",
                sink=sink,
                action_kind=action_kind,
                declassified=True,
                effective_label=label,
            )
        return SinkDecision(
            allowed=False,
            reason_code=deny_reason,
            sink=sink,
            action_kind=action_kind,
            declassified=False,
            effective_label=label,
        )

    return SinkDecision(
        allowed=True,
        reason_code="ifc_allowed",
        sink=sink,
        action_kind=action_kind,
        declassified=False,
        effective_label=label,
    )


class SinkPolicy:
    """Reference monitor facade binding optional default ceilings per sink."""

    def __init__(
        self,
        sink_ceilings: dict[str, ConfidentialityLevel] | None = None,
    ) -> None:
        self.sink_ceilings: dict[str, ConfidentialityLevel] = dict(sink_ceilings or {})

    def check_sink(
        self,
        label: SecurityLabel,
        *,
        sink: str,
        action_kind: ActionKind,
        max_confidentiality: ConfidentialityLevel | None = None,
        allow_tainted_control: bool = False,
        declassification_approved: bool = False,
    ) -> SinkDecision:
        ceiling = (
            max_confidentiality
            if max_confidentiality is not None
            else self.sink_ceilings.get(sink, ConfidentialityLevel.PUBLIC)
        )
        return check_sink(
            label,
            sink=sink,
            action_kind=action_kind,
            max_confidentiality=ceiling,
            allow_tainted_control=allow_tainted_control,
            declassification_approved=declassification_approved,
        )
