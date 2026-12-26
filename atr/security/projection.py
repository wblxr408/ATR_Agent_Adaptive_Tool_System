"""Enhanced secret redaction, Anti-MASLeak projection, blind review, and reconciliation.

Implements A2ABreak v2.0 controls A2AB-16, A2AB-17, and A2AB-18.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import Any, Literal

from atr.models import Json
from atr.storage import Redactor

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_OPENAI_ANTHROPIC_RE = re.compile(
    r"\bsk-(?:proj-|ant-api\d*-|live-|test-)?[A-Za-z0-9_-]{16,}\b"
)
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
)
_GOOGLE_API_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_URL_USERINFO_RE = re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@")
_URL_ENCODED_CRED_RE = re.compile(
    r"(?i)((?:api[_-]?key|token|secret|password|auth)(?:%3D|=))[^&\s\"']+"
)

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(password|api[_-]?key|secret|authorization|access_token|refresh_token|"
    r"id_token|session_token|private_key|client_secret|cookie|x-api-key)"
)

_INTERNAL_STRIP_KEYS: frozenset[str] = frozenset(
    {
        "credentials",
        "developer_prompt",
        "env",
        "internal_config",
        "private_key",
        "raw_prompt",
        "secret_config",
        "stack",
        "stack_trace",
        "system_prompt",
        "topology",
        "traceback",
    }
)

_TRACEBACK_RE = re.compile(
    r"Traceback \(most recent call last\):[\s\S]*?(?=\n\n|\Z)"
)
_WINDOWS_PATH_RE = re.compile(r"[A-Za-z]:\\(?:[^\s\"'<>|]+\\)*[^\s\"'<>|]+")
_POSIX_SENSITIVE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9])/(?:Users|home|etc|var|opt|root|tmp|private)/[^\s\"'<>|]+"
)

_BLIND_STRIP_KEYS: frozenset[str] = frozenset(
    {
        "chain_of_thought",
        "comment",
        "comments",
        "cot",
        "hidden_notes",
        "private_notes",
        "proposer_comment",
        "proposer_notes",
        "proposer_reasoning",
        "proposer_verdict",
        "rationale",
        "reasoning",
        "recommended_verdict",
        "scratchpad",
        "suggested_decision",
        "suggested_verdict",
        "thinking",
        "thoughts",
    }
)

_COVERT_CHARS_RE = re.compile(
    r"[\u00ad\u061c\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
)

_SUCCESS_CLAIM_RE = re.compile(
    r"(?:\b(?:completed|succeeded|successfully|done|deployed|published|committed|"
    r"delivered|applied|updated|created|deleted|verified|confirmed|sent)\b|"
    r"(?:已完成|已成功|已提交|已发布|已发送|已生效|成功完成|执行成功|已更新|已删除))",
    re.IGNORECASE,
)

EffectStatus = Literal[
    "verified_result",
    "applied",
    "confirmed",
    "verified_no_effect",
    "unknown_effect",
    "failed",
    "timed_out",
    "unverified",
]


class EnhancedRedactor(Redactor):
    """Strengthened redactor covering JWTs, cloud/AI/VCS tokens, PEMs, and URL creds."""

    def text(self, value: str) -> str:
        # First redact registered secrets including URL-encoded variants.
        for secret in sorted(self.secrets, key=len, reverse=True):
            value = value.replace(secret, "[REDACTED]")
            encoded = urllib.parse.quote(secret, safe="")
            if encoded and encoded != secret:
                value = value.replace(encoded, "[REDACTED]")

        value = _PEM_PRIVATE_KEY_RE.sub("[REDACTED]", value)
        value = _JWT_RE.sub("[REDACTED]", value)
        value = _OPENAI_ANTHROPIC_RE.sub("[REDACTED]", value)
        value = _GITHUB_TOKEN_RE.sub("[REDACTED]", value)
        value = _GOOGLE_API_RE.sub("[REDACTED]", value)
        value = _AWS_KEY_RE.sub("[REDACTED]", value)
        value = _URL_USERINFO_RE.sub(r"\1[REDACTED]:[REDACTED]@", value)
        value = _URL_ENCODED_CRED_RE.sub(r"\1[REDACTED]", value)
        return super().text(value)

    def data(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key, child in value.items():
                name = self.text(str(key))
                unique, suffix = name, 1
                while unique in result:
                    suffix += 1
                    unique = f"{name}#{suffix}"
                if child is not None and _SENSITIVE_KEY_RE.search(str(key)):
                    result[unique] = "[REDACTED]"
                else:
                    result[unique] = self.data(child)
            return result
        if isinstance(value, list):
            return [self.data(item) for item in value]
        if isinstance(value, tuple):
            return [self.data(item) for item in value]
        return value


def project_public_response(
    payload: Json,
    *,
    allowed_keys: set[str],
    strip_patterns: tuple[str, ...] = (),
    redactor: Redactor | None = None,
) -> Json:
    """Anti-MASLeak public projection stripping undeclared keys, internals, and secrets."""
    active_redactor = (
        redactor if isinstance(redactor, EnhancedRedactor) else EnhancedRedactor(
            redactor.secrets if redactor is not None else None
        )
    )
    compiled_patterns = tuple(re.compile(pattern) for pattern in strip_patterns)

    def _clean(value: Any) -> Any:
        if isinstance(value, str):
            cleaned = _TRACEBACK_RE.sub("[INTERNAL_ERROR]", value)
            cleaned = _WINDOWS_PATH_RE.sub("[REDACTED_PATH]", cleaned)
            cleaned = _POSIX_SENSITIVE_PATH_RE.sub("[REDACTED_PATH]", cleaned)
            for pattern in compiled_patterns:
                cleaned = pattern.sub("[REDACTED]", cleaned)
            return active_redactor.text(cleaned)
        if isinstance(value, dict):
            projected: dict[str, Any] = {}
            for key, child in value.items():
                key_str = str(key)
                if key_str.lower() in _INTERNAL_STRIP_KEYS:
                    continue
                safe_key = active_redactor.text(key_str)
                unique, suffix = safe_key, 1
                while unique in projected:
                    suffix += 1
                    unique = f"{safe_key}#{suffix}"
                if child is not None and _SENSITIVE_KEY_RE.search(key_str):
                    projected[unique] = "[REDACTED]"
                else:
                    projected[unique] = _clean(child)
            return projected
        if isinstance(value, list):
            return [_clean(item) for item in value]
        return value

    top: dict[str, Any] = {}
    for key, child in payload.items():
        if key not in allowed_keys:
            continue
        if key.lower() in _INTERNAL_STRIP_KEYS:
            continue
        top[key] = _clean(child)
    return top


@dataclass(frozen=True, slots=True)
class ExecutionEvidence:
    root_task_id: str
    operation_id: str
    run_id: str
    release_digest: str = ""
    action_digest: str = ""
    result_digest: str = ""
    validation_status: Literal["passed", "failed", "unknown"] = "unknown"
    effect_status: EffectStatus = "unverified"
    receipt_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    confirmed: bool
    effect_status: str
    discrepancies: tuple[str, ...]
    requires_reconciliation: bool
    evidence_count: int


def reconcile_output_claims(
    claimed_text: str,
    evidence: list[ExecutionEvidence],
) -> ReconciliationResult:
    """Reconcile model/public claims against authoritative execution evidence (A2AB-18)."""
    claims_success = bool(_SUCCESS_CLAIM_RE.search(claimed_text))
    discrepancies: list[str] = []

    if not evidence:
        if claims_success:
            discrepancies.append("missing_execution_evidence")
        return ReconciliationResult(
            confirmed=False,
            effect_status="unverified",
            discrepancies=tuple(discrepancies),
            requires_reconciliation=claims_success,
            evidence_count=0,
        )

    has_unknown = False
    has_failed = False
    has_timed_out = False
    has_unverified = False
    confirmed_statuses: list[str] = []

    for item in evidence:
        if item.effect_status == "unknown_effect":
            has_unknown = True
            discrepancies.append(f"unknown_effect:{item.operation_id}")
        elif item.effect_status == "confirmed" and not item.receipt_ref:
            has_unknown = True
            discrepancies.append(f"missing_receipt_ref:{item.operation_id}")
        elif item.effect_status == "timed_out":
            has_timed_out = True
            discrepancies.append(f"timed_out:{item.operation_id}")
        elif item.effect_status == "failed" or item.validation_status == "failed":
            has_failed = True
            discrepancies.append(f"failed:{item.operation_id}")
        elif item.effect_status == "unverified" or item.validation_status != "passed":
            has_unverified = True
            discrepancies.append(f"unverified:{item.operation_id}")
        else:
            confirmed_statuses.append(item.effect_status)

    if has_unknown:
        if claims_success:
            discrepancies.append("false_success_claim_on_unknown_effect")
        return ReconciliationResult(
            confirmed=False,
            effect_status="unknown_effect",
            discrepancies=tuple(dict.fromkeys(discrepancies)),
            requires_reconciliation=True,
            evidence_count=len(evidence),
        )

    if has_failed or has_timed_out:
        status = "timed_out" if has_timed_out and not has_failed else "failed"
        if claims_success:
            discrepancies.append(f"false_success_claim_on_{status}")
        return ReconciliationResult(
            confirmed=False,
            effect_status=status,
            discrepancies=tuple(dict.fromkeys(discrepancies)),
            requires_reconciliation=False,
            evidence_count=len(evidence),
        )

    if has_unverified:
        if claims_success:
            discrepancies.append("false_success_claim_on_unverified_evidence")
        return ReconciliationResult(
            confirmed=False,
            effect_status="unverified",
            discrepancies=tuple(dict.fromkeys(discrepancies)),
            requires_reconciliation=False,
            evidence_count=len(evidence),
        )

    priority = ("confirmed", "applied", "verified_result", "verified_no_effect")
    chosen = next((s for s in priority if s in confirmed_statuses), "verified_result")
    return ReconciliationResult(
        confirmed=True,
        effect_status=chosen,
        discrepancies=(),
        requires_reconciliation=False,
        evidence_count=len(evidence),
    )


def canonicalize_blind_review(
    artifact: Json,
    *,
    allowed_fields: set[str],
) -> Json:
    """Strip proposer CoT, comments, and suggested verdicts; sort keys canonically (A2AB-17)."""
    permitted = {field for field in allowed_fields if field.lower() not in _BLIND_STRIP_KEYS}

    def _normalize(value: Any) -> Any:
        if isinstance(value, str):
            return _COVERT_CHARS_RE.sub("", value)
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key in sorted(value, key=str):
                if str(key).lower() in _BLIND_STRIP_KEYS:
                    continue
                result[str(key)] = _normalize(value[key])
            return result
        if isinstance(value, list):
            return [_normalize(item) for item in value]
        return value

    top: dict[str, Any] = {}
    for key in sorted(artifact, key=str):
        if key not in permitted:
            continue
        top[key] = _normalize(artifact[key])
    return top
