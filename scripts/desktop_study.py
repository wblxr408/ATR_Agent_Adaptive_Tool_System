"""Prepare local tasks and grade immutable per-turn copies. Never sends a message.

The runner supplies native desktop thread IDs only at measurement time.  The
public report contains no IDs, workspace paths, response bodies or commands.
"""

from __future__ import annotations

import argparse
import importlib
import json
import re
import secrets
from pathlib import Path
from typing import Any

from scripts.desktop_meter import StudyBinding, compare, measure

Row = dict[str, Any]
CORE = ("dev", "repair", "science", "replication")
NAMES = (*CORE, "holdout", "migration", "hard_dev", "hard_sci", "blind_dev", "blind_sci")


def _task(name: str) -> Row:
    if name not in NAMES:
        raise ValueError("unknown task")
    return dict(importlib.import_module("scripts.desktop_" + name).task())


def _resolve(root: Path, child: str) -> Path:
    path = root / child
    if not re.fullmatch("outputs/case-[a-f0-9]{8}", child) or path.resolve() != path.absolute():
        raise ValueError("use a local prepared workspace")
    return path


def _prompts(directory: str, task: Row) -> list[str]:
    prefix = f"只在项目的 {chr(96)}{directory}{chr(96)} 目录里工作，不联网，不提交或推送。"
    return [prefix + p for p in task["prompts"]]


def prepare(root: Path, name: str) -> Row:
    task = _task(name)
    directory = "outputs/case-" + secrets.token_hex(4)
    target = _resolve(root, directory)
    target.mkdir(parents=True)
    for key, body in task["files"].items():
        if Path(key).name != key:
            raise ValueError("expected a file name")
        with (target / key).open("xb") as f:
            f.write(body)
    return dict(dir=directory, prompts=_prompts(directory, task))


def _folder(root: Path, source: Path, turn: int) -> Path:
    if not 1 <= turn <= 16:
        raise ValueError("invalid round")
    dest = root / ".atr" / "desktop-snapshots" / source.name / str(turn)
    if dest.resolve() != dest.absolute():
        raise ValueError("unsafe archive path")
    return dest


def capture(root: Path, directory: str, turn: int) -> None:
    source = _resolve(root, directory)
    dest = _folder(root, source, turn)
    dest.mkdir(parents=True)
    for f in source.iterdir():
        if f.name == "__pycache__" and f.is_dir():
            continue
        if (
            not f.is_file()
            or f.resolve() != f.absolute()
            or f.stat().st_nlink != 1
            or f.stat().st_size > 1048576
        ):
            raise ValueError("unexpected output or unsafe link")
        with (dest / f.name).open("xb") as out:
            out.write(f.read_bytes())


def grade(root: Path, directory: str, name: str, meter: Row, trial: int) -> Row:
    from scripts.desktop_sequence import verify_sequence

    source = _resolve(root, directory)
    task = _task(name)
    folders = []
    checks = {}
    by_turn = []
    for i in range(1, len(task["prompts"]) + 1):
        folder = _folder(root, source, i)
        paths = list(folder.iterdir())
        if any(
            p.resolve() != p.absolute() or not p.is_file() or p.stat().st_nlink != 1 for p in paths
        ):
            raise ValueError("unsafe archive")
        folders.append(folder)
        values = task["verify"](folder, i)
        values["scoped"] = not ({p.name for p in paths} - set(task["files"]) - set(task["outputs"]))
        checks.update({f"{i}.{k}": v for k, v in values.items()})
        by_turn.append(
            dict(passed=all(values.values()), correct=sum(values.values()), possible=len(values))
        )
    diagnostics = verify_sequence(name, folders) if name in CORE else {}
    if name == "migration":
        from scripts.desktop_precision import verify

        diagnostics = verify(folders[-1])
    return dict(
        name=name,
        trial=trial,
        meter=meter,
        checks=checks,
        by_turn=by_turn,
        diagnostics=diagnostics,
        required_diagnostics=sorted(diagnostics),
    )


def _usable_turns(row: Row) -> int:
    # Keep the original field score unchanged. Precision checks apply to the final delivery.
    passed = [turn["passed"] is True for turn in row["by_turn"]]
    for key, ok in row.get("diagnostics", {}).items():
        if ok is not True:
            match = re.search(r"_t(\d+)(?:_|$)", key)
            index = int(match[1]) if match else len(passed)
            if not 1 <= index <= len(passed):
                raise ValueError("invalid diagnostic turn")
            passed[index - 1] = False
    return sum(passed)


def _require_diagnostics(row: Row) -> Row:
    if row["name"] == "migration":
        from scripts.desktop_precision import _fixtures

        # Also protect old snapshots which predate the required-diagnostics field.
        return dict(row, required_diagnostics=sorted(_fixtures()))
    return row


