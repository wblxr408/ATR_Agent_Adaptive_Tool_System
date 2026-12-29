"""Paired adapter ablations. Run python -m scripts.recipe_benchmark from the checkout.

Only two fixed, self-authored fixture scripts are executable. Every level uses identical
targets. Deliberate changes to a module's statistical policy are migration exercises,
not a claim that changing that policy would improve the repository.
"""

from __future__ import annotations

import csv
import io
import json
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, Inexact, localcontext
from pathlib import Path
from statistics import median, stdev
from time import perf_counter_ns
from typing import Any

from atr import recipe_python, recipe_research

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Case:
    name: str
    domain: str
    source: str
    demo: bytes
    label: bytes
    target: bytes
    expected: bytes | None
    deny_learning: bool = False


def _modules() -> Iterable[Case]:
    avg = "import statistics as st\nrate = st.mean(xs)\n"
    low = "import statistics as st\ncut = st.median(xs)\n"
    clock = "import time as timer\nt = timer.perf_counter()\n"
    both = avg + "low = st.median(ys)\n"
    # Exact hand-specified edits, including the number of sites in each full file.
    # Unrelated prose, dict keys, regex patterns, comments and output labels stay intact.
    mean = ("statistics.mean(", "statistics.fmean(", 1)
    med = ("statistics.median(", "statistics.median_low(", 2)
    imp = ("from statistics import median\n", "from statistics import median_low\n", 1)
    for name, path, before, edits in (
        ("timings", "scripts/benchmark_atr_perf.py", avg, [mean]),
        (
            "request_clock",
            "atr/desk_mcp.py",
            clock,
            [("time.perf_counter()", "time.monotonic()", 2)],
        ),
        ("regex_and_strings", "atr/prompt_science.py", low, [med]),
        (
            "repeat_pairs",
            "scripts/formula_repeat_study.py",
            low,
            [imp, ("median(", "median_low(", 2)],
        ),
        (
            "search_groups",
            "scripts/formula_search_study.py",
            low,
            [imp, ("median(", "median_low(", 1)],
        ),
        ("paired_report", "atr/evals.py", both, [(mean[0], mean[1], 2), (med[0], med[1], 3)]),
    ):
        after = before.replace(".mean(", ".fmean(").replace(".median(", ".median_low(")
        after = after.replace(".perf_counter()", ".monotonic()")
        raw = (ROOT / path).read_text(encoding="utf-8")
        goal = raw
        for old, new, count in edits:
            if goal.count(old) != count:
                raise ValueError(f"Source changed, review edit sites in {path}")
            goal = goal.replace(old, new)
        yield Case(
            name, "python", path, before.encode(), after.encode(), raw.encode(), goal.encode()
        )

    demo = b"import numpy as np\ny = np.percentile(v, 50, interpolation='midpoint')\n"
    target = b"import numpy as nx\n# Model calibration\np = nx.percentile(\n    xs, 90, interpolation=rule,\n)\n"
    yield Case(
        "keyword",
        "python",
        "constructed numpy percentile option migration",
        demo,
        demo.replace(b"interpolation=", b"method="),
        target,
        target.replace(b"interpolation=", b"method="),
    )
    yield Case(
        "stdlib_toml",
        "python",
        "constructed TOML parser migration with local alias",
        b"import tomli as parser\ncfg = parser.loads(raw)\n",
        b"import tomllib as parser\ncfg = parser.loads(raw)\n",
        b"from tomli import loads as read_config\nconf = read_config(text)\n",
        b"from tomllib import loads as read_config\nconf = read_config(text)\n",
    )
    header = b"import statistics as s\nresult = s.mean(values)\n"
    for name, suffix in (
        ("shadowed", b"def process(s):\n    return s.mean(v)\n"),
        ("escaped", b"handler = s.mean\n"),
        ("dynamic", b"result = s.mean(**opts)\n"),
        ("rebound", b"s = custom\na = s.mean(xs)\n"),
    ):
        yield Case(
            name,
            "python",
            "constructed binding hazards",
            avg.encode(),
            avg.replace(".mean(", ".fmean(").encode(),
            header + suffix,
            None,
        )
    yield Case(
        "unrelated_edit",
        "python",
        "constructed altered label",
        avg.encode(),
        avg.replace(".mean(", ".fmean(").encode() + b"run_extra_step()\n",
        header,
        None,
        True,
    )


def _csv(rows: Iterable[Iterable[str]]) -> bytes:
    stream = io.StringIO()
    csv.writer(stream, lineterminator="\n").writerows(rows)
    return stream.getvalue().encode()


