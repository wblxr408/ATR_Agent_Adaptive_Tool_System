"""Replay labelled drift cases through the same stateful decision as the desktop."""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from typing import Any

from atr import adaptive
from atr.formula_flow import evaluate

_REPORT = Path(__file__).resolve().parents[1] / "docs/formula-evolution.json"


def _table(data: dict[str, Any]) -> dict[str, bytes]:
    rows = ["x,y,z,score"]
    rows.extend(
        ",".join(map(str, [*r, n])) for r, n in zip(data["rows"], data["labels"], strict=True)
    )
    rows.extend(",".join(map(str, r)) + "," for r in data["blind"])
    return {"batch.csv": ("\n".join(rows) + "\n").encode()}


def run() -> dict[str, Any]:
    data = json.loads(_REPORT.read_bytes())["runs"][0]
    results = []
    for item in data["trials"]:
        parent = data["seeds"][item["id"].split(".")[0]]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            with adaptive.connect(home):
                pass
            trial = evaluate(home, _table(parent), "workbench", target="score")
            if not trial or list(trial.output["output"].values()) != parent["expected"]:
                raise ValueError("Original design did not reproduce its independent reference")
            with adaptive.connect(home) as db:
                db.execute("BEGIN IMMEDIATE")
                if not trial.commit(
                    db, time.time(), thread=adaptive.key("first"), turn=adaptive.key("1")
                ):
                    raise ValueError("Could not seed a new local project")
            begin = time.perf_counter_ns()
            result = evaluate(home, _table(item), "workbench", target="score")
            ns = time.perf_counter_ns() - begin
            reply = result.output if result else {}
            got = list(reply.get("output", {}).values())
            reject = bool(item["reject_reason"])
            right = sum(a == b for a, b in zip(item["expected"], got, strict=False))
            results.append(
                dict(
                    id=item["id"],
                    elapsed_ns=ns,
                    basis=reply.get("basis"),
                    formula=reply.get("formula"),
                    predictions=got,
                    correct=right,
                    reject=reject,
                    passed=not got if reject else got == item["expected"],
                )
            )
    return dict(
        scope="Current host decision and independent verifier after a single initial proposal. No Codex model. Fresh database per rule change.",
        source=_REPORT.name,
        totals=dict(
            attempts=len(results),
            solved=sum(r["passed"] and not r["reject"] for r in results),
            safe_refusals=sum(r["passed"] and r["reject"] for r in results),
            correct_rows=sum(r["correct"] for r in results if not r["reject"]),
        ),
        results=results,
    )


if __name__ == "__main__":
    report = run()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(int(not all(row["passed"] for row in report["results"])))
