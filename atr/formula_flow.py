"""Host-bound example learning. Computation never executes project code or model text."""

from __future__ import annotations

import csv
import io
import re
import sqlite3
import time
from dataclasses import dataclass
from itertools import permutations
from pathlib import Path
from typing import Any

from atr import adaptive

_INT = re.compile(r"-?(?:0|[1-9][0-9]{0,38})", re.ASCII)
_NAME = re.compile(r"[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]{0,30}")
_PRIVATE = re.compile(
    "secret|credential|auth|password|key|cookie|token|private|session|email|phone|身份证|账号|手机号|密钥|密码",
    re.I,
)
_INTENT = re.compile(
    r"(?:推断|推导|找出|还原|学习|归纳|反推|拟合|沿用|复用|补齐|填补|补全|推算|推测).{0,80}(?:公式|规律|规则|缺失值|空值|空白)"
    r"|(?:公式|规律|样例|示例|已有记录|已知行).{0,80}(?:补齐|填补|补全|推断|推算)"
    r"|\b(?:infer|derive|learn|recover|reuse|deduce|fill)\b.{0,80}\b(?:rule|formula|blanks?|missing)\b",
    re.I | re.ASCII,
)
_DECLINE = re.compile(
    r"(?:不|别|勿|禁止|无需|暂缓|避免|拒绝)[^，。！？;,.\n]{0,12}(?:推断|推导|推算|拟合|猜|补|公式|归纳|学习|复用|记忆|记住|沿用|规则|存储|保存|记录|留存)"
    r"|(?:只|仅|先)(?:讨论|评估|咨询|问问|解释|给思路)|\b(?:just discuss|discussion only|do not persist)\b"
    r"|\b(?:no|never|without|avoid|don't|do not)\b.{0,26}\b(?:infer|learn|reuse|guess|fill|store|remember|derive)"
    r"|(?:中位数|均值|平均|插值|回归|拟合曲线|按组|分组|四舍五入|小数|百分比|插补|先给方案|仅解释)"
    r"|\b(?:interpolate|median|mean|average|regression|rounding|float|impute)\b",
    re.I | re.ASCII,
)


def requested(text: str) -> bool:
    return bool(_INTENT.search(text) and not _DECLINE.search(text))


def declined(text: str) -> bool:
    return bool(_INTENT.search(text) and _DECLINE.search(text))


@dataclass(frozen=True)
class Trial:
    project: str
    contract: str
    sample: str
    members: tuple[str, ...]
    active: list[Any] | None
    rejected: list[list[Any]]
    proposals: list[list[Any]]
    invalid: list[list[Any]]
    rechecked: bool
    family: str
    library: list[list[Any]] | None
    program: list[Any] | None
    output: dict[str, Any]

    def commit(self, db: sqlite3.Connection, now: float, *, thread: str, turn: str) -> bool:
        """Under the host's existing write transaction, recheck the read snapshot."""
        from atr import formula_store as store

        args = (db, self.project, self.contract)
        if store.snapshot(*args, now) != (self.active, self.rejected, self.proposals):
            return False
        if self.rechecked:
            return self.program is not None and store.previous_sample(
                *args, self.sample, self.program, now
            )
        if self.library is not None and self.library != store.library(
            db, self.project, self.family, now
        ):
            return False
        for failed in self.invalid:
            store.record(*args, self.sample, failed, now, passed=False, family=self.family)
        # An inferred result cannot teach a second contract by itself.
        if self.program is not None and self.output["basis"] in {"synthesized", "evolved"}:
            store.record(
                *args,
                self.sample,
                self.program,
                now,
                passed=True,
                members=self.members,
                family=self.family,
                owner=(thread, turn),
            )
        return True


def _integer(cell: str) -> int:
    if not _INT.fullmatch(cell):
        raise ValueError
    value = int(cell)
    if not -(2**127) <= value < 2**127:
        raise ValueError
    return value