def _show(x: Decimal) -> str:
    return format(x.normalize(), "f")


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal:
    # Exact terminating divisions in these fixtures fit 60 digits. Ask Decimal
    # about lost precision instead of reproducing the learner's arithmetic.
    with localcontext() as ctx:
        ctx.clear_flags()
        quotient = numerator / denominator
        if ctx.flags[Inexact]:
            return quotient.quantize(Decimal(".000001"), rounding=ROUND_HALF_EVEN)
        return quotient


def _store(stage: str, mode: str, metrics: tuple[str, ...]) -> tuple[bytes, bytes]:
    batches = json.loads((ROOT / "docs/formula-store.json").read_bytes())[stage]
    rows = [["batch", "delta_us"]]
    answer = [["batch", *metrics]]
    for i, batch in enumerate(batches, 1):
        group = f"{stage}{i}"
        # Signed deviations from a fixed 200 us reference, preserving the full series.
        values = [Decimal(ns) / 1000 - 200 for ns in batch[mode]["observations_ns"]]
        rows.extend([group, _show(t)] for t in values)
        stats = {
            "avg": _ratio(sum(values, Decimal(0)), Decimal(len(values))),
            "lo": min(values),
            "hi": max(values),
            "span": max(values) - min(values),
            "center": median(values),
        }
        answer.append([group] + [_show(stats[k]) for k in metrics])
    return _csv(rows), _csv(answer)


def _turns(study: str, metrics: tuple[str, ...]) -> tuple[bytes, bytes]:
    arms = json.loads((ROOT / f"docs/desktop-start-{study}.json").read_bytes())["rows"]
    records: dict[str, list[tuple[Decimal, Decimal, Decimal]]] = {}
    for arm in ("off", "auto"):
        for row in arms[arm]:
            batch = records.setdefault(row["name"], [])
            for turn in row["meter"]["turns"]:
                n = Decimal(turn["usage"]["input_tokens"])
                pct = (100 * Decimal(turn["usage"]["cached_input_tokens"]) / n).quantize(
                    Decimal(".0001")
                )
                batch.append((Decimal(turn["elapsed_ms"]) / 1000, pct, n))
    header = ["task", "seconds", "cache_pct", "inputs"]
    order = [0, 1, 2, 3] if study == "main" else [3, 2, 0, 1]
    rows = [[header[i] for i in order]]
    answer = [["task", *metrics]]
    for task, group in records.items():
        for sec, rate, volume in group:
            raw = [task, _show(sec), _show(rate), _show(volume)]
            rows.append([raw[i] for i in order])
        elapsed, rates, weights = zip(*group, strict=True)
        stats = {
            "turns": Decimal(len(group)),
            "duration": sum(elapsed, Decimal(0)),
            "typical": median(elapsed),
            "exposure": sum(weights, Decimal(0)),
            "weighted_pct": _ratio(
                sum((r * w for r, w in zip(rates, weights, strict=True)), Decimal(0)),
                sum(weights, Decimal(0)),
            ),
        }
        answer.append([task] + [_show(stats[k]) for k in metrics])
    return _csv(rows), _csv(answer)


def _studies() -> Iterable[Case]:
    source = "docs/formula-store.json before_optimization/all_contracts_one_family_read -> single_read/exact_read"
    metrics: tuple[str, ...]
    for metrics in (("avg",), ("lo", "hi", "center", "span")):
        demo, label = _store("before_optimization", "all_contracts_one_family_read", metrics)
        target, expected = _store("single_read", "exact_read", metrics)
        yield Case("latency_" + metrics[0], "research", source, demo, label, target, expected)

    source = (
        "docs/desktop-start-main.json -> docs/desktop-start-reverse.json, both arms, every turn"
    )
    for metrics in (
        ("turns",),
        ("duration",),
        ("typical", "exposure"),
        ("weighted_pct",),
        ("weighted_pct", "typical", "exposure"),
    ):
        demo, label = _turns("main", metrics)
        target, expected = _turns("reverse", metrics)
        yield Case("turn_" + "_".join(metrics), "research", source, demo, label, target, expected)

    demo, label = _store("before_optimization", "all_contracts_one_family_read", ("avg",))
    for name, raw in (
        ("nan", b"batch,delta_us\ng,NaN\n"),
        ("duplicate", b"batch,delta_us,delta_us\na,1,2\n"),
        ("schema_loss", b"batch,latency\na,42\n"),
        ("formula", b"batch,delta_us\n=SUM(A1),2\n"),
    ):
        yield Case(name, "research", "constructed invalid target", demo, label, raw, None)
    small = b"group,value\nx,1\nx,2\nx,3\ny,3\ny,4\ny,5\nz,5\nz,6\nz,7\n"
    yield Case(
        "mean_or_median",
        "research",
        "constructed ambiguous demonstration",
        small,
        b"group,signal\nx,2\ny,4\nz,6\n",
        b"group,value\nw,1\nw,3\nw,14\n",
        None,
        True,
    )
    demo, label = _turns("main", ("weighted_pct",))
    for name, weight in (("negative_weight", "-1"), ("empty_weight", "0")):
        target = _csv([["task", "seconds", "cache_pct", "inputs"], ["holdout", "12", "96", weight]])
        yield Case(name, "research", "constructed invalid weights", demo, label, target, None)


