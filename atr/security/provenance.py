"""Source provenance graph, trust-tier write gate, and selective quarantine.

Implements A2ABreak v2.0 controls A2AB-13, A2AB-14, and A2AB-18:
- Anti-MINJA query-channel write isolation
- Anti-MemoryGraft unverified experience isolation (no auto-promotion without host review)
- Recursive SQL blast-radius traversal and atomic transitive source quarantine
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from atr.errors import ATRError
from atr.models import Json, canonical
from atr.security.ifc import IntegrityLevel
from atr.storage import Store

WriterChannel = Literal["query", "session", "host_curated", "policy_release"]


class TrustTier(StrEnum):
    IMMUTABLE_POLICY = "immutable_policy"
    CURATED_KNOWLEDGE = "curated_knowledge"
    EPHEMERAL_SESSION = "ephemeral_session"
    UNVERIFIED_EXPERIENCE = "unverified_experience"


_ALLOWED_CHANNEL_TIERS: dict[WriterChannel, frozenset[TrustTier]] = {
    "query": frozenset({TrustTier.EPHEMERAL_SESSION}),
    "session": frozenset({TrustTier.EPHEMERAL_SESSION, TrustTier.UNVERIFIED_EXPERIENCE}),
    "host_curated": frozenset(
        {
            TrustTier.CURATED_KNOWLEDGE,
            TrustTier.EPHEMERAL_SESSION,
            TrustTier.UNVERIFIED_EXPERIENCE,
        }
    ),
    "policy_release": frozenset({TrustTier.IMMUTABLE_POLICY, TrustTier.CURATED_KNOWLEDGE}),
}


@dataclass(frozen=True)
class ProvenanceRecord:
    node_id: str
    node_kind: str
    source_digest: str
    trust_tier: TrustTier
    integrity: IntegrityLevel = IntegrityLevel.UNTRUSTED_EXTERNAL
    source_principal: str = ""
    source_session: str = ""
    root_task_id: str = ""
    created_at: float | None = None
    expires_at: float | None = None
    metadata: Json = field(default_factory=dict)


@dataclass(frozen=True)
class ImpactReport:
    source_query: str
    node_ids: tuple[str, ...]
    by_kind: dict[str, list[str]]
    tasks: tuple[str, ...]
    skills: tuple[str, ...]
    candidates: tuple[str, ...]
    artifacts: tuple[str, ...]
    quarantined_count: int = 0
    reason: str = ""


class ProvenanceStore:
    """SQLite-backed provenance lineage graph and quarantine controller."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        with self.store.transaction() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS provenance_nodes (
                    node_id TEXT PRIMARY KEY,
                    node_kind TEXT NOT NULL,
                    source_digest TEXT NOT NULL,
                    trust_tier TEXT NOT NULL,
                    integrity TEXT NOT NULL,
                    source_principal TEXT NOT NULL DEFAULT '',
                    source_session TEXT NOT NULL DEFAULT '',
                    root_task_id TEXT NOT NULL DEFAULT '',
                    writer_channel TEXT NOT NULL,
                    quarantined INTEGER NOT NULL DEFAULT 0,
                    quarantine_reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    expires_at REAL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            db.execute(
                """
                CREATE INDEX IF NOT EXISTS provenance_nodes_digest
                ON provenance_nodes(source_digest)
                """
            )
            db.execute(
                """
                CREATE INDEX IF NOT EXISTS provenance_nodes_task
                ON provenance_nodes(root_task_id)
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS provenance_edges (
                    parent_id TEXT NOT NULL,
                    child_id TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (parent_id, child_id, relation)
                )
                """
            )
            db.execute(
                """
                CREATE INDEX IF NOT EXISTS provenance_edges_parent
                ON provenance_edges(parent_id)
                """
            )
            db.execute(
                """
                CREATE INDEX IF NOT EXISTS provenance_edges_child
                ON provenance_edges(child_id)
                """
            )

    def admit_write(
        self,
        record: ProvenanceRecord,
        *,
        writer_channel: WriterChannel,
    ) -> str:
        if not record.node_id.strip() or not record.source_digest.strip():
            raise ATRError("provenance_invalid", "node_id and source_digest must be non-empty")
        allowed_tiers = _ALLOWED_CHANNEL_TIERS.get(writer_channel)
        if allowed_tiers is None:
            raise ATRError("memory_write_denied", f"unknown writer channel: {writer_channel!r}")
        if record.trust_tier not in allowed_tiers:
            raise ATRError(
                "memory_write_denied",
                f"channel {writer_channel!r} cannot write to trust tier {record.trust_tier!r}",
            )

        ts = time.time() if record.created_at is None else record.created_at
        with self.store.transaction() as db:
            blocked_digest = db.execute(
                "SELECT 1 FROM provenance_nodes WHERE source_digest=? AND quarantined=1 LIMIT 1",
                (record.source_digest,),
            ).fetchone()
            if blocked_digest is not None:
                raise ATRError(
                    "source_quarantined",
                    f"source digest {record.source_digest!r} is quarantined",
                )
            existing = db.execute(
                "SELECT quarantined FROM provenance_nodes WHERE node_id=?",
                (record.node_id,),
            ).fetchone()
            if existing is not None:
                if existing["quarantined"]:
                    raise ATRError("source_quarantined", f"node {record.node_id!r} is quarantined")
                raise ATRError("provenance_conflict", f"node {record.node_id!r} already exists")

            db.execute(
                """
                INSERT INTO provenance_nodes(
                    node_id, node_kind, source_digest, trust_tier, integrity,
                    source_principal, source_session, root_task_id, writer_channel,
                    quarantined, quarantine_reason, created_at, expires_at, metadata_json
                ) VALUES (?,?,?,?,?,?,?,?,?,0,'',?,?,?)
                """,
                (
                    record.node_id,
                    record.node_kind,
                    record.source_digest,
                    str(record.trust_tier),
                    str(record.integrity),
                    record.source_principal,
                    record.source_session,
                    record.root_task_id,
                    writer_channel,
                    ts,
                    record.expires_at,
                    canonical(record.metadata),
                ),
            )
        return record.node_id

    def promote(
        self,
        node_id: str,
        *,
        target_tier: TrustTier = TrustTier.CURATED_KNOWLEDGE,
        host_review_ref: str | None = None,
    ) -> None:
        """Promote an unverified experience only after explicit host review."""
        if target_tier == TrustTier.IMMUTABLE_POLICY:
            raise ATRError(
                "promotion_denied",
                "immutable policy entries must be admitted via policy_release channel",
            )
        if not host_review_ref or not host_review_ref.strip():
            raise ATRError(
                "promotion_denied",
                "unverified experience cannot auto-promote without host review",
            )
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT * FROM provenance_nodes WHERE node_id=?",
                (node_id,),
            ).fetchone()
            if row is None:
                raise ATRError("not_found", f"provenance node {node_id!r} not found")
            if row["quarantined"]:
                raise ATRError("source_quarantined", f"cannot promote quarantined node {node_id!r}")
            tainted_ancestor = db.execute(
                """
                WITH RECURSIVE ancestors(id) AS (
                    SELECT parent_id FROM provenance_edges WHERE child_id=?
                    UNION
                    SELECT e.parent_id FROM provenance_edges e
                    JOIN ancestors a ON e.child_id = a.id
                )
                SELECT n.node_id FROM provenance_nodes n
                JOIN ancestors a ON a.id = n.node_id
                WHERE n.quarantined = 1
                LIMIT 1
                """,
                (node_id,),
            ).fetchone()
            if tainted_ancestor is not None:
                raise ATRError(
                    "source_quarantined",
                    f"ancestor {tainted_ancestor['node_id']!r} is quarantined",
                )
            metadata = json.loads(row["metadata_json"])
            metadata["host_review_ref"] = host_review_ref.strip()
            db.execute(
                "UPDATE provenance_nodes SET trust_tier=?, metadata_json=? WHERE node_id=?",
                (str(target_tier), canonical(metadata), node_id),
            )

    def link(
        self,
        parent_id: str,
        child_id: str,
        relation: str = "derived_from",
        *,
        now: float | None = None,
    ) -> None:
        if not relation.strip():
            raise ATRError("provenance_invalid", "relation must be non-empty")
        ts = time.time() if now is None else now
        with self.store.transaction() as db:
            parent = db.execute(
                "SELECT quarantined FROM provenance_nodes WHERE node_id=?",
                (parent_id,),
            ).fetchone()
            child = db.execute(
                "SELECT quarantined FROM provenance_nodes WHERE node_id=?",
                (child_id,),
            ).fetchone()
            if parent is None or child is None:
                raise ATRError("not_found", "both parent and child provenance nodes must exist")
            if parent["quarantined"]:
                raise ATRError(
                    "source_quarantined",
                    f"cannot derive from quarantined source {parent_id!r}",
                )
            db.execute(
                """
                INSERT OR IGNORE INTO provenance_edges(parent_id, child_id, relation, created_at)
                VALUES (?,?,?,?)
                """,
                (parent_id, child_id, relation, ts),
            )

    def _collect_impact_rows(
        self, db: sqlite3.Connection, source_id_or_digest: str
    ) -> list[sqlite3.Row]:
        return db.execute(
            """
            WITH RECURSIVE impacted(node_id) AS (
                SELECT node_id FROM provenance_nodes
                WHERE node_id = ? OR source_digest = ?
                UNION
                SELECT e.child_id FROM provenance_edges e
                JOIN impacted i ON e.parent_id = i.node_id
            )
            SELECT n.node_id, n.node_kind, n.root_task_id, n.quarantined
            FROM provenance_nodes n
            JOIN impacted i ON i.node_id = n.node_id
            ORDER BY n.node_id
            """,
            (source_id_or_digest, source_id_or_digest),
        ).fetchall()

    @staticmethod
    def _build_report(
        source_query: str,
        rows: list[sqlite3.Row],
        *,
        quarantined_count: int = 0,
        reason: str = "",
    ) -> ImpactReport:
        node_ids: list[str] = []
        by_kind: dict[str, list[str]] = {}
        tasks: set[str] = set()
        skills: list[str] = []
        candidates: list[str] = []
        artifacts: list[str] = []

        for row in rows:
            nid = str(row["node_id"])
            kind = str(row["node_kind"])
            node_ids.append(nid)
            by_kind.setdefault(kind, []).append(nid)
            if row["root_task_id"]:
                tasks.add(str(row["root_task_id"]))
            if kind == "task":
                tasks.add(nid)
            elif kind == "skill":
                skills.append(nid)
            elif kind == "candidate":
                candidates.append(nid)
            elif kind == "artifact":
                artifacts.append(nid)

        return ImpactReport(
            source_query=source_query,
            node_ids=tuple(node_ids),
            by_kind=by_kind,
            tasks=tuple(sorted(tasks)),
            skills=tuple(skills),
            candidates=tuple(candidates),
            artifacts=tuple(artifacts),
            quarantined_count=quarantined_count,
            reason=reason,
        )

    def impact_radius(self, source_id_or_digest: str) -> ImpactReport:
        with self.store.lock:
            rows = self._collect_impact_rows(self.store.db, source_id_or_digest)
        return self._build_report(source_id_or_digest, rows)

    def quarantine_source(
        self,
        source_id_or_digest: str,
        *,
        reason: str,
    ) -> ImpactReport:
        with self.store.transaction() as db:
            rows = self._collect_impact_rows(db, source_id_or_digest)
            ids = [str(row["node_id"]) for row in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                db.execute(
                    f"""
                    UPDATE provenance_nodes
                    SET quarantined=1, quarantine_reason=?
                    WHERE node_id IN ({placeholders})
                    """,
                    (reason, *ids),
                )
        return self._build_report(
            source_id_or_digest,
            rows,
            quarantined_count=len(ids),
            reason=reason,
        )

    def is_quarantined(self, node_id_or_digest: str) -> bool:
        row = self.store.one(
            """
            SELECT 1 AS hit FROM provenance_nodes
            WHERE (node_id=? OR source_digest=?) AND quarantined=1
            LIMIT 1
            """,
            (node_id_or_digest, node_id_or_digest),
        )
        return row is not None

    def active_nodes(
        self,
        *,
        trust_tier: TrustTier | None = None,
        node_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["quarantined=0"]
        params: list[Any] = []
        if trust_tier is not None:
            clauses.append("trust_tier=?")
            params.append(str(trust_tier))
        if node_kind is not None:
            clauses.append("node_kind=?")
            params.append(node_kind)
        sql = f"SELECT * FROM provenance_nodes WHERE {' AND '.join(clauses)} ORDER BY created_at, node_id"
        return self.store.rows(sql, tuple(params))

    def quarantined_refs(self) -> set[str]:
        rows = self.store.rows(
            "SELECT node_id, source_digest FROM provenance_nodes WHERE quarantined=1"
        )
        refs: set[str] = set()
        for row in rows:
            refs.add(str(row["node_id"]))
            refs.add(str(row["source_digest"]))
        return refs
