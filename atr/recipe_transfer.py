"""Select a single binding for a new task, or abstain before any effect."""

from __future__ import annotations

import ast
import csv
from collections import defaultdict

from atr import recipe_python as py
from atr import recipe_research as rr
from atr.recipe_store import Candidate, Program, Snapshot, schema

type Selection = tuple[Program, tuple[str, ...], str]


def _combine(candidates: list[Candidate], raw: bytes) -> Selection | None:
    # A partial rewrite is not a successful composition. Every touched source
    # symbol must have one consistent destination, including keyword changes.
    try:
        tree = py._parse(raw)
    except py._INVALID:
        return None
    bindings = py._imports(tree, 3)
    calls: dict[str, set[str]] = defaultdict(set)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and (found := py._call(node, bindings)):
            calls[found[0]].add(found[1])
    chosen: list[Candidate] = []
    rules: dict[str, list] = {}
    for c in candidates:
        p = c.program
        used = calls.get(p["module"], set())
        relevant = [r for r in p["rules"] if r[0] in used]
        if not relevant:
            continue
        if c.support < 2 or (
            chosen and any(p[k] != chosen[0].program[k] for k in ("module", "target", "level"))
        ):
            return None
        for rule in relevant:
            if rules.setdefault(rule[0], rule) != rule:
                return None
        chosen.append(c)
    if not chosen:
        return None
    combined = dict(chosen[0].program, rules=sorted(rules.values()))
    if not py.validate(combined):
        return None
    return (
        combined,
        tuple(c.digest for c in chosen),
        "composed" if len(chosen) > 1 else "transferred",
    )


def select(state: Snapshot, raw: bytes) -> Selection | None:
    choices = list(state.candidates.values())
    if not choices:
        return None
    if state.kind == "python":
        return _combine(choices, raw)
    columns = schema(state.kind, raw)
    matches = [c for c in choices if c.columns == columns]
    if len(matches) != 1 or matches[0].support < 2:
        return None
    current = matches[0]
    return current.program, (current.digest,), "transferred"


def calibrate(state: Snapshot, before: bytes, after: bytes) -> Selection | None:
    known = [c for c in state.candidates.values() if c.support >= 2]
    program = rr.calibrate(before, after, [c.program for c in known])
    if program:
        parents = tuple(c.digest for c in known if rr.matches(c.program, program))
        if len(parents) == 1:
            return program, parents, "calibrated"
    return None


def contradicted(state: Snapshot, before: bytes, after: bytes) -> tuple[str, ...]:
    """Fail closed on a complete counterexample, even outside the grammar."""
    if not state.candidates:
        return ()
    if state.kind == "python":
        try:
            py._parse(after)
        except py._INVALID:
            return ()
        return tuple(
            c.digest
            for c in state.candidates.values()
            if (expected := py.apply(c.program, before)) and expected != after
        )
    try:
        labels, values = rr._reference(after)
        columns = schema(state.kind, before)
    except (ValueError, csv.Error):
        return ()
    rejected = []
    for c in state.candidates.values():
        if c.columns != columns:
            continue
        predicted = rr.apply(c.program, before)
        if not predicted:
            continue
        names, reference = rr._reference(predicted)
        if names == labels and values.keys() == reference.keys() and values != reference:
            rejected.append(c.digest)
    return tuple(rejected)
