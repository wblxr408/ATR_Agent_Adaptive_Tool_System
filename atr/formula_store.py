"""Scoped experience for integer programs. A retrieval never authorizes execution.

The host owns the SQLite transaction and the independent grading of each sample.
Only pre-bound digests and small, validated pure programs may enter this table.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import groupby
from operator import itemgetter

from atr import adaptive
from atr.formula_program import validate

_VERSION = "formula-1"
_PROGRAMS = 8
_VOTES = 4
_SCOPES = 128
_DIGEST = re.compile("[0-9a-f]{64}")


def _scope(now: float, *keys: str) -> None:
    if (
        type(now) not in (int, float)
        or not 0 < now < 2**53
        or not math.isfinite(now)
        or any(type(s) is not str or not _DIGEST.fullmatch(s) for s in keys)
    ):
        raise ValueError("invalid formula binding")


def _encode(program: list) -> str:
    validate(program)
    return json.dumps(program, separators=(",", ":"), allow_nan=False)


@dataclass
class _History:
    active: dict[str, set[str]] = field(default_factory=dict)
    blocked: set[str] = field(default_factory=set)
    families: dict[str, list[str]] = field(default_factory=dict)

    def choice(self) -> str | None:
        if len(self.active) != 1 or len(self.blocked) + 1 >= _PROGRAMS:
            return None
        body, votes = next(iter(self.active.items()))
        return body if len(votes) >= 2 else None


def _versioned(db: sqlite3.Connection) -> bool:
    return any(row[1] == "family" for row in db.execute("PRAGMA table_info(formula_evidence)"))


def _history(db: sqlite3.Connection, project: str, contract: str, now: float) -> _History | None:
    # Do not open two additional DB snapshots to discover the schema for every
    # lookup. Legacy databases can supply exact matches only, never a family.
    args = (project, contract, now - adaptive.WINDOW, _PROGRAMS * _VOTES + 1)
    try:
        try:
            rows = db.execute(
                """SELECT body,sample,passed,at,proof,members,family FROM formula_evidence
                WHERE project=? AND contract=? AND at>=? LIMIT ?""",
                args,
            )
        except sqlite3.OperationalError as exc:
            if str(exc) != "no such column: family" or _versioned(db):
                return None
            rows = db.execute(
                """SELECT body,sample,passed,at,proof,members,NULL FROM formula_evidence
                WHERE project=? AND contract=? AND at>=? LIMIT ?""",
                args,
            )
        return _decode(rows, project, contract, now)
    except sqlite3.Error:
        return None


def _decode(
    rows: Iterable[sqlite3.Row], project: str, contract: str, now: float
) -> _History | None:
    # Revalidate even in a local database. A missing or damaged binding
    # disqualifies the entire contract, never just its conflicting evidence.
    result = _History()
    try:
        _scope(now, project, contract)
        for row in rows:
            body, sample, passed, at, proof, members, family = row[:7]
            _scope(at, sample)
            if family is not None:
                _scope(at, family)
            if (
                at > now
                or passed not in (0, 1)
                or type(body) is not str
                or len(body) > 256
                or type(members) is not str
                or len(members) > 128 * 65
                # The AST may be shared by independent votes. Each vote still
                # carries its own timestamp, membership and integrity binding.
                or (body not in result.active and _encode(json.loads(body)) != body)
                or proof
                != adaptive.key(
                    _VERSION,
                    project,
                    contract,
                    body,
                    sample,
                    passed,
                    float(at),
                    members,
                    *((family,) if family is not None else ()),
                )
            ):
                return None
            if passed:
                result.active.setdefault(body, set()).add(sample)
                if family:
                    result.families.setdefault(body, []).append(family)
            else:
                result.blocked.add(body)
        if (
            len(result.active) + len(result.blocked) > _PROGRAMS
            or result.blocked.intersection(result.active)
            or any(len(v) > _VOTES for v in result.active.values())
        ):
            return None
    except (ValueError, TypeError, sqlite3.Error):
        return None
    return result


def record(
    db: sqlite3.Connection,
    project: str,
    contract: str,
    sample: str,
    program: list,
    now: float,
    *,
    passed: bool,
    members: tuple[str, ...] = (),
    family: str | None = None,
    owner: tuple[str, str] | None = None,
) -> None:
    """Record one distinct host judgment. Negative evidence always wins."""
    if type(passed) is not bool or type(members) is not tuple or len(members) > 128:
        raise ValueError("invalid formula evidence")
    _scope(now, project, contract, sample, *members)
    if family is not None:
        _scope(now, family)
    if owner is not None:
        if not passed or type(owner) is not tuple or len(owner) != 2:
            raise ValueError("invalid formula owner")
        _scope(now, *owner)
    body = _encode(program)
    # Get the writer lock before reading any decision state. Never commit a
    # surrounding native turn or displace a live counterexample under pressure.
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    db.execute("""CREATE TABLE IF NOT EXISTS formula_evidence(
        project TEXT NOT NULL,contract TEXT NOT NULL,body TEXT NOT NULL,
        sample TEXT NOT NULL,passed INTEGER NOT NULL,at REAL NOT NULL,
        proof TEXT NOT NULL,members TEXT NOT NULL,family TEXT,
        PRIMARY KEY(project,contract,body,sample))""")
    if not _versioned(db):
        db.execute("ALTER TABLE formula_evidence ADD COLUMN family TEXT")
    db.execute(
        "CREATE INDEX IF NOT EXISTS formula_by_family ON formula_evidence(project,family,contract)"
    )
    db.execute("DELETE FROM formula_evidence WHERE at<?", (now - adaptive.WINDOW,))
    scope = (project, contract)
    programs = {
        r[0]
        for r in db.execute(
            "SELECT DISTINCT body FROM formula_evidence WHERE project=? AND contract=? LIMIT ?",
            (*scope, _PROGRAMS),
        )
    }
    if not programs:
        if (
            db.execute(
                "SELECT COUNT(DISTINCT contract) FROM formula_evidence WHERE project=?", (project,)
            ).fetchone()[0]
            >= _SCOPES
        ):
            return
        if (
            db.execute(
                "SELECT COUNT(*) FROM (SELECT DISTINCT project,contract FROM formula_evidence)"
            ).fetchone()[0]
            >= _SCOPES * 4
        ):
            return
    if body not in programs and len(programs) >= _PROGRAMS:
        return
    args = (*scope, body)
    prior = db.execute(
        """SELECT sample,passed,members FROM formula_evidence
        WHERE project=? AND contract=? AND body=? LIMIT ?""",
        (*args, _VOTES),
    ).fetchall()
    if any(not row[1] for row in prior):
        return
    if passed:
        if len(prior) >= _VOTES:
            return
        for old, _, items in prior:
            if (
                old == sample
                or bool(items) != bool(members)
                or set(items.split()).intersection(members)
            ):
                return
    else:
        db.execute("DELETE FROM formula_evidence WHERE project=? AND contract=? AND body=?", args)
        members = ()
    membership = " ".join(sorted(set(members)))
    proof = adaptive.key(
        _VERSION,
        *args,
        sample,
        int(passed),
        float(now),
        membership,
        *((family,) if family is not None else ()),
    )
    columns = "project,contract,body,sample,passed,at,proof,members,family"
    values = (*args, sample, int(passed), float(now), proof, membership, family)
    if owner is None:
        db.execute(f"INSERT INTO formula_evidence ({columns}) VALUES(?,?,?,?,?,?,?,?,?)", values)
        return
    # Ownership exists only on the new positive row. Old records are never
    # adopted by a retry. Withdrawal and expiry remove the binding with the row.
    try:
        names = {row[1] for row in db.execute("PRAGMA table_info(formula_evidence)")}
        if "owner" not in names:
            db.execute("ALTER TABLE formula_evidence ADD COLUMN owner TEXT")
        if "seal" not in names:
            db.execute("ALTER TABLE formula_evidence ADD COLUMN seal TEXT")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS formula_owner
                    ON formula_evidence(owner) WHERE owner IS NOT NULL""")
        identity = adaptive.key("formula-owner", *owner)
        seal = adaptive.key("formula-vote", identity, proof)
        db.execute(
            f"INSERT INTO formula_evidence ({columns},owner,seal) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (*values, identity, seal),
        )
    except sqlite3.Error as exc:
        raise ValueError("cannot bind formula vote") from exc


