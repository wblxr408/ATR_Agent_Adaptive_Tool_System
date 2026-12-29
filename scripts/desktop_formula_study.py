"""Run the native UserPromptSubmit hook in isolated processes without a model.

Use python -m scripts.desktop_formula_study --check to repeat the behaviour
checks. The parent process alone sees held-out labels; the child receives
only a masked input file, a natural language request and its local control store.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from scripts import desktop_formula_blind, desktop_formula_history

Record = dict[str, Any]
_REPORT = Path(__file__).resolve().parents[1] / "docs" / "formula-study.json"


def _mask(path: Path, task: Record) -> None:
    delimiter = "\t" if path.suffix == ".tsv" else ","
    with path.open("x", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter=delimiter, lineterminator="\n")
        writer.writerow([*task["fields"], task["target"]])
        for i, row in enumerate(task["rows"]):
            writer.writerow([*row, task["labels"][i] if i < task["train"] else ""])


def _hook(file: Path, home: Path, query: str) -> Record:
    event = dict(
        session_id=uuid4().hex,
        turn_id="one",
        cwd=str(file.parent),
        hook_event_name="UserPromptSubmit",
        prompt=query,
        model="local-model",
    )
    env = dict(os.environ)
    for key in ("ATR_NATIVE_MODE", "ATR_NATIVE_MEASURE", "CODEX_THREAD_ID"):
        env.pop(key, None)
    env["CODEX_HOME"] = str(home.parent / "isolated-client")
    started = time.perf_counter_ns()
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-m",
                "atr.hook",
                "--home",
                str(home),
                "--client",
                "codex",
            ],
            cwd=file.parent,
            input=json.dumps(event).encode(),
            env=env,
            capture_output=True,
            timeout=15,
        )
        elapsed = time.perf_counter_ns() - started
        base = dict(elapsed_ns=elapsed, exit_code=result.returncode)
        if result.returncode:
            return dict(**base, error="hook_exit")
        packet = json.loads(result.stdout)
        if packet == {}:
            return dict(**base, abstained=True, context_bytes=0)
        response = packet["hookSpecificOutput"]
        text = response["additionalContext"]
        if response["hookEventName"] != "UserPromptSubmit" or not text.startswith("ATR/formula "):
            return dict(**base, error="unexpected_context")
        payload = json.loads(text.split("\n", 1)[1])
        if not isinstance(payload["output"], dict):
            return dict(**base, error="invalid_output")
        return dict(
            **base,
            abstained=False,
            context_bytes=len(text.encode()),
            basis=payload["basis"],
            predicted=payload["output"],
            formula=payload["formula"],
            columns=payload["columns"],
            target=payload["target"],
            known=payload["known"],
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        subprocess.TimeoutExpired,
    ) as exc:
        return dict(elapsed_ns=time.perf_counter_ns() - started, error=type(exc).__name__)


def _score(task: Record, response: Record, required: str) -> Record:
    gold = {str(i + 1): label for i, label in enumerate(task["labels"]) if i >= task["train"]}
    observed = response.get("predicted", {})
    correct = (
        sum(type(observed.get(k)) is int and observed[k] == value for k, value in gold.items())
        if isinstance(observed, dict)
        else 0
    )
    exact = (
        not response.get("error")
        and response.get("abstained") is False
        and response.get("target") == task["target"]
        and response.get("columns") == sorted(task["fields"], key=str.casefold)
        and type(response.get("known")) is int
        and response["known"] == len(set(task["rows"][: task["train"]]))
        and isinstance(observed, dict)
        and len(observed) == len(gold) == correct
    )
    if required == "abstain":
        passed = (
            response.get("abstained") is True
            and not response.get("error")
            and "predicted" not in response
        )
    else:
        passed = exact and response.get("basis") == required
    return dict(required=required, expected=gold, correct=correct, exact=exact, passed=passed)


def _trial(task: Record, path: Path, home: Path, required: str, *, arm: str) -> Record:
    query = f"分析 {path.name}，根据已有样例推断 {task['target']} 的整数公式，补齐缺失值。"
    response = _hook(path, home, query)
    return dict(
        id=task["id"],
        arm=arm,
        prompt=query,
        fields=task["fields"],
        target=task["target"],
        train=task["train"],
        sources=task.get("sources", []),
        duplicates=task.get("duplicates", []),
        response=response,
        **_score(task, response, required),
    )


def _summarize(items: list[Record]) -> Record:
    return dict(
        attempts=len(items),
        passed=sum(x["passed"] for x in items),
        exact=sum(x["exact"] for x in items),
        errors=sum("error" in x["response"] for x in items),
        abstained=sum(x["response"].get("abstained") is True for x in items),
        wrong=sum(x["response"].get("abstained") is False and not x["exact"] for x in items),
        predicted_rows=sum(len(x["response"].get("predicted", {})) for x in items),
        correct_rows=sum(x["correct"] for x in items),
        held_out_rows=sum(len(x["expected"]) for x in items),
        elapsed_ns=sum(x["response"]["elapsed_ns"] for x in items),
    )


def run() -> Record:
    synthetic, history = [], []
    for item in desktop_formula_blind.cases():
        task = dict(item, fields=[f"x{i}" for i in range(len(item["rows"][0]))], target="result")
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            file = root / "project" / "records.csv"
            file.parent.mkdir()
            _mask(file, task)
            required = "synthesized" if item["expect"] == "solve" else "abstain"
            synthetic.append(_trial(task, file, root / "control", required, arm="fresh"))
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        folder = root / "project"
        folder.mkdir()
        for task in desktop_formula_history.cases():
            name = task["id"].replace(".", "_")
            if task["stage"] == "transfer":
                path = folder / (name + ".tsv")
                _mask(path, task)
                history.append(_trial(task, path, root / ("cold-" + name), "abstain", arm="cold"))
                history.append(_trial(task, path, root / "control", "transferred", arm="learned"))
            else:
                path = folder / (name + ".csv")
                _mask(path, task)
                history.append(
                    _trial(task, path, root / "control", "synthesized", arm="development")
                )
    groups = {
        "solve": [x for x in synthetic if x["required"] == "synthesized"],
        "abstain": [x for x in synthetic if x["required"] == "abstain"],
        **{k: [x for x in history if x["arm"] == k] for k in ("development", "cold", "learned")},
    }
    return dict(
        scope="UserPromptSubmit subprocess only, no Codex model and no model token or quality comparisons.",
        replay="Frozen public desktop turns replayed as data. Cold and learned use identical four-label TSV files.",
        counter="Wall time includes Python startup, project-bound SQLite and hook execution. An empty successful response is reported as abstention, including any silent fallback.",
        totals={k: _summarize(v) for k, v in groups.items()},
        synthetic=synthetic,
        history=history,
    )


def _behavior(result: Record) -> Record:
    """Compare decisions, all predicted values and all inputs except wall clock."""
    return json.loads(
        json.dumps(result),
        object_hook=lambda row: {k: v for k, v in row.items() if k != "elapsed_ns"},
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--check", action="store_true", help="Compare with the latest recorded behaviour"
    )
    group.add_argument("--record", action="store_true", help="Append one local study to the report")
    args = parser.parse_args()
    result = run()
    print(json.dumps(result["totals"] if args.check or args.record else result, indent=2))
    if args.check:
        previous = json.loads(_REPORT.read_bytes())["runs"][-1]
        if _behavior(result) != _behavior(previous):
            print("Replay differs from the recorded results", file=sys.stderr)
            return 1
    if args.record:
        data = json.loads(_REPORT.read_bytes()) if _REPORT.exists() else {"runs": []}
        data["runs"].append(result)
        _REPORT.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    return int(
        any(not t["attempts"] or t["passed"] != t["attempts"] for t in result["totals"].values())
    )


if __name__ == "__main__":
    raise SystemExit(main())