def _summary(off: list[Row], auto: list[Row]) -> Row:
    out = compare([_require_diagnostics(r) for r in off], [_require_diagnostics(r) for r in auto])
    if out["verdict"] == "incomplete":
        return out
    for arm, entries in [("off", off), ("auto", auto)]:
        totals = out[arm]
        values = [m["meter"]["cold_start_estimate"] for m in entries]
        totals["cold_start"] = sum(values) if None not in values else None
        totals["followup"] = sum(t["noncached"] for m in entries for t in m["meter"]["turns"][1:])
        totals["turns"] = sum(len(m["by_turn"]) for m in entries)
        totals["turns_passed"] = sum(_usable_turns(m) for m in entries)
        totals["task_mean_quality"] = sum(
            sum(m["checks"].values()) / len(m["checks"]) for m in entries
        ) / len(entries)
    for key, metric in [("cold_saving", "cold_start"), ("followup_saving", "followup")]:
        a, b = out["off"][metric], out["auto"][metric]
        out[key] = 1 - b / a if a and b is not None else None
    return out


def report(off: list[Row], auto: list[Row]) -> Row:
    per_task = {}
    for name in sorted({e["name"] for e in off + auto}):
        per_task[name] = _summary(
            [e for e in off if e["name"] == name], [e for e in auto if e["name"] == name]
        )
    result: Row = dict(overall=_summary(off, auto), tasks=per_task, rows={"off": off, "auto": auto})
    if any("assignment" in r for r in off + auto):
        # Quarantine assignment errors by pair. A failed grade or missing bill
        # remains in its assigned arm and cannot disappear from the denominator.
        excluded = {
            (r["name"], r["trial"])
            for on, group in [(False, off), (True, auto)]
            for r in group
            if any(state is not on for state in r.get("assignment", {}).get("guide_events", []))
            or (not on and (r["meter"].get("atr_mcp") or r["meter"].get("workbench_calls")))
        }

        def eligible(entries: list[Row]) -> list[Row]:
            return [r for r in entries if (r["name"], r["trial"]) not in excluded]

        totals = [result["overall"][arm]["noncached"] for arm in ("off", "auto")]
        result["audit"] = dict(
            excluded_pairs=[dict(name=name, trial=trial) for name, trial in sorted(excluded)],
            spent=None if None in totals else sum(totals),
            eligible=_summary(eligible(off), eligible(auto)) if excluded else result["overall"],
        )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="cmd", required=True)
    actions.add_parser("prepare").add_argument("name", choices=NAMES)
    snap = actions.add_parser("capture")
    snap.add_argument("directory")
    snap.add_argument("turn", type=int)
    reporting = actions.add_parser("report")
    reporting.add_argument("manifest", type=Path)
    reporting.add_argument(
        "--audit-desktop",
        action="store_true",
        help="Bind each visible thread to its prompts and require stable desktop instructions",
    )
    reporting.add_argument(
        "--learn-home",
        type=Path,
        help="Review paired deliveries against the specified local ATR execution history",
    )
    args = parser.parse_args()
    root = Path.cwd()
    if args.cmd == "prepare":
        print(json.dumps(prepare(root, args.name), ensure_ascii=False))
    elif args.cmd == "capture":
        capture(root, args.directory, args.turn)
    else:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        groups: dict[str, list[Row]] = {"off": [], "auto": []}
        seen = set()
        bound = set()
        distinct = len({row["dir"] for row in manifest}) == len(manifest)
        for rec in manifest:
            if rec["id"] in seen:
                parser.error("one unique desktop conversation per observation required")
            seen.add(rec["id"])
            task = _task(rec["name"])
            binding = (
                StudyBinding(root, _prompts(rec["dir"], task))
                if args.learn_home or args.audit_desktop
                else None
            )
            meter = measure(rec["id"], len(task["prompts"]), binding=binding)
            row = grade(root, rec["dir"], rec["name"], meter, rec["trial"])
            if binding:
                auto_mode = rec["mode"] == "auto"
                stable = all(g == auto_mode for g in binding.guides)
                isolated = (
                    binding.matched
                    and distinct
                    and stable
                    and (auto_mode or not (meter["atr_mcp"] or meter["workbench_calls"]))
                )
                if args.audit_desktop:
                    isolated = isolated and bool(binding.guides)
                    row["assignment"] = dict(
                        isolated=isolated,
                        prompts_matched=binding.matched,
                        guide_events=binding.guides,
                    )
                if isolated and meter["complete"]:
                    bound.add((rec["name"], rec["trial"], rec["mode"]))
            groups[rec["mode"]].append(row)
        result = report(**groups)
        if args.learn_home is not None:
            from atr.adaptive import review_study

            def matched(r: Row) -> bool:
                return all((r["name"], r["trial"], side) in bound for side in ("off", "auto"))

            eligible = result["overall"]["verdict"] != "incomplete" and len(
                {row["dir"] for row in manifest}
            ) == len(manifest)
            off = [row for row in groups["off"] if eligible and matched(row)]
            auto = [row for row in groups["auto"] if eligible and matched(row)]
            review = (
                review_study(
                    args.learn_home, root, off, auto, [row for row in manifest if matched(row)]
                )
                if off
                else {"reviewed": 0, "skipped": 0}
            )
            result["learning"] = dict(
                matched_pairs=len(off),
                reviewed=review["reviewed"],
                skipped=review["skipped"] + max(len(v) for v in groups.values()) - len(off),
            )
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
