"""Project-local evidence for declarative tools. No raw source, labels or file names."""

from __future__ import annotations

import ast
import json
import sqlite3
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from atr import adaptive

type Program = dict[str, Any]


def adapter(kind: str) -> Any:
    if kind == "python":
        from atr import recipe_python

        return recipe_python
    if kind == "research":
        from atr import recipe_research

        return recipe_research
    raise ValueError("unknown domain")


def fingerprint(kind: str, raw: bytes) -> str:
    """Formatting, comments, row and column reordering cannot create fresh evidence."""
    if kind == "python":
        from atr.recipe_python import _imports

        tree = ast.parse(raw.decode("utf-8-sig"))
        # Only a deduplication key. Never apply these edits to the artifact.
        aliases = {}
        for name, binding in _imports(tree, 3).items():
            alias = binding.alias
            if alias.asname:
                aliases[name] = binding.module + ("." + alias.name if binding.owner else "")
                alias.asname = None
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in aliases:
                node.id = aliases[node.id]
        return adaptive.key(ast.dump(tree))
    from atr.recipe_research import _VALUE, _table

    names, rows = _table(raw)
    keys = sorted(names)

    def value(s: str) -> str:
        return str(Fraction(s)) if _VALUE.fullmatch(s) else s

    return adaptive.key(keys, sorted([value(r[k]) for k in keys] for r in rows))


def schema(kind: str, raw: bytes) -> str:
    if kind == "python":
        return ""
    from atr.recipe_research import _table

    return adaptive.key(sorted(_table(raw)[0]))