def _table(
    name: str, raw: bytes, target: str | None, text: str
) -> tuple[list[str], str, list[tuple[int, ...]], list[int | None]]:
    if not name.lower().endswith((".csv", ".tsv")) or not 0 < len(raw) <= 1_048_576:
        raise ValueError
    data = csv.reader(
        io.StringIO(raw.decode("utf-8-sig"), newline=""),
        delimiter="\t" if name.lower().endswith(".tsv") else ",",
        strict=True,
    )
    header = next(data, [])
    if not 2 <= len(header) <= 5 or any(
        not _NAME.fullmatch(k) or _PRIVATE.search(k) for k in header
    ):
        raise ValueError
    index = {s.casefold(): i for i, s in enumerate(header)}
    if len(index) != len(header):
        raise ValueError
    records: list[list[str]] = []
    blanks: set[int] = set()
    for row in data:
        if len(row) != len(header) or len(records) >= 4096:
            raise ValueError
        records.append(row)
        blanks.update(i for i, v in enumerate(row) if not v)
    if len(blanks) != 1:
        raise ValueError
    j = blanks.pop()
    goal = header[j]
    if target is not None and target != goal:
        raise ValueError
    if target is None:
        from atr.prompt_hook import _PATH

        text = _PATH.sub(" ", text)
        # Bind a named target before looking for a convenient empty column.
        # If none is named, allow only a request for the sole blank column.
        named = re.findall(
            r"(?:推断|推导|反推|补齐|填补|补全|推算|fill|infer)\s*[\x60'\"]?([A-Za-z_][A-Za-z0-9_]*)[\x60'\"]?(?=\s*(?:列|的|公式|空值|缺失值|[。，,]|$))",
            text,
            re.I | re.ASCII,
        )
        if any(v.casefold() != goal.casefold() for v in named):
            raise ValueError
        if not re.search(
            r"(?<![a-zA-Z0-9_])" + re.escape(goal) + r"(?![a-zA-Z0-9_])", text, re.I
        ) and not re.search("空白列|唯一缺失列|唯一空列|missing column", text, re.I):
            raise ValueError
    fields = sorted((s for s in header if s != goal), key=str.casefold)
    rows = [tuple(_integer(row[index[k.casefold()]]) for k in fields) for row in records]
    labels = [_integer(row[j]) if row[j] else None for row in records]
    return fields, goal, rows, labels


def _remap(library: list[list[Any]], observed: dict[tuple[int, ...], int]) -> list[Any] | None:
    """Try only validated programs. Distinct surviving bindings must not compete."""
    from atr.formula_program import _normal, execute

    def bind(node: list[Any], order: tuple[int, ...]) -> list[Any]:
        if node[0] == "col":
            return ["col", order[node[1]]]
        if node[0] == "const":
            return node
        if node[0] == "pipe":
            return ["pipe", bind(node[1], order), node[2], bind(node[3], order)]
        return [node[0], bind(node[1], order), bind(node[2], order)]

    data = list(observed)
    if not 4 <= len(data) <= 5 or len(set(observed.values())) < 3:
        return None
    selected = None
    for program in library:
        for order in permutations(range(len(data[0]))):
            try:
                mapped = bind(program, order)
                if execute(mapped, data[:-1]) != list(observed.values())[:-1]:
                    continue
            except (IndexError, ValueError):
                continue
            if selected is not None and _normal(mapped) != _normal(selected):
                return None
            selected = mapped
    return selected


def _support(observed: dict[tuple[int, ...], int], rows: list[tuple[int, ...]]) -> bool:
    """A constant training column cannot distinguish a literal from a field."""
    if len(set(observed.values())) < 2:
        return False
    for i in range(len(rows[0])):
        seen = {r[i] for r in observed}
        if len(seen) == 1 and any(r[i] not in seen for r in rows):
            return False
    return True


