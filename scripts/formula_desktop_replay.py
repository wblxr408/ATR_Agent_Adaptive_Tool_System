"""Run the observed preview/delivery sequence on the final runtime, without a model."""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from atr import adaptive
from atr.client_install import install_codex
from atr.formula_store import summary
from scripts import desktop_formula_case, desktop_formula_drift


def run() -> list[dict[str, Any]]:
    data = json.loads(
        (Path(__file__).resolve().parents[1] / "docs/formula-deliveries.json").read_bytes()
    )
    tasks = {"formula_case": desktop_formula_case.task, "formula_drift": desktop_formula_drift.task}
    receipts = []
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        home, client = base / "control", base / "client"
        install_codex(home, client)
        project = base / "project"
        (project / ".git").mkdir(parents=True)
        for trial in data:
            if trial["mode"] != "auto":
                continue
            task = tasks[trial["name"]]()
            cwd = project / trial["name"]
            cwd.mkdir()
            for filename, raw in task["files"].items():
                (cwd / filename).write_bytes(raw)
            for trace in trial["reported_programs"]:
                i = trace["turn"] - 1
                src = list(task["files"])[i]
                out = task["outputs"][i]
                args = ["infer", src, trace["target"]]
                if trace["basis"] == "remapped":
                    args.append("--reuse")
                if not trace["preview"]:
                    args.extend(["-o", out])
                env = dict(os.environ, CODEX_HOME=str(client), CODEX_THREAD_ID=trial["name"])
                begin = time.perf_counter_ns()
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-m", "atr.workbench", *args],
                    cwd=cwd,
                    capture_output=True,
                    timeout=15,
                    env=env,
                    check=True,
                )
                ns = time.perf_counter_ns() - begin
                report = json.loads(result.stdout)
                if trace["preview"]:
                    hidden = list(report["output"].values())
                else:
                    if not all(task["verify"](cwd, i + 1).values()):
                        raise ValueError("A final table failed its independent grade")
                    original = csv.reader(io.StringIO(task["files"][src].decode()))
                    with (cwd / out).open(encoding="utf-8-sig", newline="") as f:
                        hidden = [
                            int(y[-1])
                            for x, y in zip(original, csv.reader(f), strict=True)
                            if not x[-1]
                        ]
                if hidden != trial["grades"][i]["actual"] or any(
                    trace[key] != report[key]
                    for key in ("basis", "columns", "formula", "target", "known")
                ):
                    raise ValueError("Changed user-visible reconstruction")
                with adaptive.connect(home, create=False) as db:
                    state = summary(db, adaptive._project(cwd), time.time())
                receipts.append(
                    dict(
                        task=trial["name"],
                        turn=i + 1,
                        preview=trace["preview"],
                        elapsed_ns=ns,
                        basis=report["basis"],
                        rechecked=report.get("rechecked_examples", False),
                        correct=len(hidden),
                        state=state,
                    )
                )
    if len(receipts) != 16 or sum(r["correct"] for r in receipts if not r["preview"]) != 672:
        raise ValueError("Incomplete sequence")
    return receipts


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