def _schema(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS recipe_votes(
        project TEXT, kind TEXT, family TEXT, digest TEXT, body TEXT, sample TEXT,
        thread TEXT, turn TEXT, at REAL, active INTEGER,
        PRIMARY KEY(project,kind,family,digest,sample))""")
    db.execute("""CREATE TABLE IF NOT EXISTS recipe_outputs(
        project TEXT, kind TEXT, generated TEXT, thread TEXT, turn TEXT, at REAL, parents TEXT,
        PRIMARY KEY(thread,turn))""")
    db.execute("CREATE INDEX IF NOT EXISTS by_generated ON recipe_outputs(project,kind,generated)")


def _exists(db: sqlite3.Connection) -> bool:
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='recipe_votes'"
        ).fetchone()
    )


def prune(db: sqlite3.Connection, now: float) -> None:
    if not _exists(db):
        return
    for name, limit in (("recipe_votes", 1024), ("recipe_outputs", 4096)):
        db.execute(f"DELETE FROM {name} WHERE at<?", (now - adaptive.WINDOW,))
        db.execute(
            f"DELETE FROM {name} WHERE rowid IN (SELECT rowid FROM {name} ORDER BY at DESC LIMIT -1 OFFSET ?)",
            (limit,),
        )


def _rows(db: sqlite3.Connection, project: str, kind: str, now: float) -> list[sqlite3.Row]:
    if not _exists(db):
        return []
    return db.execute(
        """SELECT family,digest,body,sample,thread,turn,active FROM recipe_votes
           WHERE project=? AND kind=? AND at BETWEEN ? AND ? ORDER BY rowid""",
        (project, kind, now - adaptive.WINDOW, now),
    ).fetchall()


def _revision(rows: list[sqlite3.Row]) -> str:
    return adaptive.key([list(row) for row in rows])


@dataclass(frozen=True)
class Candidate:
    program: Program
    digest: str
    support: int
    columns: str


@dataclass(frozen=True)
class Snapshot:
    project: str
    kind: str
    revision: str
    candidates: dict[str, Candidate]


def snapshot(home: Path | None, kind: str, now: float) -> Snapshot:
    project = adaptive._project(Path.cwd())
    rows: list[sqlite3.Row] = []
    if home is not None:
        with adaptive.connect(home, create=False) as db:
            rows = _rows(db, project, kind, now)
    module = adapter(kind)
    library: dict[str, Candidate] = {}
    for row in rows:
        if not row["active"]:
            continue
        family, digest, body = row["family"], row["digest"], row["body"]
        if not isinstance(body, str) or len(body) > 16384:
            raise ValueError("bad program size")
        program, columns = json.loads(body)
        if (
            not module.validate(program)
            or not isinstance(columns, str)
            or adaptive.key(module.family(program), columns) != family
            or digest != adaptive.key("derive-v1", project, kind, family, program)
        ):
            raise ValueError("invalid stored program")
        current = library.get(family)
        if current and current.digest != digest:
            raise ValueError("conflicting evidence")
        library[family] = Candidate(program, digest, current.support + 1 if current else 1, columns)
    return Snapshot(project, kind, _revision(rows), library)


@dataclass(frozen=True)
class Evidence:
    state: Snapshot
    generated: str
    sample: str = ""
    reference: str = ""
    parents: tuple[str, ...] = ()
    columns: str = ""
    rejected: tuple[str, ...] = ()

    def commit(
        self, db: sqlite3.Connection, now: float, thread: str, turn: str, program: Program
    ) -> bool:
        s = self.state
        if adaptive._project(Path.cwd()) != s.project:
            return False
        _schema(db)
        rows = _rows(db, s.project, s.kind, now)
        if _revision(rows) != s.revision:
            return False
        if self.rejected:
            for digest in self.rejected:
                db.execute(
                    "UPDATE recipe_votes SET active=0 WHERE project=? AND kind=? AND digest=?",
                    (s.project, s.kind, digest),
                )
            return True
        origin = turn
        if self.sample:
            module = adapter(s.kind)
            family = adaptive.key(module.family(program), self.columns)
            digest = adaptive.key("derive-v1", s.project, s.kind, family, program)
            body = json.dumps([program, self.columns], ensure_ascii=False, separators=(",", ":"))
            if not module.validate(program) or len(body) > 16384:
                return False
            replay = any(
                r["family"] == family
                and r["digest"] == digest
                and (r["sample"] == self.sample or r["thread"] == thread)
                for r in rows
            )
            own_label = db.execute(
                "SELECT 1 FROM recipe_outputs WHERE project=? AND kind=? AND generated=? AND at>=?",
                (s.project, s.kind, self.reference, now - adaptive.WINDOW),
            ).fetchone()
            # A hook preview and a workbench delivery in one conversation
            # have different turn IDs but contribute exactly one vote.
            for row in rows:
                if (
                    row["thread"] == thread
                    and row["digest"] == digest
                    and row["sample"] == self.sample
                ):
                    origin = row["turn"]
                    break
            if not replay and not own_label and self.reference != self.generated:
                db.execute(
                    """UPDATE recipe_votes SET active=0 WHERE project=? AND kind=?
                       AND family=? AND digest<>? AND active=1""",
                    (s.project, s.kind, family, digest),
                )
                db.execute(
                    "INSERT INTO recipe_votes VALUES (?,?,?,?,?,?,?,?,?,1)",
                    (s.project, s.kind, family, digest, body, self.sample, thread, turn, now),
                )
        db.execute(
            "INSERT INTO recipe_outputs VALUES (?,?,?,?,?,?,?)",
            (
                s.project,
                s.kind,
                self.generated,
                thread,
                turn,
                now,
                json.dumps([origin, self.parents]),
            ),
        )
        return True


def retract(db: sqlite3.Connection, thread: str, turn: str) -> None:
    if not _exists(db):
        return
    db.execute("UPDATE recipe_votes SET active=0 WHERE thread=? AND turn=?", (thread, turn))
    use = db.execute(
        "SELECT project,kind,parents FROM recipe_outputs WHERE thread=? AND turn=?", (thread, turn)
    ).fetchone()
    if use:
        origin, parents = json.loads(use["parents"])
        db.execute("UPDATE recipe_votes SET active=0 WHERE thread=? AND turn=?", (thread, origin))
        for digest in parents:
            db.execute(
                "UPDATE recipe_votes SET active=0 WHERE project=? AND kind=? AND digest=?",
                (use["project"], use["kind"], digest),
            )


def summary(db: sqlite3.Connection, project: str, now: float) -> dict[str, int]:
    counts: dict[str, int] = {}
    retired = 0
    for kind in ("python", "research"):
        for row in _rows(db, project, kind, now):
            if row["active"]:
                counts[row["digest"]] = counts.get(row["digest"], 0) + 1
            else:
                retired += 1
    return dict(
        samples=sum(counts.values()),
        eligible=sum(n >= 2 for n in counts.values()),
        retired_samples=retired,
        candidates=len(counts),
    )
