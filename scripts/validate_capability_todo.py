"""Check the reviewed ATR plan and resolve its completion evidence."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from atr.errors import ATRError
from atr.models import Json

ROOT = Path(__file__).resolve().parents[1]
PLAN_PATH = "docs/atr-capability-todo"
BASELINE = "9bdf67c342e6f4978d8d838c8983727da9826d17"
BASELINE_FILES = ("todo.json", "todo.schema.json", "capabilities.schema.json")


def read_json(path: Path) -> Json:
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def check(schema: Json, value: Any, label: str) -> None:
    error = next(Draft202012Validator(schema, format_checker=FormatChecker())
                 .iter_errors(value), None)
    if error is not None:
        raise ATRError("todo_contract", f"{label} {error.json_path}: {error.message}")


def check_baseline(current: dict[str, Json], reviewed: dict[str, Json]) -> None:
    for name in BASELINE_FILES:
        if current[name] == reviewed[name]:
            continue
        if name == "todo.json":
            for expected, actual in zip(reviewed[name]["tasks"], current[name]["tasks"], strict=True):
                if expected != actual:
                    raise ATRError("todo_drift", f"{expected['id']} differs from reviewed baseline")
        raise ATRError("todo_drift", f"{name} differs from reviewed baseline")


def evidence(plan_dir: Path, ref: str, task: str) -> tuple[Json, Any, str]:
    name, _, section = ref.partition(":")
    if not name.startswith(f"{PLAN_PATH}/evidence/"):
        raise ATRError("todo_evidence", f"{task} invalid evidence reference {ref}")
    path = (plan_dir / "evidence" / Path(name).name).resolve()
    if path.parent != (plan_dir / "evidence").resolve() or name != f"{PLAN_PATH}/evidence/{path.name}":
        raise ATRError("todo_evidence", f"{task} invalid evidence reference {ref}")
    try:
        document = read_json(path)
        entry: Any = document
        for key in section.split("/") if section else ():
            entry = entry[key]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ATRError("todo_evidence", f"{task} missing evidence {ref}") from exc
    if not entry:
        raise ATRError("todo_evidence", f"{task} empty evidence {ref}")
    return document, entry, section


def verified_completion(
    plan_dir: Path, plan: Json, task: Json, proof: Json, definitions: Json, states: dict[str, str],
) -> None:
    task_id = task["id"]
    revision = proof["implementation_revision"]

    def resolve(ref: str, section: str | None = None) -> Any:
        document, entry, actual = evidence(plan_dir, ref, task_id)
        if (document.get("implementation_revision") != revision
                or document.get("plan_version") != plan["plan_version"]):
            raise ATRError("todo_evidence", f"{task_id} mismatched evidence revision {ref}")
        if section is not None and actual != section:
            raise ATRError("todo_evidence", f"{task_id} expected {section}, got {ref}")
        return entry

    for dependency in task["depends_on"]:
        actual = proof["dependencies"][dependency]
        expected = f"{PLAN_PATH}/evidence/{dependency}.json"
        if actual != expected or states[dependency] != "done":
            raise ATRError("todo_evidence", f"{task_id} unverified dependency {dependency}")
    acceptance = resolve(proof["evidence_record"], f"acceptance/{task_id}")
    review = resolve(proof["review_ref"], f"host_review/{task_id}")
    resolve(proof["regression_ref"], f"acceptance/{task_id}")
    if review.get("actor") != "host" or review.get("verdict") != "pass":
        raise ATRError("todo_evidence", f"{task_id} host review has not passed")
    refs = set(proof["result_refs"])
    for ref in refs:
        result = resolve(ref)
        pointer = task["contracts"]["result"].partition("#")[2]
        check({"$defs": definitions, "$ref": "#" + pointer}, result, f"{task_id} result")
    for case_id, case in proof["cases"].items():
        case_entry = acceptance.get(case_id, {})
        run_name = case["run_ref"].rsplit("/", 1)[-1]
        run = resolve(case["run_ref"], f"test_cases/{run_name}")
        if (run.get("verdict") != "pass" or case_entry.get("verdict") != "pass"
                or run_name not in case_entry.get("tests", [])):
            raise ATRError("todo_evidence", f"{task_id}/{case_id} has no passing run")
        for ref in case["observed"].values():
            if ref is not None:
                resolve(ref, f"acceptance/{task_id}/{case_id}")
        if task_id > "ATR-05":
            source = proof["evidence_record"].partition(":")[0]
            request = resolve(f"{source}:runtime_requests/{task_id}/{case_id}")
            pointer = task["contracts"]["request"].partition("#")[2]
            check({"$defs": definitions, "$ref": "#" + pointer}, request, f"{task_id}/{case_id} request")
            if f"{source}:runtime_results/{task_id}/{case_id}" not in refs:
                raise ATRError("todo_evidence", f"{task_id}/{case_id} has no typed runtime result")


def audit(
    plan_dir: Path, reviewed: Path | dict[str, Json], required: set[str] | None = None,
) -> dict[str, str]:
    current = {name: read_json(plan_dir / name) for name in BASELINE_FILES}
    if isinstance(reviewed, Path):
        reviewed = {name: read_json(reviewed / name) for name in BASELINE_FILES}
    plan = current["todo.json"]
    for name in BASELINE_FILES[1:]:
        Draft202012Validator.check_schema(current[name])
    check(current["todo.schema.json"], plan, "TODO")
    check_baseline(current, reviewed)
    definitions = current["capabilities.schema.json"]["$defs"]
    states: dict[str, str] = {}
    for task in plan["tasks"]:
        task_id = task["id"]
        path = plan_dir / "evidence" / f"{task_id}.json"
        try:
            completion = read_json(path)
        except FileNotFoundError:
            states[task_id] = "todo"
            continue
        pointer = task["contracts"]["completion"].partition("#")[2]
        check({"$defs": definitions, "$ref": "#" + pointer}, completion, f"{task_id} completion")
        proof = completion["payload"]
        if proof["status"] == "done":
            verified_completion(plan_dir, plan, task, proof, definitions, states)
        states[task_id] = proof["status"]
    for task_id in sorted(required or ()):
        status = states.get(task_id, "unknown")
        if status != "done":
            raise ATRError("todo_incomplete", f"{task_id} is {status}")
    return states


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require", nargs="+", metavar="ATR-NN", help="fail unless these are done")
    parser.add_argument("--require-all", action="store_true", help="fail unless the full TODO is done")
    args = parser.parse_args()
    try:
        reviewed = {
            name: json.loads(subprocess.check_output(
                ["git", "show", f"{BASELINE}:{PLAN_PATH}/{name}"], cwd=ROOT, encoding="utf-8",
            ))
            for name in BASELINE_FILES
        }
        states = audit(ROOT / PLAN_PATH, reviewed, set(args.require or ()))
        print(json.dumps(states, indent=2))
        return int(args.require_all and any(state != "done" for state in states.values()))
    except (ATRError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
