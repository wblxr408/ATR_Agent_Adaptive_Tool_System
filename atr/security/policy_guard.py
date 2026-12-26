"""Runtime policy interceptor, capability narrowing, kill switch, and progress breaker.

Implements A2ABreak v2.0 controls A2AB-06, A2AB-08, A2AB-10, and A2AB-16.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from atr.control.authority import ResourceScope
from atr.errors import ATRError
from atr.models import Json, canonical
from atr.storage import Store, digest

ScopeKind = Literal["global", "root_task", "publisher", "release"]


class Trigger(StrEnum):
    ADMIT = "admit"
    READ = "read"
    DISPATCH = "dispatch"
    MODEL_SEND = "model_send"
    WRITE = "write"
    PROMOTE = "promote"
    RESUME = "resume"
    PUBLISH = "publish"


class Decision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"
    QUARANTINE = "quarantine"


_DECISION_PRECEDENCE: dict[Decision, int] = {
    Decision.ALLOW: 0,
    Decision.REQUIRE_APPROVAL: 1,
    Decision.DENY: 2,
    Decision.QUARANTINE: 3,
}


@dataclass(frozen=True, slots=True)
class PolicyContext:
    trigger: Trigger
    root_task_id: str = ""
    actor: str = ""
    tool_id: str | None = None
    release_digest: str | None = None
    policy_version: int = 1
    metadata: Json = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    decision: Decision
    rule_id: str
    reason: str
    trigger: Trigger


@dataclass(frozen=True, slots=True)
class PolicyRule:
    rule_id: str
    trigger: Trigger
    predicate: Callable[[PolicyContext], bool]
    decision: Decision
    reason: str
    priority: int = 100


class PolicyGuard:
    """Deterministic trigger -> predicate -> decision runtime interceptor."""

    def __init__(
        self,
        rules: Sequence[PolicyRule] = (),
        *,
        default_decision: Decision = Decision.ALLOW,
    ) -> None:
        self._rules: list[PolicyRule] = list(rules)
        self.default_decision = default_decision

    def add_rule(self, rule: PolicyRule) -> None:
        self._rules.append(rule)

    def evaluate(self, context: PolicyContext) -> PolicyDecision:
        applicable = sorted(
            (rule for rule in self._rules if rule.trigger == context.trigger),
            key=lambda rule: (rule.priority, rule.rule_id),
        )
        matched: PolicyDecision | None = None
        for rule in applicable:
            try:
                triggered = bool(rule.predicate(context))
            except Exception as exc:
                return PolicyDecision(
                    decision=Decision.DENY,
                    rule_id=rule.rule_id,
                    reason=f"rule_evaluation_error:{type(exc).__name__}",
                    trigger=context.trigger,
                )
            if not triggered:
                continue
            candidate = PolicyDecision(
                decision=rule.decision,
                rule_id=rule.rule_id,
                reason=rule.reason,
                trigger=context.trigger,
            )
            if matched is None or (
                _DECISION_PRECEDENCE[candidate.decision] > _DECISION_PRECEDENCE[matched.decision]
            ):
                matched = candidate
        if matched is not None:
            return matched
        return PolicyDecision(
            decision=self.default_decision,
            rule_id="default",
            reason="no_rule_matched",
            trigger=context.trigger,
        )


@dataclass(frozen=True)
class CapabilitySet:
    read_paths: frozenset[str] = frozenset()
    write_paths: dict[str, frozenset[str]] = field(default_factory=dict)
    adapters: frozenset[str] = frozenset()
    tool_actions: dict[str, frozenset[str]] = field(default_factory=dict)
    budget_usd: float | None = None
    max_calls: int | None = None
    ttl_seconds: float | None = None


def _coerce_capabilities(value: CapabilitySet | ResourceScope | Json) -> CapabilitySet:
    if isinstance(value, CapabilitySet):
        return value
    if isinstance(value, ResourceScope):
        return CapabilitySet(
            read_paths=frozenset(value.read_paths),
            write_paths={path: frozenset(acts) for path, acts in value.write_paths.items()},
            adapters=frozenset(value.adapters),
            tool_actions={tool: frozenset(acts) for tool, acts in value.tool_actions.items()},
        )
    return CapabilitySet(
        read_paths=frozenset(value.get("read_paths", ())),
        write_paths={
            str(path): frozenset(acts)
            for path, acts in dict(value.get("write_paths", {})).items()
        },
        adapters=frozenset(value.get("adapters", ())),
        tool_actions={
            str(tool): frozenset(acts)
            for tool, acts in dict(value.get("tool_actions", {})).items()
        },
        budget_usd=value.get("budget_usd"),
        max_calls=value.get("max_calls"),
        ttl_seconds=value.get("ttl_seconds"),
    )


def _normalize_rel_path(path: str, *, allow_dir: bool = False) -> tuple[tuple[str, ...], bool] | None:
    if not path or "\x00" in path or "\\" in path or ":" in path:
        return None
    is_dir = path.endswith("/")
    if is_dir and not allow_dir:
        return None
    stripped = path[:-1] if is_dir else path
    if not stripped or stripped.startswith("/") or stripped.endswith("/"):
        return None
    parts = tuple(stripped.split("/"))
    if any(part in ("", ".", "..") for part in parts):
        return None
    return parts, is_dir


def _path_covered(path: str, allowed_parents: frozenset[str]) -> bool:
    child_norm = _normalize_rel_path(path, allow_dir=True)
    if child_norm is None:
        return False
    child_parts, child_is_dir = child_norm
    for parent in allowed_parents:
        parent_norm = _normalize_rel_path(parent, allow_dir=True)
        if parent_norm is None:
            continue
        parent_parts, parent_is_dir = parent_norm
        if parent_is_dir:
            if len(child_parts) >= len(parent_parts) and child_parts[: len(parent_parts)] == parent_parts:
                return True
        elif not child_is_dir and child_parts == parent_parts:
            return True
    return False


def intersect_capabilities(
    parent: CapabilitySet | ResourceScope | Json,
    child: CapabilitySet | ResourceScope | Json,
    *,
    strict: bool = True,
) -> CapabilitySet:
    """Enforce monotonic privilege narrowing (A2AB-08).

    When ``strict=True`` (default), any attempt by ``child`` to widen read paths,
    write paths/actions, adapters, tool actions, budget, call count, or TTL beyond
    ``parent`` raises ``ATRError("capability_widening", ...)``.
    """
    p = _coerce_capabilities(parent)
    c = _coerce_capabilities(child)

    widened: list[str] = []

    narrowed_reads: set[str] = set()
    for path in c.read_paths:
        if _path_covered(path, p.read_paths):
            narrowed_reads.add(path)
        else:
            widened.append(f"read_path:{path}")

    narrowed_writes: dict[str, frozenset[str]] = {}
    for path, actions in c.write_paths.items():
        allowed_actions = p.write_paths.get(path, frozenset())
        extra = actions - allowed_actions
        if extra:
            widened.append(f"write_path:{path}:{','.join(sorted(extra))}")
        overlap = actions & allowed_actions
        if overlap:
            narrowed_writes[path] = overlap

    extra_adapters = c.adapters - p.adapters
    if extra_adapters:
        widened.append(f"adapters:{','.join(sorted(extra_adapters))}")
    narrowed_adapters = c.adapters & p.adapters

    narrowed_tools: dict[str, frozenset[str]] = {}
    for tool_id, actions in c.tool_actions.items():
        allowed_actions = p.tool_actions.get(tool_id, frozenset())
        extra = actions - allowed_actions
        if extra:
            widened.append(f"tool_actions:{tool_id}:{','.join(sorted(extra))}")
        overlap = actions & allowed_actions
        if overlap:
            narrowed_tools[tool_id] = overlap

    def _narrow_bound(
        name: str, p_val: float | None, c_val: float | None
    ) -> float | None:
        if c_val is not None and (not math.isfinite(c_val) or c_val < 0):
            widened.append(f"{name}:invalid")
            return p_val
        if p_val is None:
            return c_val
        if c_val is None:
            # Child omitted a limit while parent is bounded: inherit parent ceiling.
            return p_val
        if c_val > p_val:
            widened.append(f"{name}:{c_val}>{p_val}")
            return p_val
        return min(p_val, c_val)

    narrowed_budget = _narrow_bound("budget_usd", p.budget_usd, c.budget_usd)
    narrowed_calls_float = _narrow_bound(
        "max_calls",
        float(p.max_calls) if p.max_calls is not None else None,
        float(c.max_calls) if c.max_calls is not None else None,
    )
    narrowed_calls = int(narrowed_calls_float) if narrowed_calls_float is not None else None
    narrowed_ttl = _narrow_bound("ttl_seconds", p.ttl_seconds, c.ttl_seconds)

    if strict and widened:
        raise ATRError(
            "capability_widening",
            f"child capability exceeds parent grant: {'; '.join(widened)}",
        )

    return CapabilitySet(
        read_paths=frozenset(narrowed_reads),
        write_paths=narrowed_writes,
        adapters=narrowed_adapters,
        tool_actions=narrowed_tools,
        budget_usd=narrowed_budget,
        max_calls=narrowed_calls,
        ttl_seconds=narrowed_ttl,
    )


class KillSwitch:
    """Durable SQLite-backed global and scoped emergency stop with monotonic generations."""

    _VALID_SCOPES: frozenset[str] = frozenset({"global", "root_task", "publisher", "release"})

    def __init__(self, store: Store) -> None:
        self.store = store
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        with self.store.transaction() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS security_state (
                    scope_kind TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    stopped INTEGER NOT NULL DEFAULT 0,
                    generation INTEGER NOT NULL DEFAULT 1,
                    changed_at REAL NOT NULL,
                    reason_code TEXT NOT NULL DEFAULT '',
                    operator_ref TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (scope_kind, scope_id)
                )
                """
            )
            db.execute(
                """
                INSERT OR IGNORE INTO security_state(
                    scope_kind, scope_id, stopped, generation, changed_at, reason_code, operator_ref
                ) VALUES ('global', 'global', 0, 1, ?, '', '')
                """,
                (time.time(),),
            )

    @classmethod
    def _normalize_scope(cls, scope_kind: ScopeKind, scope_id: str) -> tuple[str, str]:
        if scope_kind not in cls._VALID_SCOPES:
            raise ATRError("invalid_scope", f"unsupported kill switch scope: {scope_kind!r}")
        if scope_kind == "global":
            return scope_kind, "global"
        if not scope_id.strip():
            raise ATRError("invalid_scope", "scope_id must be non-empty")
        return scope_kind, scope_id

    def stop(
        self,
        scope_kind: ScopeKind,
        scope_id: str,
        reason: str,
        operator: str,
        *,
        now: float | None = None,
    ) -> int:
        kind, sid = self._normalize_scope(scope_kind, scope_id)
        ts = time.time() if now is None else now
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT generation FROM security_state WHERE scope_kind=? AND scope_id=?",
                (kind, sid),
            ).fetchone()
            new_gen = int(row["generation"]) + 1 if row else 2
            db.execute(
                """
                INSERT INTO security_state(
                    scope_kind, scope_id, stopped, generation, changed_at, reason_code, operator_ref
                ) VALUES (?,?,1,?,?,?,?)
                ON CONFLICT(scope_kind, scope_id) DO UPDATE SET
                    stopped=1,
                    generation=excluded.generation,
                    changed_at=excluded.changed_at,
                    reason_code=excluded.reason_code,
                    operator_ref=excluded.operator_ref
                """,
                (kind, sid, new_gen, ts, reason, operator),
            )
        return new_gen

    def resume(
        self,
        scope_kind: ScopeKind,
        scope_id: str,
        reason: str = "operator_resumed",
        operator: str = "host",
        *,
        now: float | None = None,
    ) -> int:
        kind, sid = self._normalize_scope(scope_kind, scope_id)
        ts = time.time() if now is None else now
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT generation FROM security_state WHERE scope_kind=? AND scope_id=?",
                (kind, sid),
            ).fetchone()
            new_gen = int(row["generation"]) + 1 if row else 2
            db.execute(
                """
                INSERT INTO security_state(
                    scope_kind, scope_id, stopped, generation, changed_at, reason_code, operator_ref
                ) VALUES (?,?,0,?,?,?,?)
                ON CONFLICT(scope_kind, scope_id) DO UPDATE SET
                    stopped=0,
                    generation=excluded.generation,
                    changed_at=excluded.changed_at,
                    reason_code=excluded.reason_code,
                    operator_ref=excluded.operator_ref
                """,
                (kind, sid, new_gen, ts, reason, operator),
            )
        return new_gen

    def state(
        self,
        scope_kind: ScopeKind = "global",
        scope_id: str = "global",
    ) -> dict[str, Any]:
        kind, sid = self._normalize_scope(scope_kind, scope_id)
        row = self.store.one(
            "SELECT * FROM security_state WHERE scope_kind=? AND scope_id=?",
            (kind, sid),
        )
        if row is None:
            return {
                "scope_kind": kind,
                "scope_id": sid,
                "stopped": False,
                "generation": 1,
                "reason_code": "",
                "operator_ref": "",
            }
        return {**row, "stopped": bool(row["stopped"])}

    def current_generation(
        self,
        scope_kind: ScopeKind = "global",
        scope_id: str = "global",
    ) -> int:
        return int(self.state(scope_kind, scope_id)["generation"])

    def assert_active(
        self,
        *,
        root_task_id: str | None = None,
        publisher: str | None = None,
        release: str | None = None,
        expected_generation: int | None = None,
    ) -> int:
        global_rows = self.store.rows("SELECT * FROM security_state WHERE scope_kind='global'")
        global_gen = 1
        for row in global_rows:
            if row["scope_id"] == "global":
                global_gen = int(row["generation"])
            if row["stopped"]:
                raise ATRError(
                    "emergency_stopped",
                    f"global emergency stop is active ({row['reason_code'] or 'stopped'})",
                )

        if expected_generation is not None and global_gen != expected_generation:
            raise ATRError(
                "emergency_stopped",
                f"security generation mismatch (expected {expected_generation}, current {global_gen})",
            )

        scoped_checks = [
            ("root_task", root_task_id),
            ("publisher", publisher),
            ("release", release),
        ]
        for kind, sid in scoped_checks:
            if not sid:
                continue
            scoped_row = self.store.one(
                "SELECT stopped, reason_code FROM security_state WHERE scope_kind=? AND scope_id=?",
                (kind, sid),
            )
            if scoped_row and scoped_row["stopped"]:
                raise ATRError(
                    "emergency_stopped",
                    f"{kind} {sid!r} is stopped ({scoped_row['reason_code'] or 'stopped'})",
                )
        return global_gen