def retract_vote(db: sqlite3.Connection, thread: str, turn: str, now: float) -> bool:
    """Remove exactly the host's current positive vote, never a counterexample."""
    try:
        _scope(now, thread, turn)
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        owner = adaptive.key("formula-owner", thread, turn)
        rows = db.execute(
            """SELECT body,sample,passed,at,proof,members,family,project,contract,seal
                       FROM formula_evidence WHERE owner=? LIMIT 2""",
            (owner,),
        ).fetchall()
        if len(rows) != 1:
            return False
        row = rows[0]
        project, contract, seal = row[7:]
        if (
            row[2] != 1
            or not now - adaptive.WINDOW <= row[3] <= now
            or seal != adaptive.key("formula-vote", owner, row[4])
            or not _decode(rows, project, contract, now)
        ):
            return False
        return (
            db.execute(
                "DELETE FROM formula_evidence WHERE owner=? AND seal=? AND proof=? AND passed=1",
                (owner, seal, row[4]),
            ).rowcount
            == 1
        )
    except (sqlite3.Error, ValueError, TypeError):
        return False


def snapshot(
    db: sqlite3.Connection, project: str, contract: str, now: float
) -> tuple[list | None, list[list], list[list]]:
    """Return the selection, vetoed versions and all live proposals from one read."""
    _scope(now, project, contract)
    history = _history(db, project, contract, now)
    if not history:
        return None, [], []
    body = history.choice()
    return (
        json.loads(body) if body else None,
        [json.loads(x) for x in sorted(history.blocked)],
        [json.loads(x) for x in sorted(history.active)],
    )


