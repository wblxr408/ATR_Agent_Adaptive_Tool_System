"""Scoped calculation for native clients that can run tools but skip submit hooks."""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from atr import adaptive
from atr.inference_contract import Decision
from atr.prompt_hook import _EXCLUDE, _named_files, _unsafe

_CSV_MODES = ("units", "cluster", "balanced")


def _fill(args: argparse.Namespace, raw: bytes, result: dict[str, Any]) -> dict[str, Any]:
    """Preserve cell values and order, changing only the requested blank cells."""
    if (
        not re.fullmatch(r"[\w-][\w. -]{0,100}\.csv", args.o)
        or _EXCLUDE.search(args.o)
        or Path(args.o).is_reserved()
    ):
        raise ValueError("Only a new local CSV can be delivered")
    sep = "\t" if args.file.lower().endswith(".tsv") else ","
    source = io.StringIO(raw.decode("utf-8-sig"), newline="")
    header, *rows = csv.reader(source, delimiter=sep, strict=True)
    column = header.index(args.target)
    predictions = result["output"]
    filled = 0
    for i, row in enumerate(rows, 1):
        if not row[column]:
            value = predictions.get(str(i))
            if type(value) is not int:
                raise ValueError("Unresolved target")
            row[column] = str(value)
            filled += 1
    if not filled or filled != len(predictions):
        raise ValueError("Prediction count mismatch")
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    encoded = buf.getvalue().encode("utf8")
    with Path(args.o).open("x+b") as stream:
        if stream.write(encoded) != len(encoded):
            raise OSError("Incomplete publication")
        stream.flush()
        stream.seek(0)
        observed = stream.read(len(encoded) + 1)
        current = Path(args.o).lstat()
        if (
            observed != encoded
            or not os.path.samestat(current, os.fstat(stream.fileno()))
            or current.st_nlink != 1
        ):
            raise ValueError("CSV changed during publication")
        check = csv.reader(io.StringIO(observed.decode("utf8"), newline=""), strict=True)
        if next(check, None) != header or any(a != b for a, b in zip(check, rows, strict=True)):
            raise ValueError("CSV row mismatch")
    args._output_bytes = encoded
    return {
        **{k: v for k, v in result.items() if k not in ("output", "indexing")},
        "rows": len(rows),
        "filled": filled,
        "readback_rows": len(rows),
    }


def _infer(args: argparse.Namespace, root: Path, data: dict[str, bytes]) -> dict[str, Any]:
    from atr.formula_flow import evaluate

    receipt = getattr(args, "_receipt", None)
    if not receipt and adaptive._home() is not None:
        # The managed invocation could not acquire its host receipt.
        return {}
    home = receipt[0] if receipt else None
    trial = evaluate(
        home, data, "workbench", target=args.target, remap=getattr(args, "reuse", False)
    )
    if not trial or _named_files(root, list(data)) != data:
        return {}
    result = trial.output
    if result and _unsafe(json.dumps(result, ensure_ascii=False, allow_nan=False)):
        return {}

    def publish() -> dict[str, Any]:
        report = result
        if result and getattr(args, "o", None):
            report = _fill(args, next(iter(data.values())), result)
        if (receipt or getattr(args, "o", None)) and _named_files(root, list(data)) != data:
            raise ValueError("Source changed during publication")
        return report

    if not receipt:
        return publish()
    with adaptive.connect(receipt[0], create=False) as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(
            "SELECT 1 FROM runs WHERE thread=? AND turn=? AND closed=0 AND expected LIKE 'wb3:%'",
            receipt[1:3],
        ).fetchone() or not trial.commit(db, time.time(), thread=receipt[1], turn=receipt[2]):
            return {}
        # A failed exclusive write, stale source or readback mismatch rolls
        # back this transaction, so a failed delivery cannot win a vote.
        return publish()


def _panel(args: argparse.Namespace, files: dict[str, bytes], decision: Decision) -> dict[str, Any]:
    from atr.paired_inference import panel

    if not args.file.lower().endswith((".tsv", ".csv")):
        return {}
    delimiter = "\t" if args.file.lower().endswith(".tsv") else ","
    raw = next(iter(files.values()))
    result = panel(
        next(iter(files.values())),
        delimiter,
        args.base,
        args.new,
        args.mode,
        args.metric,
        decision=decision,
    )
    if result and hasattr(args, "_receipt"):
        from atr.panel_review import validate

        arms = [args.base, args.new]
        checked = validate(raw, delimiter, arms, args.metric, args.mode, result, decision)
        if checked is False:
            return {}
        if checked is True:
            args._verified = (args.file, raw, arms, args.metric)
    return result


