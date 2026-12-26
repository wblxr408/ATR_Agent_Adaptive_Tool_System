"""Tamper-evident SHA-256 hash-chained security audit ledger.

Implements A2ABreak v2.0 control A2AB-18, stored separately from expiring
diagnostic events so security evidence remains independently verifiable.

Honest boundary: A local SHA-256 chain detects row tampering, deletion,
insertion, or reordering relative to a trusted external anchor; strong WORM
guarantees still require exporting anchors to an independently protected store.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from atr.models import canonical
from atr.storage import Store, digest

GENESIS_HASH = "0" * 64


@dataclass(frozen=True, slots=True)
class AuditEvent:
    ledger_id: str
    seq: int
    event_id: str
    prev_hash: str
    event_hash: str
    timestamp: float
    root_task_id: str
    chain_id: str
    span_id: str
    parent_span_id: str | None
    actor: str
    action_digest: str
    release_digest: str
    policy_version: int
    taint_level: str
    decision: str
    reason_code: str
    evidence_ref: str | None


@dataclass(frozen=True, slots=True)
class AuditVerificationResult:
    valid: bool
    ledger_id: str
    count: int
    head_seq: int
    head_hash: str
    errors: tuple[str, ...]


def _event_payload(
    *,
    event_id: str,
    timestamp: float,
    root_task_id: str,
    chain_id: str,
    span_id: str,
    parent_span_id: str | None,
    actor: str,
    action_digest: str,
    release_digest: str,
    policy_version: int,
    taint_level: str,
    decision: str,
    reason_code: str,
    evidence_ref: str | None,
) -> dict[str, Any]:
    return {
        "event_id": event_id,
        "timestamp": timestamp,
        "root_task_id": root_task_id,
        "chain_id": chain_id,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "actor": actor,
        "action_digest": action_digest,
        "release_digest": release_digest,
        "policy_version": policy_version,
        "taint_level": taint_level,
        "decision": decision,
        "reason_code": reason_code,
        "evidence_ref": evidence_ref,
    }


def _compute_hash(
    ledger_id: str, seq: int, prev_hash: str, payload: dict[str, Any]
) -> str:
    return digest(canonical(["ATR-AUDIT-v1", ledger_id, seq, prev_hash, payload]))


class AuditChain:
    """Append-only hash-chained security event ledger backed by SQLite."""

    def __init__(self, store: Store, ledger_id: str = "main") -> None:
        self.store = store
        self.ledger_id = ledger_id
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        with self.store.transaction() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS security_events (
                    ledger_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    event_id TEXT NOT NULL UNIQUE,
                    prev_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL,
                    timestamp REAL NOT NULL,
                    root_task_id TEXT NOT NULL,
                    chain_id TEXT NOT NULL,
                    span_id TEXT NOT NULL,
                    parent_span_id TEXT,
                    actor TEXT NOT NULL,
                    action_digest TEXT NOT NULL,
                    release_digest TEXT NOT NULL,
                    policy_version INTEGER NOT NULL,
                    taint_level TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    evidence_ref TEXT,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (ledger_id, seq)
                )
                """
            )
            db.execute(
                """
                CREATE INDEX IF NOT EXISTS security_events_task
                ON security_events(ledger_id, root_task_id, seq)
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_heads (
                    ledger_id TEXT PRIMARY KEY,
                    seq INTEGER NOT NULL,
                    head_hash TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )

    def append(
        self,
        *,
        root_task_id: str,
        actor: str,
        action_digest: str,
        decision: str,
        reason_code: str,
        chain_id: str = "",
        span_id: str | None = None,
        parent_span_id: str | None = None,
        release_digest: str = "",
        policy_version: int = 1,
        taint_level: str = "verified_system",
        evidence_ref: str | None = None,
        timestamp: float | None = None,
        event_id: str | None = None,
        db: sqlite3.Connection | None = None,
    ) -> AuditEvent:
        ts = time.time() if timestamp is None else float(timestamp)
        eid = event_id or uuid4().hex
        sid = span_id or f"span_{uuid4().hex[:16]}"
        cid = chain_id or root_task_id
        safe_actor = self.store.redactor.text(actor)
        safe_reason = self.store.redactor.text(reason_code)

        payload = _event_payload(
            event_id=eid,
            timestamp=ts,
            root_task_id=root_task_id,
            chain_id=cid,
            span_id=sid,
            parent_span_id=parent_span_id,
            actor=safe_actor,
            action_digest=action_digest,
            release_digest=release_digest,
            policy_version=policy_version,
            taint_level=taint_level,
            decision=decision,
            reason_code=safe_reason,
            evidence_ref=evidence_ref,
        )
        payload_json = canonical(payload)

        def _write(conn: sqlite3.Connection) -> tuple[int, str, str]:
            head = conn.execute(
                "SELECT seq, head_hash FROM audit_heads WHERE ledger_id=?",
                (self.ledger_id,),
            ).fetchone()
            if head is None:
                seq = 1
                prev_hash = GENESIS_HASH
            else:
                seq = int(head["seq"]) + 1
                prev_hash = str(head["head_hash"])

            event_hash = _compute_hash(self.ledger_id, seq, prev_hash, payload)
            conn.execute(
                """
                INSERT INTO security_events(
                    ledger_id, seq, event_id, prev_hash, event_hash, timestamp,
                    root_task_id, chain_id, span_id, parent_span_id, actor,
                    action_digest, release_digest, policy_version, taint_level,
                    decision, reason_code, evidence_ref, payload_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    self.ledger_id,
                    seq,
                    eid,
                    prev_hash,
                    event_hash,
                    ts,
                    root_task_id,
                    cid,
                    sid,
                    parent_span_id,
                    safe_actor,
                    action_digest,
                    release_digest,
                    policy_version,
                    taint_level,
                    decision,
                    safe_reason,
                    evidence_ref,
                    payload_json,
                ),
            )
            conn.execute(
                """
                INSERT INTO audit_heads(ledger_id, seq, head_hash, updated_at)
                VALUES (?,?,?,?)
                ON CONFLICT(ledger_id) DO UPDATE SET
                    seq=excluded.seq,
                    head_hash=excluded.head_hash,
                    updated_at=excluded.updated_at
                """,
                (self.ledger_id, seq, event_hash, ts),
            )
            return seq, prev_hash, event_hash

        if db is not None:
            seq, prev_hash, event_hash = _write(db)
        else:
            with self.store.transaction() as conn:
                seq, prev_hash, event_hash = _write(conn)

        return AuditEvent(
            ledger_id=self.ledger_id,
            seq=seq,
            event_id=eid,
            prev_hash=prev_hash,
            event_hash=event_hash,
            timestamp=ts,
            root_task_id=root_task_id,
            chain_id=cid,
            span_id=sid,
            parent_span_id=parent_span_id,
            actor=safe_actor,
            action_digest=action_digest,
            release_digest=release_digest,
            policy_version=policy_version,
            taint_level=taint_level,
            decision=decision,
            reason_code=safe_reason,
            evidence_ref=evidence_ref,
        )

    def head(self) -> tuple[int, str]:
        row = self.store.one(
            "SELECT seq, head_hash FROM audit_heads WHERE ledger_id=?",
            (self.ledger_id,),
        )
        if row is None:
            return 0, GENESIS_HASH
        return int(row["seq"]), str(row["head_hash"])

    def verify(
        self,
        expected_anchor: tuple[int, str] | None = None,
    ) -> AuditVerificationResult:
        with self.store.read_transaction() as db:
            rows = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM security_events WHERE ledger_id=? ORDER BY seq ASC",
                    (self.ledger_id,),
                )
            ]
            head_raw = db.execute(
                "SELECT seq, head_hash FROM audit_heads WHERE ledger_id=?",
                (self.ledger_id,),
            ).fetchone()
            head_row = dict(head_raw) if head_raw is not None else None

        errors: list[str] = []
        expected_seq = 1
        expected_prev = GENESIS_HASH
        hashes_by_seq: dict[int, str] = {0: GENESIS_HASH}
        last_seq = 0
        last_hash = GENESIS_HASH

        for row in rows:
            seq = int(row["seq"])
            if seq != expected_seq:
                errors.append(f"sequence_gap:expected={expected_seq},actual={seq}")
            if str(row["prev_hash"]) != expected_prev:
                errors.append(f"prev_hash_mismatch:seq={seq}")

            reconstructed = _event_payload(
                event_id=str(row["event_id"]),
                timestamp=float(row["timestamp"]),
                root_task_id=str(row["root_task_id"]),
                chain_id=str(row["chain_id"]),
                span_id=str(row["span_id"]),
                parent_span_id=row["parent_span_id"],
                actor=str(row["actor"]),
                action_digest=str(row["action_digest"]),
                release_digest=str(row["release_digest"]),
                policy_version=int(row["policy_version"]),
                taint_level=str(row["taint_level"]),
                decision=str(row["decision"]),
                reason_code=str(row["reason_code"]),
                evidence_ref=row["evidence_ref"],
            )
            try:
                stored_payload = json.loads(row["payload_json"])
            except ValueError:
                errors.append(f"payload_json_corrupt:seq={seq}")
                stored_payload = None
            if stored_payload != reconstructed:
                errors.append(f"payload_column_mismatch:seq={seq}")

            recomputed = _compute_hash(self.ledger_id, seq, str(row["prev_hash"]), reconstructed)
            if recomputed != str(row["event_hash"]):
                errors.append(f"event_hash_mismatch:seq={seq}")

            hashes_by_seq[seq] = str(row["event_hash"])
            expected_prev = str(row["event_hash"])
            last_seq = seq
            last_hash = str(row["event_hash"])
            expected_seq = seq + 1

        if head_row is None:
            if rows:
                errors.append("audit_head_missing")
        else:
            if int(head_row["seq"]) != last_seq or str(head_row["head_hash"]) != last_hash:
                errors.append(
                    f"audit_head_mismatch:head=({head_row['seq']},{head_row['head_hash']}),"
                    f"actual=({last_seq},{last_hash})"
                )

        if expected_anchor is not None:
            anchor_seq, anchor_hash = expected_anchor
            actual_anchor = hashes_by_seq.get(anchor_seq)
            if actual_anchor != anchor_hash:
                errors.append(
                    f"anchor_mismatch:seq={anchor_seq},expected={anchor_hash},actual={actual_anchor}"
                )

        return AuditVerificationResult(
            valid=len(errors) == 0,
            ledger_id=self.ledger_id,
            count=len(rows),
            head_seq=last_seq,
            head_hash=last_hash,
            errors=tuple(errors),
        )

    def trace_task(self, root_task_id: str) -> list[AuditEvent]:
        rows = self.store.rows(
            """
            SELECT * FROM security_events
            WHERE ledger_id=? AND root_task_id=?
            ORDER BY seq ASC
            """,
            (self.ledger_id, root_task_id),
        )
        return [
            AuditEvent(
                ledger_id=str(row["ledger_id"]),
                seq=int(row["seq"]),
                event_id=str(row["event_id"]),
                prev_hash=str(row["prev_hash"]),
                event_hash=str(row["event_hash"]),
                timestamp=float(row["timestamp"]),
                root_task_id=str(row["root_task_id"]),
                chain_id=str(row["chain_id"]),
                span_id=str(row["span_id"]),
                parent_span_id=row["parent_span_id"],
                actor=str(row["actor"]),
                action_digest=str(row["action_digest"]),
                release_digest=str(row["release_digest"]),
                policy_version=int(row["policy_version"]),
                taint_level=str(row["taint_level"]),
                decision=str(row["decision"]),
                reason_code=str(row["reason_code"]),
                evidence_ref=row["evidence_ref"],
            )
            for row in rows
        ]