def previous_sample(
    db: sqlite3.Connection, project: str, contract: str, sample: str, program: list, now: float
) -> bool:
    """The same observations can be rechecked, never counted a second time."""
    _scope(now, project, contract, sample)
    history = _history(db, project, contract, now)
    return bool(
        history
        and len(history.active) == 1
        and sample in history.active.get(_encode(program), set())
    )


def library(db: sqlite3.Connection, project: str, family: str, now: float) -> list[list]:
    """Fetch independently bound formulas in one read, including all vetoes."""
    _scope(now, project, family)
    found: set[str] = set()
    try:
        rows = db.execute(
            """SELECT body,sample,passed,at,proof,members,family,contract
            FROM formula_evidence
            WHERE project=? AND at>=? AND contract IN
                (SELECT contract FROM formula_evidence
                 WHERE project=? AND family=? AND at>=?)
            ORDER BY contract LIMIT ?""",
            (
                project,
                now - adaptive.WINDOW,
                project,
                family,
                now - adaptive.WINDOW,
                _SCOPES * _PROGRAMS * _VOTES + 1,
            ),
        )
        for scope, group in groupby(rows, key=itemgetter(7)):
            history = _decode(group, project, scope, now)
            if not history or not (body := history.choice()):
                continue
            bindings = history.families.get(body, [])
            if len(bindings) >= 2 and set(bindings) == {family}:
                found.add(body)
                if len(found) > 16:
                    return []
    except sqlite3.Error:
        return []
    return [json.loads(body) for body in sorted(found)]


def candidates(db: sqlite3.Connection, project: str, contract: str, now: float) -> list[list]:
    return snapshot(db, project, contract, now)[2]


def lookup(db: sqlite3.Connection, project: str, contract: str, now: float) -> list | None:
    return snapshot(db, project, contract, now)[0]


def rejected(db: sqlite3.Connection, project: str, contract: str, now: float) -> list[list]:
    return snapshot(db, project, contract, now)[1]


def summary(db: sqlite3.Connection, project: str, now: float) -> dict[str, int]:
    _scope(now, project)
    totals = dict(contracts=0, eligible=0, candidates=0, rejected=0, conflicts=0, samples=0)
    try:
        contracts = db.execute(
            "SELECT DISTINCT contract FROM formula_evidence WHERE project=? AND at>=? LIMIT ?",
            (project, now - adaptive.WINDOW, _SCOPES),
        ).fetchall()
    except sqlite3.Error:
        return totals
    for (contract,) in contracts:
        h = _history(db, project, contract, now)
        if h:
            totals["contracts"] += 1
            eligible = int(h.choice() is not None)
            totals["eligible"] += eligible
            totals["candidates"] += len(h.active) - eligible
            totals["conflicts"] += int(len(h.active) > 1)
            totals["rejected"] += len(h.blocked)
            totals["samples"] += sum(map(len, h.active.values()))
    return totals