def evaluate(
    home: Path | None,
    files: dict[str, bytes],
    model: str,
    *,
    text: str = "",
    target: str | None = None,
    remap: bool = False,
) -> Trial | None:
    """No state mutation here. Bind to the current source again on every use."""
    from atr import formula_store as store
    from atr.formula_program import execute, synthesize
    from atr.formula_review import verify

    if len(files) != 1 or (target is None and not requested(text)):
        return None
    try:
        ((name, raw),) = files.items()
        fields, goal, rows, labels = _table(name, raw, target, text)
        distinct: dict[tuple[int, ...], int] = {}
        for row, label in zip(rows, labels, strict=True):
            if label is not None:
                if row in distinct and distinct[row] != label:
                    return None
                distinct[row] = label
        if not 3 <= len(distinct) <= 128 or labels.count(None) > 128:
            return None
        project = adaptive._project(Path.cwd())
        contract = adaptive.key(
            "integer-rule-v1", project, model, goal.casefold(), [k.casefold() for k in fields]
        )
        sample = adaptive.key(contract, sorted(distinct.items()))
        members = tuple(sorted(adaptive.key(contract, r) for r in distinct))
        active = None
        family = adaptive.key("integer-rule-v1", project, model, len(fields))
        rejected: list[list[Any]] = []
        proposals: list[list[Any]] = []
        library = None
        rechecked = False
        remap = remap or bool(re.search(r"沿用|复用|迁移|\breuse\b", text, re.I | re.ASCII))
        if home is not None:
            with adaptive.connect(home, create=False) as db:
                now = time.time()
                active, rejected, proposals = store.snapshot(db, project, contract, now)
                if active is None and len(proposals) == 1 and target is not None:
                    rechecked = store.previous_sample(
                        db, project, contract, sample, proposals[0], now
                    )
                if remap and 4 <= len(distinct) < 6 and not (proposals or rejected):
                    library = store.library(db, project, family, now)
        invalid = []
        candidate = active
        basis = "transferred" if active is not None else "synthesized"
        for old in proposals:
            # Resolve unpromoted competitors too. Only known rows can veto.
            try:
                checked = execute(old, list(distinct))
            except ValueError:
                invalid.append(old)
            else:
                if not verify(old, list(distinct), [None] * len(distinct), checked):
                    return None
                if checked != list(distinct.values()):
                    invalid.append(old)
        if active in invalid:
            candidate = None
            basis = "synthesized"
        elif rechecked:
            if invalid:
                return None
            candidate = proposals[0]
            basis = "evolved" if candidate[0] == "pipe" else "synthesized"
        if library:
            candidate = _remap(library, distinct)
            basis = "remapped"
        if candidate is None and len(distinct) >= 6:
            bad = [*rejected, *invalid]
            candidate = synthesize(list(distinct), list(distinct.values()), exclude=bad)
            if candidate is None and bad and len(distinct) >= 12:
                from atr.formula_program import evolve

                # Rejected results can never be returned as-is. The prior
                # computation is only a building block for a new hypothesis.
                candidate = evolve(list(distinct), list(distinct.values()), seeds=bad, exclude=bad)
                basis = "evolved"
        result: dict[str, Any] = {}
        if candidate is not None:
            try:
                actual = execute(candidate, rows)
                if (
                    not verify(candidate, rows, labels, actual)
                    or not _support(distinct, rows)
                    or (min(distinct.values()) >= 0 and min(actual) < 0)
                    or (max(distinct.values()) <= 0 and max(actual) > 0)
                ):
                    candidate = None
                else:
                    result = dict(
                        basis=basis,
                        target=goal,
                        columns=fields,
                        formula=candidate,
                        known=len(distinct),
                        output={
                            str(i): v
                            for i, (v, y) in enumerate(zip(actual, labels, strict=True), 1)
                            if y is None
                        },
                        indexing="1-based data rows",
                        inferred=True,
                    )
                    if rechecked:
                        result["rechecked_examples"] = True
            except (ValueError, ArithmeticError):
                candidate = None
        if candidate is None and not invalid:
            return None
        return Trial(
            project,
            contract,
            sample,
            members,
            active,
            rejected,
            proposals,
            invalid,
            rechecked,
            family,
            library,
            candidate,
            result,
        )
    except (OSError, ValueError, ArithmeticError, csv.Error, sqlite3.Error):
        return None
