"""Check the blind scoring key independently from source and Git measurements."""

from __future__ import annotations

import ast
import csv
import io
import statistics
from collections import Counter
from math import sqrt
from typing import Any

from scripts.native_validation import validation


def test_impact_map_observed_calls() -> None:
    job = validation()[0]
    sites = {}
    second = twice = 0
    origin = definition = create = review = None
    root = None
    for name, source in job["files"].items():
        tree = ast.parse(source)
        counts = []
        for body in tree.body:
            if not isinstance(body, ast.FunctionDef):
                continue
            if body.name == "reviewed":
                definition = body.lineno
                for stmt in ast.walk(body):
                    if isinstance(stmt, ast.Call) and isinstance(stmt.func, ast.Attribute):
                        if stmt.func.attr == "tool_create":
                            create = stmt.lineno
                        if stmt.func.attr == "tool_review":
                            review = stmt.lineno
                    if (
                        isinstance(stmt, ast.keyword)
                        and stmt.arg == "root_task_id"
                        and isinstance(stmt.value, ast.Constant)
                    ):
                        root = stmt.value.value
            if not body.name.startswith("test_"):
                continue
            calls = [
                call
                for call in ast.walk(body)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "reviewed"
            ]
            if not calls:
                continue
            if name == "test_output_compatibility.py":
                origin = calls[0].lineno
            counts.append(len(calls))
            second += sum(
                len(c.args) > 1 or any(kw.arg == "program" for kw in c.keywords) for c in calls
            )
            twice += int(len(calls) == 2)
        sites[name] = [sum(counts), len(counts)]
    response = dict(
        sites=sites,
        definition=definition,
        create=create,
        review=review,
        root=root,
        origin=origin,
        explicit=second,
        double=twice,
        create_only_fixes=False,
    )
    check = job["check"]
    assert len(check(response)) >= 14 and all(check(response).values()), check(response)
    response["create_only_fixes"] = 0
    sites["test_boundaries.py"].reverse()
    sites["test_acceptance.py"][0] -= 1
    assert sum(not ok for ok in check(response).values()) == 3


def test_file_counts_and_first_differences() -> None:
    job = validation()[1]
    totals: Counter[tuple[int, str]] = Counter()
    records = list(csv.DictReader(io.StringIO(job["files"]["history.csv"].decode())))
    assert len(records) > 800
    assert len({(r["revision"], r["component"], r["file"]) for r in records}) == len(records)
    for row in records:
        totals[int(row["revision"]), row["component"]] += int(row["bytes"])
    versions = sorted({k for k, _ in totals})
    gaps = [totals[v, "src"] - totals[v, "tests"] for v in versions]
    changes = [gaps[i] - gaps[i - 1] for i in range(1, len(gaps))]
    mean = statistics.mean(changes)
    sd = statistics.stdev(changes)
    margin = 2.20098516 * sd / sqrt(len(changes))
    response: dict[str, Any] = dict(
        rows=len(records),
        versions=len(versions),
        changes=changes,
        mean=mean,
        sd=round(sd, 2),
        median=statistics.median(changes),
        lower=round(mean - margin, 2),
        upper=round(mean + margin, 2),
        peak_revision=versions[changes.index(max(changes)) + 1],
        positive=sum(v > 0 for v in changes),
        independent=False,
    )
    for key in ("src", "tests"):
        response[key + "_mean"] = round(statistics.mean(totals[v, key] for v in versions), 2)
    check = job["check"]
    assert len(check(response)) >= 13 and all(check(response).values()), check(response)
    response.update(
        changes=[x for x in changes if x],
        independent=True,
        sd=statistics.pstdev(changes),
        mean=float("nan"),
    )
    assert {k for k, ok in check(response).items() if not ok} == {
        "changes",
        "independent",
        "sd",
        "mean",
    }


def test_invalid_answers_are_never_credited() -> None:
    invalid: Any
    for job in validation():
        for invalid in (True, [], None, {}, {"sites": None}, {"sites": {"test_fallback.py": True}}):
            scores = job["check"](invalid)
            assert scores and not any(scores.values())