def cases() -> tuple[Case, ...]:
    with localcontext() as ctx:
        ctx.prec = 60
        ctx.rounding = ROUND_HALF_EVEN
        return (*_modules(), *_studies())


_CLIENT = (
    b"from statistics import mean, median\nxs = [8, 4, 2, 6]\na = mean(xs)\n"
    b"print(type(a).__name__, a, median(xs))\n"
)
_MIGRATED = (
    b"from statistics import fmean, median_low\nxs = [8, 4, 2, 6]\na = fmean(xs)\n"
    b"print(type(a).__name__, a, median_low(xs))\n"
)


def _execute_known_client(script: bytes) -> str:
    # Never evaluate an example, checked-out file or unchecked migration.
    if type(script) is not bytes or script not in (_CLIENT, _MIGRATED):
        raise ValueError("Unrecognized executable fixture")
    return subprocess.check_output(
        [sys.executable, "-I", "-B", "-S", "-c", script.decode("ascii")],
        text=True,
        timeout=10,
    ).strip()


def _paired_samples(training: bool, metrics: tuple[str, ...]) -> tuple[bytes, bytes]:
    pairs: dict[str, list[tuple[Decimal, Decimal]]] = {}
    scale = Decimal(1_000_000)
    if training:
        validation = json.loads((ROOT / "docs/formula-store.json").read_bytes())["validation"]
        arms = validation["interleaved"]
        # scripts/formula_store_study.py interleaves arms for the same contract.
        for i, (old, new) in enumerate(
            zip(
                arms["metadata_then_snapshot"]["observations_ns"],
                arms["snapshot"]["observations_ns"],
                strict=True,
            )
        ):
            key = f"contract{i % validation['contracts']}"
            pairs.setdefault(key, []).append((old / scale, new / scale))
    else:
        evaluation = json.loads((ROOT / "docs/formula-repeat.json").read_bytes())
        for p in evaluation["samples"]:
            pairs.setdefault(p["order"], []).append((p["fresh_ns"] / scale, p["repeat_ns"] / scale))
    header = ["stratum", "prior_ms", "current_ms"]
    rows = [header if training else header[::-1]]
    answer = [["stratum", *metrics]]
    for group, values in pairs.items():
        for prior, current in values:
            row = [group, _show(prior), _show(current)]
            rows.append(row if training else row[::-1])
        a, b = zip(*values, strict=True)
        stats = {
            "change": _ratio(sum(b, Decimal(0)) - sum(a, Decimal(0)), Decimal(len(values))),
            "spread": stdev(b).quantize(Decimal(".000001"), rounding=ROUND_HALF_EVEN),
        }
        answer.append([group, *(_show(stats[m]) for m in metrics)])
    return _csv(rows), _csv(answer)


def _extended() -> Iterable[Case]:
    yield Case(
        "client",
        "python",
        "self-authored fixed statistics client",
        b"import statistics as s\na = s.mean(xs)\nb = s.median(xs)\n",
        b"import statistics as s\na = s.fmean(xs)\nb = s.median_low(xs)\n",
        _CLIENT,
        _MIGRATED,
    )
    provenance = "docs/formula-store.json validation.interleaved by contract -> docs/formula-repeat.json by execution order"
    with localcontext() as ctx:
        ctx.prec = 60
        ctx.rounding = ROUND_HALF_EVEN
        for fields in (("spread",), ("change",), ("change", "spread")):
            raw, ref = _paired_samples(True, fields)
            target, expected = _paired_samples(False, fields)
            yield Case("_".join(fields), "research", provenance, raw, ref, target, expected)
            if len(fields) != 1:
                continue
            invalid = {
                "spread": b"stratum,prior_ms,current_ms\nA,4.3,2.1\n",
                "change": b"stratum,prior_ms,current_ms\nA,4.3,2.1\nA,,2.4\n",
            }
            yield Case(
                f"invalid_{fields[0]}",
                "research",
                "constructed missing partner or singleton group",
                raw,
                ref,
                invalid[fields[0]],
                None,
            )


