"""Exercise the actual artifacts consumed by native delivery scoring."""

import csv
import json
import math
import statistics
from pathlib import Path
from typing import Any

import pytest

from scripts.native_delivery import deliveries


def _prepare(work: Path, name: str) -> dict[str, Any]:
    job = next(case for case in deliveries() if case["name"] == name)
    for file, content in job["files"].items():
        (work / file).write_bytes(content)
    return job


def _edited(work: Path) -> dict[str, Any]:
    job = _prepare(work, "cost_patch")
    path = work / "outcomes.py"
    code = path.read_text(encoding="utf8")
    patch = (
        '"uncached_total": None if missing else full + out - cache,\n'
        '            "tokens_per_pass": None if missing or passed == 0 else (out + full - cache) / passed,\n'
        '            "gross_tokens_per_pass":'
    )
    path.write_text(code.replace('"tokens_per_pass":', patch), encoding="utf8")
    return job


def test_legitimate_alternative_patch(tmp_path: Path) -> None:
    job = _edited(tmp_path)
    checks = job["verify"](tmp_path)
    assert len(checks) >= 6 and all(checks.values()), checks


@pytest.mark.parametrize(
    "old,new",
    [
        ("(out + full - cache)", "(full + out)"),
        ("full + out - cache", "full - cache"),
        ("if missing or passed == 0", "if passed == 0"),
        ("None if missing else full", "None if missing or not passed else full"),
        ("(full + out) / passed", "(full - cache + out) / passed"),
        ("saving >= 0.30", "saving >= 0"),
        ("None if missing else full", "None if missing else globals() if False else full"),
        ("full + out - cache", "full + out - cache if passed else 0"),
        ('"uncached_total":', '"uncached_total":0, "uncached_total":'),
    ],
)
def test_wrong_patch_fails(tmp_path: Path, old: str, new: str) -> None:
    job = _edited(tmp_path)
    path = tmp_path / "outcomes.py"
    path.write_text(path.read_text(encoding="utf8").replace(old, new), encoding="utf8")
    assert not all(job["verify"](tmp_path).values())


def test_inputs_alone_cannot_pass(tmp_path: Path) -> None:
    for name in ("cost_patch", "timing_report"):
        work = tmp_path / name
        work.mkdir()
        checks = _prepare(work, name)["verify"](work)
        assert checks and not all(checks.values())


def _document(work: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    job = _prepare(work, "timing_report")
    observations: dict[str, dict[str, int]] = {}
    with (work / "observations.csv").open(encoding="utf8", newline="") as f:
        for row in csv.DictReader(f):
            observations.setdefault(row["case"], {})[row["arm"]] = int(row["elapsed_ms"])
    raw = {key: [pair["native"], pair["present"]] for key, pair in observations.items()}
    groups = {}
    for i, name in enumerate(("native", "present")):
        x = [v[i] for v in raw.values()]
        groups[name] = dict(
            n=len(x),
            mean=round(statistics.mean(x), 2),
            sd=round(statistics.stdev(x), 2),
            median=statistics.median(x),
        )
    diff = [p - n for n, p in raw.values()]
    center = statistics.mean(diff)
    sd = statistics.stdev(diff)
    half = sd * 2.20098516 / math.sqrt(len(diff))
    return job, dict(
        raw=raw,
        groups=groups,
        paired=dict(
            n=len(diff),
            mean=round(center, 2),
            sd=round(sd, 2),
            faster=sum(d < 0 for d in diff),
            ci95=[round(center - half, 2), round(center + half, 2)],
        ),
        conclusion=dict(lower_mean=center + half < 0, all_faster=max(diff) < 0, causal=False),
    )


def test_report_uses_real_rows_and_nonuniform_improvement(tmp_path: Path) -> None:
    job, report = _document(tmp_path)
    (tmp_path / "report.json").write_text(json.dumps(report, sort_keys=True), encoding="utf8")
    checks = job["verify"](tmp_path)
    assert len(checks) >= 8 and all(checks.values()), checks


@pytest.mark.parametrize(
    "issue",
    [
        "source",
        "pair",
        "sd",
        "mean",
        "ci",
        "direction",
        "overclaim",
        "bool",
        "duplicate",
        "extra",
        "nan",
        "script",
    ],
)
def test_incorrect_reports(tmp_path: Path, issue: str) -> None:
    job, report = _document(tmp_path)
    if issue == "source":
        (tmp_path / "observations.csv").write_text("deleted")
    if issue == "pair":
        report["raw"]["short"].reverse()
    if issue == "sd":
        report["groups"]["native"]["sd"] *= math.sqrt(11 / 12)
    if issue == "mean":
        report["paired"]["mean"] *= -1
    if issue == "ci":
        report["paired"]["ci95"][0] += 0.01
    if issue == "direction":
        report["paired"]["faster"] = 1
    if issue == "overclaim":
        report["conclusion"]["causal"] = True
    if issue == "bool":
        report["conclusion"]["lower_mean"] = 1
    if issue == "extra":
        report["scratch"] = 0
    if issue == "nan":
        report["groups"]["present"]["mean"] = float("nan")
    if issue == "script":
        (tmp_path / "extra.py").write_text("x=1")
    body = json.dumps(report)
    if issue == "duplicate":
        body = '{"raw":{},' + body[1:]
    (tmp_path / "report.json").write_text(body, encoding="utf8")
    assert not all(job["verify"](tmp_path).values())
