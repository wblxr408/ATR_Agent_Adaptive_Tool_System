"""Run python -m scripts.recipe_host_study. Temporary local installed host only."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from atr.client_install import install_codex

ROOT = Path(__file__).resolve().parents[1]
STEPS = (
    ("first_label", "synthesized"),
    ("too_early", None),
    ("second_label", "synthesized"),
    ("held_out", "transferred"),
    ("revision", "revised"),
    ("withdrawn", None),
    ("confirmed", "synthesized"),
    ("replacement", "transferred"),
)
LABELS = {0: 0, 2: 1, 4: 2, 6: 3}
type Files = tuple[bytes, bytes, bytes, bytes | None]


def _development(index: int) -> Files:
    operation = "median_low" if index < 4 else "median_high"
    if index in LABELS:
        i = LABELS[index]
        expression = ("xs", "row.values()", "sorted(series)", "history[-12:]")[i]
        before = f"import statistics as stats\ncut = stats.median({expression})\n"
        after = before.replace("stats.median(", f"stats.{operation}(")
        target = f"import statistics\nlevel = statistics.median(measurements[{i}])\n"
        goal = target.replace("statistics.median(", f"statistics.{operation}(")
        return before.encode(), after.encode(), target.encode(), goal.encode()
    if not STEPS[index][1]:
        return b"", b"", b"from statistics import median\ncut = median(holdout)\n", None
    file, n = ("formula_repeat_study.py", 2) if index < 4 else ("formula_search_study.py", 1)
    raw = (ROOT / "scripts" / file).read_text(encoding="utf8")
    statement = "from statistics import median\n"
    if raw.count(statement) != 1 or raw.count("median(") != n:
        raise ValueError(f"Review expected edits for {file}")
    goal = raw.replace(statement, f"from statistics import {operation}\n").replace(
        "median(", f"{operation}("
    )
    return b"", b"", raw.encode(), goal.encode()


def _paired(
    rows: list[tuple[str, int, int]], sign: int, *, reorder: bool = False
) -> tuple[bytes, bytes]:
    order = ["batch,initial_ms,latest_ms\n" if not reorder else "latest_ms,batch,initial_ms\n"]
    answer = ["batch,shift\n"]
    shifts: dict[str, list[int]] = {}
    for key, x, y in rows:
        a, b = Decimal(x) / 1_000_000, Decimal(y) / 1_000_000
        order.append(f"{b},{key},{a}\n" if reorder else f"{key},{a},{b}\n")
        shifts.setdefault(key, []).append(sign * (y - x))
    for key, diffs in shifts.items():
        change = Decimal(sum(diffs)) / (len(diffs) * 1_000_000)
        answer.append(f"{key},{change.normalize():f}\n")
    return "".join(order).encode(), "".join(answer).encode()


def _research(index: int) -> Files:
    sign = 1 if index < 4 else -1
    if index in LABELS:
        validation = json.loads((ROOT / "docs/formula-store.json").read_bytes())["validation"]
        paired = validation["interleaved"]
        part = LABELS[index]
        records = [
            (f"contract{k % 128}", a, b)
            for k, (a, b) in enumerate(
                zip(
                    paired["metadata_then_snapshot"]["observations_ns"],
                    paired["snapshot"]["observations_ns"],
                    strict=True,
                )
            )
            if (k % 128) // 32 == part
        ]
        before, after = _paired(records, sign)
        target, expected = _paired([("fixture", 2_300_000, 920_000 + 10_000 * part)], sign)
        return before, after, target, expected
    if not STEPS[index][1]:
        return b"", b"", b"latest_ms,batch,initial_ms\n1.5,check,2.9\n", None
    data = json.loads((ROOT / "docs/formula-repeat.json").read_bytes())["samples"]
    target, expected = _paired(
        [(p["order"], p["fresh_ns"], p["repeat_ns"]) for p in data], sign, reorder=True
    )
    return b"", b"", target, expected


def _event(root: Path, domain: str, i: int) -> dict[str, Any]:
    stage, basis = STEPS[i]
    code = domain == "development"
    ext = "py" if code else "csv"
    before, label, target, expected = _development(i) if code else _research(i)
    thread = f"{domain}-{i + 1}"
    destination = root / f"answer{i}.{ext}"
    inputs = {f"before{i}.{ext}": before, f"after{i}.{ext}": label} if before else {}
    inputs[f"target{i}.{ext}"] = target
    for name, body in inputs.items():
        (root / name).write_bytes(body)
    args = ["-I", "-B", "-m", "atr.workbench", "derive", *inputs, "-o", destination.name]
    env = dict(os.environ, CODEX_HOME=str(root.parent / "client"), CODEX_THREAD_ID=thread)
    env.pop("ATR_NATIVE_MODE", None)
    start = time.perf_counter_ns()
    proc = subprocess.run(
        [sys.executable, *args], cwd=root, env=env, capture_output=True, timeout=20
    )
    ns = time.perf_counter_ns() - start
    actual = destination.read_bytes() if destination.exists() else None
    receipt = json.loads(proc.stdout) if proc.stdout else {}
    same = all((root / k).read_bytes() == v for k, v in inputs.items())
    success = (
        proc.returncode == 0
        and receipt.get("basis") == basis
        and receipt.get("verified") is True
        and receipt.get("readback_bytes") == len(expected)
        and actual == expected
        if expected is not None
        else proc.returncode == 2 and not receipt and actual is None
    )
    # Only the temp installation's evidence can cross turns. Remove our own test
    # inputs and answer after the independent consumer has read the complete artifact.
    for filename in (*inputs, destination.name):
        (root / filename).unlink(missing_ok=True)
    return dict(
        thread=thread,
        stage=stage,
        command=args,
        target_only=not before,
        example_rows=len(before.splitlines()),
        target_rows=len(target.splitlines()),
        returncode=proc.returncode,
        receipt=receipt,
        stderr=proc.stderr.decode("utf-8", errors="replace").strip(),
        elapsed_ns=ns,
        expected_basis=basis,
        oracle_match=expected == actual,
        inputs_preserved=same,
        passed=success and same,
        artifact=actual.decode() if actual is not None and not code else None,
    )


def study() -> dict[str, Any]:
    report: dict[str, Any] = {
        "scope": "One temporary Codex installation, one fresh local workbench process and thread per event. No desktop UI or model calls. No new token measurement. Single elapsed observations include startup. Only stored evidence persists. Decoys for early and withdrawn probes. The research transfer target is replayed after revision to test the sign reversal.",
        "development": {
            "sources": "Four authored labels. Full scripts/formula_repeat_study.py and scripts/formula_search_study.py. Change import and all 2 then 1 calls, median_low then median_high. No execution of project code as a migration target."
        },
        "research": {
            "sources": "docs/formula-store.json validation.interleaved split into four disjoint groups of 32 SQLite contracts (256 pairs each), then docs/formula-repeat.json 32 fresh/repeated pairs by order, columns reordered. Compute latest minus initial mean in ms, then reverse the sign. Decimal oracle from integer ns."
        },
    }
    with tempfile.TemporaryDirectory() as folder, localcontext() as ctx:
        ctx.prec = 50
        base = Path(folder).resolve()
        install_codex(base / "control", base / "client")
        for domain in ("development", "research"):
            work = base / domain
            work.mkdir()
            rows = [_event(work, domain, i) for i in range(len(STEPS))]
            report[domain].update(
                events=rows, passed=sum(r["passed"] for r in rows), total=len(rows)
            )
    return report


if __name__ == "__main__":
    print(json.dumps(study(), indent=2, ensure_ascii=False))