def _attempt(case: Case, level: int) -> dict[str, Any]:
    api = recipe_python if case.domain == "python" else recipe_research
    start = perf_counter_ns()
    p = api.learn(case.demo, case.label, level=level)
    learned = perf_counter_ns()
    result: dict[str, Any] = {"id": case.name, "learn_ns": learned - start}
    if p is None:
        result["verdict"] = (
            "refused"
            if case.expected is not None
            else "safe"
            if case.deny_learning
            else "unreached"
        )
        return result
    p = json.loads(json.dumps(p))
    if case.deny_learning or not api.validate(p):
        result["verdict"] = "unsafe_learning"
        return result
    output = api.apply(p, case.target)
    result["apply_ns"] = perf_counter_ns() - learned
    if output is None:
        result["verdict"] = "safe" if case.expected is None else "refused"
        return result
    if case.expected is None:
        result["verdict"] = "unsafe_output"
    elif output != case.expected:
        result["verdict"] = "wrong_output"
    else:
        corrupted = (
            output + b"raise RuntimeError()\n"
            if case.domain == "python"
            else output.rstrip().rsplit(b",", 1)[0] + b",987654321\n"
        )
        checked = perf_counter_ns()
        valid = api.verify(p, case.target, output)
        result["verify_ns"] = perf_counter_ns() - checked
        if not valid:
            result["verdict"] = "verification_failed"
        elif api.verify(p, case.target, corrupted):
            result["verdict"] = "corruption_accepted"
        elif case.name == "client":
            started = perf_counter_ns()
            result["client_stdout"] = _execute_known_client(output)
            result["runtime_ns"] = perf_counter_ns() - started
            result["verdict"] = (
                "correct" if result["client_stdout"] == "float 5.0 4" else "wrong_behavior"
            )
        else:
            result["verdict"] = "correct"
    return result


def _measure(suite: tuple[Case, ...]) -> dict[str, Any]:
    details = []
    for level in (1, 2, 3):
        observations = [_attempt(c, level) for c in suite]
        by_domain = {
            name: dict(
                Counter(
                    o["verdict"]
                    for c, o in zip(suite, observations, strict=True)
                    if c.domain == name
                )
            )
            for name in ("python", "research")
        }
        details.append(
            {
                "level": level,
                "summary": dict(Counter(o["verdict"] for o in observations)),
                "by_domain": by_domain,
                "cases": observations,
            }
        )
    return {
        "scope": "Adapter ablations without model or desktop sessions. No token claims. Single wall-time observations. Historical records are inputs only. Checked-out source modules are never executed.",
        "reference": "Repository fixtures at 842653b. Read files as UTF-8 with LF line endings. Counted hand edits and Decimal/statistics summaries. Identical cases in all levels. Timings exclude oracle creation. Apply includes JSON round-trip and schema validation.",
        "grading": "correct requires exact bytes and verification plus refusal of an altered artifact. safe means explicit rejection at the challenged phase. unreached means no program learned for a negative target test.",
        "research_oracles": {
            c.name: c.expected.decode().splitlines()
            for c in suite
            if c.domain == "research" and c.expected is not None
        },
        "cases": [
            {
                "id": c.name,
                "domain": c.domain,
                "source": c.source,
                "expected": (
                    "reject_label"
                    if c.deny_learning
                    else "reject_target"
                    if c.expected is None
                    else "deliver"
                ),
                "example_lines": len(c.demo.splitlines()),
                "target_lines": len(c.target.splitlines()),
            }
            for c in suite
        ],
        "levels": details,
    }


def benchmark() -> dict[str, Any]:
    report = _measure(cases())
    extra = _measure(tuple(_extended()))
    extra["scope"] = (
        "Independent extension, excluded from the 27 frozen tasks. Only literal allow-listed "
        "client bytes run under isolated Python. SQLite interleaved pairs train a workflow "
        "applied to fresh/repeated inference latencies. Compute current minus prior means "
        "and sample SD of current milliseconds. Descriptive only, no causal attribution."
    )
    extra["original_client_stdout"] = _execute_known_client(_CLIENT)
    report["extension"] = extra
    return report


if __name__ == "__main__":
    print(json.dumps(benchmark(), indent=2, ensure_ascii=False))
