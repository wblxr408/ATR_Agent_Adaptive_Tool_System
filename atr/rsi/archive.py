"""Persistent host observations, scoped elite cells and deterministic search selection."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable

from atr.errors import ATRError
from atr.models import Json, canonical
from atr.rsi.contracts import CandidateRecord, FitnessVector
from atr.storage import Store


def is_admissible(fitness: FitnessVector) -> bool:
    return not (fitness.protected_failures or fitness.unknown_cases or fitness.unauthorized_effects)


def pareto_dominates(
    a: FitnessVector, b: FitnessVector, *, latency_tol_ms: float = 5.0,
) -> bool:
    if not is_admissible(a):
        return False
    if not is_admissible(b):
        return True
    left = (a.fixed_cases, -a.regressions, -a.tool_calls, -a.model_calls, -a.wire_bytes, -a.body_bytes)
    right = (b.fixed_cases, -b.regressions, -b.tool_calls, -b.model_calls, -b.wire_bytes, -b.body_bytes)
    return (a.latency_ms <= b.latency_ms + latency_tol_ms
            and all(x >= y for x, y in zip(left, right, strict=True))
            and (left != right or a.latency_ms + latency_tol_ms < b.latency_ms))


def pareto_front(records: Iterable[CandidateRecord]) -> list[CandidateRecord]:
    valid = [r for r in records if is_admissible(r.fitness) and r.state not in {"retired", "rejected"}]
    return [r for r in valid if not any(pareto_dominates(s.fitness, r.fitness) for s in valid)]


def niche_key(diagnostic_cause: str, edit_scope: str, call_delta_bucket: str,
              size_delta_bucket: str) -> str:
    return canonical([diagnostic_cause, edit_scope, call_delta_bucket, size_delta_bucket])


def _cell(record: CandidateRecord) -> str:
    return niche_key(record.diagnostic_cause, record.edit_scope, record.call_delta_bucket,
                     record.size_delta_bucket)


def _scope(record: CandidateRecord) -> str:
    return canonical([record.artifact_kind, record.base_version, record.policy_revision,
                      record.pool_revision])


def _rank(record: CandidateRecord) -> tuple[int, int, int, int, int, int, float, str]:
    f = record.fitness
    return (-f.fixed_cases, f.regressions, f.tool_calls, f.model_calls, f.wire_bytes,
            f.body_bytes, f.latency_ms, record.id)


_TABLES = (
    """CREATE TABLE IF NOT EXISTS rsi_candidates (
       id TEXT PRIMARY KEY, project TEXT NOT NULL, artifact_id TEXT NOT NULL, scope TEXT NOT NULL,
       data TEXT NOT NULL, state TEXT NOT NULL, selections INTEGER NOT NULL DEFAULT 0,
       children INTEGER NOT NULL DEFAULT 0, reward REAL NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS rsi_fitness (
       candidate_id TEXT PRIMARY KEY REFERENCES rsi_candidates(id), data TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS rsi_cells (
       project TEXT NOT NULL, artifact_id TEXT NOT NULL, scope TEXT NOT NULL, niche TEXT NOT NULL,
       candidate_id TEXT PRIMARY KEY REFERENCES rsi_candidates(id))""",
    """CREATE TABLE IF NOT EXISTS rsi_operator_stats (
       project TEXT NOT NULL, artifact_id TEXT NOT NULL, operator TEXT NOT NULL,
       attempts INTEGER NOT NULL, reward REAL NOT NULL,
       PRIMARY KEY(project, artifact_id, operator))""",
)


class RSIArchive:
    def __init__(self, store: Store) -> None:
        self.store = store
        with store.transaction() as db:
            for statement in _TABLES:
                db.execute(statement)

    def records(self, project: str, artifact_id: str, *, elite_only: bool = False) -> list[CandidateRecord]:
        query = """SELECT c.data,c.state,f.data AS fitness FROM rsi_candidates c
                   JOIN rsi_fitness f ON f.candidate_id=c.id"""
        if elite_only:
            query += " JOIN rsi_cells e ON e.candidate_id=c.id"
        rows = self.store.rows(query + " WHERE c.project=? AND c.artifact_id=? ORDER BY c.id",
                               (project, artifact_id))
        return [CandidateRecord(**json.loads(row["data"]), state=row["state"],
                                fitness=json.loads(row["fitness"])) for row in rows]

    def elites(self, project: str, artifact_id: str) -> list[CandidateRecord]:
        return self.records(project, artifact_id, elite_only=True)

    def _refresh(self, db: sqlite3.Connection, project: str, artifact_id: str) -> None:
        # Never compare scores from different frozen tasks or publication parents.
        cells: dict[tuple[str, str], list[CandidateRecord]] = defaultdict(list)
        for r in self.records(project, artifact_id):
            if is_admissible(r.fitness) and r.state not in {"retired", "rejected"}:
                cells[_scope(r), _cell(r)].append(r)
        db.execute("DELETE FROM rsi_cells WHERE project=? AND artifact_id=?", (project, artifact_id))
        for (scope, niche), group in cells.items():
            for r in sorted(pareto_front(group), key=_rank)[:3]:
                db.execute("INSERT INTO rsi_cells VALUES (?,?,?,?,?)",
                           (project, artifact_id, scope, niche, r.id))

    def insert(self, record: CandidateRecord) -> None:
        owner = record.project, record.artifact_id
        data = canonical(record.model_dump(mode="json", exclude={"state", "fitness"}))
        fitness = canonical(record.fitness)
        with self.store.transaction() as db:
            existing = db.execute(
                """SELECT c.data,f.data AS fitness FROM rsi_candidates c
                   JOIN rsi_fitness f ON f.candidate_id=c.id WHERE c.id=?""", (record.id,),
            ).fetchone()
            if existing:
                if (existing["data"], existing["fitness"]) != (data, fitness):
                    raise ATRError("candidate_conflict", "candidate identity already has different evidence")
                return
            valid = is_admissible(record.fitness) and record.state != "rejected"
            gain = record.fitness.fixed_cases - record.fitness.regressions
            reward = max(0, gain) / (1 + abs(gain)) if valid else 0.0
            if record.parent_id:
                if not db.execute(
                    """UPDATE rsi_candidates SET children=children+1,reward=reward+?
                       WHERE project=? AND artifact_id=? AND id=?""", (reward, *owner, record.parent_id),
                ).rowcount:
                    raise ATRError("search_parent", "parent is outside this project or artifact")
            db.execute(
                "INSERT INTO rsi_candidates(id,project,artifact_id,scope,data,state) VALUES (?,?,?,?,?,?)",
                (record.id, *owner, _scope(record), data, record.state if valid else "rejected"),
            )
            db.execute("INSERT INTO rsi_fitness VALUES (?,?)", (record.id, fitness))
            db.execute(
                """INSERT INTO rsi_operator_stats VALUES (?,?,?,1,?)
                   ON CONFLICT(project,artifact_id,operator) DO UPDATE SET
                   attempts=attempts+1,reward=reward+excluded.reward""", (*owner, record.operator, reward))
            self._refresh(db, *owner)

    def operator_stats(self, project: str, artifact_id: str) -> dict[str, Json]:
        return {r["operator"]: r for r in self.store.rows(
            "SELECT operator,attempts,reward FROM rsi_operator_stats WHERE project=? AND artifact_id=?",
            (project, artifact_id))}

    def select_parent(
        self, project: str, artifact_id: str, *, exploration_c: float = 1.414,
        novelty_weight: float = 0.2, cost_weight: float = 0.1,
    ) -> CandidateRecord | None:
        owner = project, artifact_id
        with self.store.transaction() as db:
            options = self.elites(*owner)
            if not options:
                return None
            stats = {row["id"]: row for row in self.store.rows(
                """SELECT id,selections,children,reward FROM rsi_candidates
                   WHERE project=? AND artifact_id=?""", owner)}
            operators = self.operator_stats(*owner)
            log_total = 2 * math.log1p(sum(r["selections"] for r in stats.values()))
            occupancy = Counter(_cell(r) for r in options)

            def score(r: CandidateRecord) -> float:
                history, op = stats[r.id], operators[r.operator]
                prior = op["reward"] / op["attempts"]
                mean = (history["reward"] + prior) / (1 + history["children"])
                bonus = exploration_c * math.sqrt(log_total / (1 + history["selections"]))
                f = r.fitness
                cost = math.log1p(f.tool_calls + f.model_calls + f.latency_ms / 1000 + f.wire_bytes / 1024)
                return mean + bonus + novelty_weight / occupancy[_cell(r)] - cost_weight * cost

            winner = min(options, key=lambda r: (-score(r), _rank(r)))
            db.execute("UPDATE rsi_candidates SET selections=selections+1 WHERE id=?", (winner.id,))
            return winner

    def mark_audited(self, project: str, artifact_id: str, candidate_id: str) -> None:
        with self.store.transaction() as db:
            db.execute("""UPDATE rsi_candidates SET state='audited' WHERE project=? AND artifact_id=?
                          AND id=? AND state='active'""", (project, artifact_id, candidate_id))

    def mark_rejected(self, project: str, artifact_id: str, candidate_id: str) -> None:
        with self.store.transaction() as db:
            db.execute(
                """UPDATE rsi_candidates SET state='rejected'
                   WHERE project=? AND artifact_id=? AND id=? AND state IN ('active', 'audited')""",
                (project, artifact_id, candidate_id),
            )
            self._refresh(db, project, artifact_id)

    def retire_dominated(self, project: str, artifact_id: str) -> list[str]:
        """Remove search eligibility only. Keep all parent, audit and publication records."""
        with self.store.transaction() as db:
            groups: dict[str, list[CandidateRecord]] = defaultdict(list)
            for r in self.records(project, artifact_id):
                groups[_scope(r)].append(r)
            retired = []
            for group in groups.values():
                keep = {r.id for r in pareto_front(group)}
                for r in group:
                    if r.id not in keep and r.state == "active":
                        db.execute("UPDATE rsi_candidates SET state='retired' WHERE id=?", (r.id,))
                        retired.append(r.id)
            self._refresh(db, project, artifact_id)
            return retired