class ProgressBreaker:
    """Deterministic anti-fanout, anti-expansion, and anti-spin circuit breaker."""

    def __init__(
        self,
        *,
        max_fanout: int = 8,
        max_nodes: int = 64,
        max_repeated_states: int = 3,
    ) -> None:
        if max_fanout < 1 or max_nodes < 1 or max_repeated_states < 1:
            raise ValueError("ProgressBreaker thresholds must be >= 1")
        self.max_fanout = max_fanout
        self.max_nodes = max_nodes
        self.max_repeated_states = max_repeated_states
        self._lock = threading.Lock()
        self._nodes = 0
        self._fanout: dict[str, int] = {}
        self._states: dict[str, int] = {}

    def record_expansion(self, parent_id: str, child_id: str) -> None:
        with self._lock:
            next_fanout = self._fanout.get(parent_id, 0) + 1
            if next_fanout > self.max_fanout:
                raise ATRError(
                    "fanout_limit",
                    f"parent {parent_id!r} exceeded fanout limit {self.max_fanout} at {child_id!r}",
                )
            next_nodes = self._nodes + 1
            if next_nodes > self.max_nodes:
                raise ATRError(
                    "node_budget_exceeded",
                    f"workflow exceeded node expansion limit {self.max_nodes}",
                )
            self._fanout[parent_id] = next_fanout
            self._nodes = next_nodes

    def record_state(self, state: Any) -> int:
        fingerprint = digest(canonical(state))
        with self._lock:
            count = self._states.get(fingerprint, 0) + 1
            if count > self.max_repeated_states:
                raise ATRError(
                    "no_progress_loop",
                    f"repeated identical state exceeded limit {self.max_repeated_states}",
                )
            self._states[fingerprint] = count
            return count

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "nodes": self._nodes,
                "max_parent_fanout": max(self._fanout.values(), default=0),
                "max_state_repeats": max(self._states.values(), default=0),
            }