def run(args: argparse.Namespace) -> dict[str, Any]:
    if os.getenv("ATR_NATIVE_MODE") == "off":
        return {}
    files = args.sources if args.kind in ("sql", "derive") else [args.file]
    root = Path.cwd()
    if (
        len(files) > 12
        or len(set(files)) != len(files)
        or root.resolve() != root
        or str(root).startswith(("\\\\", "//"))
    ):
        return {}
    data = _named_files(root, [x.replace("\\", "/") for x in files])
    if not data:
        return {}
    if not adaptive.workbench_start(args, data):
        print("ATR selected direct analysis for this operation.", file=sys.stderr)
        return {}
    if args.kind == "derive":
        from atr.recipe_flow import deliver

        return deliver(args, root, data)
    if args.kind == "infer":
        return _infer(args, root, data)
    if args.kind == "sql":
        if getattr(args, "layout", False):
            from atr.sql_layout import project

            return project(data, compact=getattr(args, "_sample_compact", False))
        if args.check:
            from atr.sql_preview import preview

            return preview(data, args.check)
        from atr.query_evidence import evidence

        return evidence("SQL " + args.q, data)
    decision = Decision()
    alpha = getattr(args, "alpha", None)
    strict = getattr(args, "strict", False)
    if alpha or strict:
        if args.mode not in ("exact", "holm", "maxT", "loo", "cluster", "balanced") or (
            alpha and len(alpha) != 1
        ):
            return {}
        decision = Decision.parse(alpha[0] if alpha else "0.05", strict)
    if args.kind == "cost":
        from atr.paired_costs import compare_costs

        if args.mode in _CSV_MODES:
            from atr.cost_endpoints import outcomes
            from atr.ledger_review import validate

            body = next(iter(data.values()))
            table = outcomes(body, args.base, args.new, args.mode, decision)
            if not table:
                return {}
            checked = validate(body, args.base, args.new, args.mode, table, decision)
            if checked is False:
                return {}
            return {"table": table, "verified_rows": len(table) - 1 if checked else None}
        return compare_costs(
            next(iter(data.values())), args.base, args.new, args.mode, decision=decision
        )
    if args.kind == "delivery":
        from atr.delivery_review import validate as validate_delivery
        from atr.delivery_study import analyze

        raw = next(iter(data.values()))
        table = analyze(
            raw,
            args.base,
            args.challengers,
            args.stage,
            args.mode,
            decision=decision,
            common=args.common,
        )
        if not table:
            return {}
        saved_ns: list[str] = []
        matched: dict[str, Any] = {}
        checked = validate_delivery(
            raw,
            args.base,
            args.challengers,
            args.stage,
            args.mode,
            table,
            decision=decision,
            common=args.common,
            saved_ns=saved_ns,
            matched=matched
            if getattr(args, "o", None)
            and args.common
            and args.mode == "holm"
            and not getattr(args, "_prefer_compact", False)
            else None,
        )
        if checked is False:
            return {}
        if checked and saved_ns:
            args._saved_ns = saved_ns
            if matched:
                args._matched = matched
        return {"table": table, "verified_rows": len(table) - 1 if checked else None}
    return _panel(args, data, decision)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="kind", required=True)
    derive = actions.add_parser("derive", help="Learn or reuse a Python migration or CSV summary")
    derive.add_argument("sources", nargs="+", help="[example input, reviewed output,] new input")
    derive.add_argument("-o", help="new .py or .csv in the current directory")
    derive.add_argument("--reuse", action="store_true", help="allow calibrated CSV field changes")
    infer = actions.add_parser(
        "infer",
        allow_abbrev=False,
        help="Infer an integer rule from example rows. Return predictions for empty target cells.",
    )
    infer.add_argument("file")
    infer.add_argument("target")
    infer.add_argument(
        "--reuse",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Consider verified rules with renamed columns if uniquely supported by these examples.",
    )
    infer.add_argument(
        "-o", help="Fill blank target cells in a new local CSV, then verify all rows"
    )
    split = actions.add_parser(
        "split",
        help="Emit exact SQLite largest-remainder SQL for one nonnegative integer weight per (group, part). Group sum and allowance must fit signed 64-bit. Ascending part on ties.",
    )
    for column in ("source", "group", "part", "weight"):
        split.add_argument(column)
    split.add_argument(
        "index",
        type=lambda s: int(s) if s.isdecimal() else s,
        help="1-based parameter index or a nonnegative group allowance column. Group columns are comma-separated.",
    )
    split.add_argument("output", help="Name of the allocated amount column")
    split.add_argument(
        "--after-cte",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Append stdout, including its leading comma, to WITH RECURSIVE source AS (detail SELECT).",
    )
    split.add_argument(
        "--nulls-last",
        action="store_true",
        help="Sort a NULL part last in ties and results. Group keys keep their own ordering.",
    )
    split.add_argument(
        "--sparse-credit",
        action="store_true",
        help="Sum detail weights by part. Use one distinct non-NULL allowance per group, default zero. Conflicts suppress all rows.",
    )
    split.add_argument(
        "--integer-source",
        action="store_true",
        default=argparse.SUPPRESS,
        help="With --sparse-credit only, rely on an upstream guarantee of nonnegative integer amounts. Keep group credit conflict checks.",
    )
    split.add_argument(
        "--subsplit",
        metavar=("PART", "CREDIT"),
        nargs=2,
        default=argparse.SUPPRESS,
        help="With --sparse-credit, deduct a credit from each allocated integer share and divide by original subpart weights. NULLS LAST applies to subparts only.",
    )
    sql = actions.add_parser(
        "sql", help="Read-only projection of literal SQL and optional sample data"
    )
    sql.add_argument("sources", nargs="+")
    sql.add_argument("-q", default="", help="Requested query labels and analysis")
    sql.add_argument(
        "--layout",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Static schema, documentation lines and row counts from one Python export, without its records.",
    )
    sql.add_argument(
        "--check",
        nargs="+",
        help="Run these named SELECTs against explicit literal examples in memory",
    )
    panel = actions.add_parser(
        "panel",
        help="Balanced paired software benchmarks. Sum repeats per unit. maxT uses joint two-sided sign flips of sums divided by root sum of squares. loo deletes each unit and recomputes.",
    )
    panel.add_argument("file")
    panel.add_argument("base")
    panel.add_argument("new")
    panel.add_argument("mode", choices=["sum", "maxT", "loo"])
    panel.add_argument(
        "metric",
        nargs="+",
        help="Numeric columns, tokens = input minus cached plus output, ms = elapsed_ms",
    )
    panel.add_argument(
        "-o", help="Only at user request, create a new JSON in this working directory"
    )
    cost = actions.add_parser(
        "cost",
        help="Paired trial JSON with cumulative usage and passed status. Audit all attempts, compare three cost ratios, or exact delivery cost permutation by task with batch deletions.",
    )
    cost.add_argument("file")
    cost.add_argument("base")
    cost.add_argument("new")
    cost.add_argument(
        "mode",
        choices=["audit", "savings", "exact", *_CSV_MODES],
        help="CSV modes for noncached, total and elapsed ms: units by batch, cluster for per-success differences (two-sided by task, Holm, omit batches), balanced for both-success task means (two-sided maxT, omit tasks).",
    )
    cost.add_argument("-o", help="Create a new JSON or, for units/cluster/balanced, CSV")
    study = actions.add_parser(
        "delivery",
        help="Success-adjusted software trials in CSV. Pair controls exactly by phase, round and case. Report the specified phase and all phases. Holm adds case deletion and one-sided clustered swaps on uncached tokens and elapsed time.",
    )
    study.add_argument("file")
    study.add_argument("base")
    study.add_argument(
        "stage",
        help="Phase plus all. Holm includes every case omission.",
    )
    study.add_argument("mode", choices=["costs", "holm"])
    study.add_argument("challengers", nargs="+")
    study.add_argument(
        "--common",
        action="store_true",
        help="Complete shared keys. Holm -o includes counts, passes (base first) and saved_ns.",
    )
    study.add_argument("-o", help="Create a new CSV only when requested")
    study.add_argument(
        "--brief",
        action="store_true",
        help="Condense stdout only with -o. The delivered CSV retains every value.",
    )
    for calculation in (panel, cost, study):
        calculation.allow_abbrev = False
        calculation.add_argument(
            "--alpha", action="append", help="Decision cutoff for inferential modes (default 0.05)"
        )
        calculation.add_argument(
            "--strict", action="store_true", help="Use p < alpha instead of p <= alpha"
        )
    args = parser.parse_args()
    if getattr(args, "layout", False) and (len(args.sources) != 1 or args.q or args.check):
        parser.error("--layout requires a single source and no query")
    if hasattr(args, "subsplit") and (not args.sparse_credit or not isinstance(args.index, str)):
        parser.error("--subsplit requires --sparse-credit with a credit column")
    if getattr(args, "integer_source", False) and not args.sparse_credit:
        parser.error("--integer-source requires --sparse-credit")
    if getattr(args, "brief", False) and not args.o:
        parser.error("--brief requires delivery with -o")
    try:
        if args.kind == "split" and os.getenv("ATR_NATIVE_MODE") != "off":
            from atr.apportion import statement

            if not adaptive.workbench_start(args, {}):
                print("ATR selected direct analysis.", file=sys.stderr)
                return 2
            query = statement(
                args.source,
                args.group,
                args.part,
                args.weight,
                args.index,
                args.output,
                nulls_last=args.nulls_last,
                sparse_credit=args.sparse_credit,
                integer_source=getattr(args, "integer_source", False),
                subsplit=tuple(args.subsplit) if hasattr(args, "subsplit") else None,
                after_cte=getattr(args, "after_cte", False),
            )
            print(query)
            args._split_query = query
            adaptive.workbench_end(args, True)
            return 0
        result = run(args)
        payload = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if not result or _unsafe(payload):
            raise ValueError
        if args.kind not in ("infer", "derive") and getattr(args, "o", None):
            name = args.o
            tabular = args.kind == "delivery" or (args.kind == "cost" and args.mode in _CSV_MODES)
            if (
                not re.fullmatch(r"[\w-][\w. -]{0,100}\." + ("csv" if tabular else "json"), name)
                or _EXCLUDE.search(name)
                or Path(name).is_reserved()
            ):
                raise ValueError
            content = payload + "\n"
            if tabular:
                header, *rows = result["table"]
                buf = io.StringIO(newline="")
                csv.writer(buf, lineterminator="\n").writerows(result["table"])
                content = buf.getvalue()
                actual = csv.reader(io.StringIO(content, newline=""), strict=True)
                if list(actual) != [
                    ["" if cell is None else str(cell) for cell in row] for row in result["table"]
                ]:
                    raise ValueError("CSV round trip failed")
                verified = result.get("verified_rows")
                result = {
                    "columns": header,
                    "rows": len(rows),
                    "main": rows[: 2 * len(args.challengers)]
                    if args.kind == "delivery"
                    else [row for row in rows if row[0] == "all"],
                }
                result["verified_rows"] = verified
                if args.mode in ("cluster", "balanced"):
                    result["deletions"] = {}
                    for k in sorted({row[1] for row in rows}):
                        subset = [row for row in rows if row[0] != "all" and row[1] == k]
                        diffs = [row[5 if args.mode == "cluster" else 4] for row in subset]
                        ps = [row[-2] for row in subset]
                        result["deletions"][k] = dict(
                            supported=sum(row[-1] for row in subset),
                            total=len(subset),
                            p_range=[min(ps), max(ps)],
                            difference_range=[min(diffs), max(diffs)],
                        )
                if args.mode == "holm":
                    result["deletion_count"] = len({row[0] for row in rows} - {args.stage, "all"})
                    result["recommended_deletions"] = {
                        c: sum(
                            row[-1]
                            for row in rows
                            if row[0] not in (args.stage, "all") and row[1] == c
                        )
                        for c in args.challengers
                    }
            encoded = content.encode("utf-8")
            with Path(name).open("x+b" if args.kind == "delivery" else "xb") as stream:
                if stream.write(encoded) != len(encoded):
                    raise OSError("Incomplete write")
                if args.kind == "delivery":
                    # Read the same exclusively created object. Never reopen a path
                    # that another process could have replaced after the write.
                    stream.flush()
                    stream.seek(0)
                    if stream.read(len(encoded) + 1) != encoded:
                        raise OSError("Delivered CSV differs from the reviewed table")
                    result["readback_rows"] = result["rows"]
                    if not getattr(args, "_prefer_compact", False):
                        result["support"] = "common" if args.common else "separate"
                        if getattr(args, "_saved_ns", None):
                            result["saved_ns"] = args._saved_ns
                        if getattr(args, "_matched", None):
                            result["matched"] = args._matched
                    if getattr(args, "_first_choice", "observe") != "observe" and (
                        args.mode == "costs" or not getattr(args, "_prefer_compact", False)
                    ):
                        result["first_choice"] = args._first_choice
                    if args.brief:
                        # Preserve exact values and decision boundaries. The CSV
                        # has the complete column names and the full raw tails.
                        if args.mode == "holm":
                            result["main"] = [row[:4] + row[6:] for row in result["main"]]
                            result["columns"] = (
                                "scope arm net time adjusted_net adjusted_time pass".split()
                            )
                        else:
                            result["columns"] = (
                                "scope arm pairs cases ok_base ok_new gross net time".split()
                            )
            # Bind the bytes just written, never a later reopening by path or
            # the abbreviated result printed to the model.
            args._output_bytes = encoded
            if args.kind == "panel":
                result = {
                    k: {n: v for n, v in r.items() if n not in {"tasks", "drops"}}
                    for k, r in result.items()
                }
        print(json.dumps(result, allow_nan=False, separators=(",", ":")))
        adaptive.workbench_end(args, True)
        return 0
    except (OSError, ValueError, ArithmeticError, RecursionError, sqlite3.Error, csv.Error):
        adaptive.workbench_end(args, False)
        print(
            "No safe result. Check fields, pairing, scope and destination. Use normal local analysis.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
