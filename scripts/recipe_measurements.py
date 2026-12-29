"""Transfer runtime statistics to held-out NIST measurements via native submit hooks.

Run with a folder containing the original NIST StRD Michelso.dat, Lew.dat and
Mavro.dat files. Only the last N numerical observations of each file are used.
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from atr.client_install import install_codex

REFERENCE = {
    "Michelso": (100, "299.852400000000", "0.0790105478190518"),
    "Mavro": (50, "2.00185600000000", "0.000429123454003053"),
    "Lew": (200, "-177.435000000000", "277.332168044316"),
}
ROOT = Path(__file__).resolve().parents[1]
PROMPT = "参照 series.csv 和 reference.csv 的样例，汇总 measurements.csv"
CALIBRATE = PROMPT + "，跨列复用已验证的方法。"
type Row = dict[str, Any]


def _value(number: Decimal) -> str:
    return f"{number.normalize():f}"


def _input(folder: Path, name: str) -> str:
    size, center, spread = REFERENCE[name]
    lines = (folder / (name + ".dat")).read_text(encoding="ascii").strip().splitlines()[-size:]
    values = [Decimal(line.strip()) for line in lines]
    if len(values) != size or statistics.mean(values) != Decimal(center):
        raise ValueError(f"Unexpected measurements in {name}")
    if statistics.stdev(values).quantize(Decimal(spread)) != Decimal(spread):
        raise ValueError(f"Unmatched sample SD in {name}")
    return "".join(f"{v},{name}\n" for v in values)


def _expected(name: str) -> str:
    _, center, spread = REFERENCE[name]
    return f"{name},{_value(Decimal(center))},{_value(round(Decimal(spread), 6))}\n"


def _teach(index: int) -> tuple[str, str, str, str]:
    timing = json.loads((ROOT / "docs/formula-store.json").read_bytes())["validation"][
        "interleaved"
    ]
    series = timing["snapshot"]["observations_ns"]
    observations = "test,ns\n"
    summary = "test,center,spread\n"
    for k in range(64 * index, 64 * (index + 1)):
        values = [Decimal(n) for n in series[k::128]]
        observations += "".join(f"case{k},{v}\n" for v in values)
        summary += f"case{k},{_value(statistics.mean(values))},{_value(round(statistics.stdev(values), 6))}\n"
    return (
        observations,
        summary,
        "test,ns\nprobe,12\nprobe,15\nprobe,18\n",
        "test,center,spread\nprobe,15,3\n",
    )


def _ask(work: Path, prompt: str, label: str, sample: tuple[str, str, str, str]) -> Row:
    names = ("series.csv", "reference.csv", "measurements.csv")
    for name, data in zip(names, sample[:3], strict=True):
        (work / name).write_bytes(data.encode())
    event = dict(
        session_id=label,
        turn_id="first",
        cwd=str(work),
        model="hook-only",
        hook_event_name="UserPromptSubmit",
        prompt=prompt,
    )
    env = os.environ.copy()
    env["CODEX_HOME"] = str(work.parent / "client")
    env.pop("ATR_NATIVE_MODE", None)
    start = time.perf_counter_ns()
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "atr.hook",
            "--home",
            str(work.parent / "control"),
            "--client",
            "codex",
        ],
        cwd=work,
        env=env,
        capture_output=True,
        input=json.dumps(event).encode(),
        timeout=15,
        check=True,
    )
    elapsed = time.perf_counter_ns() - start
    context = json.loads(result.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")
    actual = json.loads(context.split("\n", 1)[1]) if context.startswith("ATR/") else {}
    expect = sample[3] if label != "cold" else None
    ok = (
        actual.get("output") == expect
        and actual.get("basis")
        == ("calibrated" if label == "transfer" else "synthesized" if expect else None)
        and (actual.get("verified") is True if expect else not actual)
    )
    return dict(
        stage=label, elapsed_ns=elapsed, prompt=prompt, receipt=actual, expected=expect, passed=ok
    )


def study(folder: Path) -> Row:
    with localcontext() as ctx:
        ctx.prec = 50
        bodies = {k: _input(folder, k) for k in REFERENCE}
        results: list[Row] = []
        for target in bodies:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                install_codex(base / "control", base / "client")
                work = base / "lab"
                work.mkdir()
                others = [name for name in bodies if name != target]
                batch = (
                    "value,run\n" + "".join(bodies[n] for n in others),
                    "run,center,spread\n" + "".join(_expected(n) for n in others),
                    "value,run\n" + bodies[target],
                    "run,center,spread\n" + _expected(target),
                )
                events = [_ask(work, CALIBRATE, "cold", batch)]
                events.extend(_ask(work, PROMPT, f"learn-{i}", _teach(i)) for i in range(2))
                events.append(_ask(work, CALIBRATE, "transfer", batch))
                results.append(dict(held_out=target, calibration=others, events=events))
    return dict(
        scope="Local Codex submit hook, no model billing. Separate clean state per fold. Cold abstention, two training sessions on SQLite snapshot times, transfer with two labeled instrument series. The held-out observations are available, their aggregate labels are not.",
        sources={
            k: dict(
                url=f"https://www.itl.nist.gov/div898/strd/univ/data/{k}.dat",
                n=n,
                mean=m,
                sample_sd=s,
            )
            for k, (n, m, s) in REFERENCE.items()
        },
        training="docs/formula-store.json validation.interleaved.snapshot.observations_ns. Two sets of 64 contracts, eight observations per contract. Reference statistics computed with Decimal and statistics.",
        grading="Exact mean, sample SD (n - 1) rounded to six decimal places, half even. Exact CSV order and text. Compare with NIST published values, with original inputs independently checked before transfer.",
        folds=results,
        passed=sum(e["passed"] for f in results for e in f["events"]),
    )


if __name__ == "__main__":
    print(json.dumps(study(Path(sys.argv[1])), ensure_ascii=False, indent=2))
