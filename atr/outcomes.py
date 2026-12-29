"""Account for every attempt, keeping missing and repeated observations visible."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

from atr.delivery_metrics import (
    diagnostics_pass,
    diagnostics_valid,
    effective_cost,
    noncached,
    savings,
)

Row = dict[str, Any]


def summarize(rows: list[Row], candidate: str = "auto") -> Row:
    if candidate not in {"auto", "present", "forced", "mcp", "local", "legacy"}:
        raise ValueError("unknown comparison arm")
    cases: dict[str, dict[str, Row]] = {}
    gaps: list[str] = []
    for row in rows:
        key, arm = row["case"], row["arm"]
        if arm not in {"native", candidate}:
            continue
        pair = cases.setdefault(key, {})
        if arm in pair:
            gaps.append(f"{key}/{arm}:duplicate")
        if not diagnostics_valid(row) or type(row.get("passed")) is not bool:
            gaps.append(f"{key}/{arm}:grade")
        pair[arm] = dict(row, passed=row.get("passed") is True and diagnostics_pass(row))
    result: Row = {"lost": [], "gained": [], "gaps": gaps, "pairs": len(cases)}
    for key, pair in cases.items():
        if len(pair) != 2 or pair[candidate].get("controls") != pair["native"].get("controls"):
            gaps.append(key)
        elif not all(diagnostics_valid(side) for side in pair.values()) or (
            pair["native"].get("diagnostics", {}).keys()
            != pair[candidate].get("diagnostics", {}).keys()
        ):
            gaps.append(f"{key}:diagnostics")
        elif pair["native"]["passed"] != pair[candidate]["passed"]:
            result["lost" if pair["native"]["passed"] else "gained"].append(key)
    for arm in ("native", candidate):
        full = cache = out = passed = unexpected = net = 0
        times = []
        missing = False
        for key, pair in cases.items():
            if arm not in pair:
                missing = True
                continue
            obs = pair[arm]
            u = obs.get("usage") or {}
            times.append(obs["elapsed_ms"])
            passed += int(obs["passed"] is True)
            unexpected += obs.get("unexpected", 0)
            try:
                net += noncached(u)
            except ValueError:
                gaps.append(f"{key}/{arm}:usage")
                missing = True
                continue
            full += u["input_tokens"]
            cache += u["cached_input_tokens"]
            out += u["output_tokens"]
        result[arm] = {
            "passed": passed,
            "unexpected": unexpected,
            "input": full,
            "cache": cache,
            "uncached_input": full - cache,
            "output": out,
            "p95_ms": sorted(times)[math.ceil(0.95 * len(times)) - 1] if times else None,
            "uncached_total": net if not missing else None,
            "tokens_per_pass": effective_cost(None if missing else net, passed),
            "gross_tokens_per_pass": effective_cost(None if missing else full + out, passed),
        }
    for key, metric in (("saving", "tokens_per_pass"), ("gross_saving", "gross_tokens_per_pass")):
        result[key] = None if gaps else savings(result["native"][metric], result[candidate][metric])
    saving = result["saving"]
    result["verdict"] = (
        "incomplete"
        if gaps or saving is None
        else "sample_improved"
        if saving >= 0.30
        and not result["lost"]
        and not result[candidate]["unexpected"]
        and result[candidate]["p95_ms"] <= result["native"]["p95_ms"]
        else "hold"
    )
    return result


def main() -> None:
    print(
        json.dumps(
            summarize(
                json.loads(Path(sys.argv[1]).read_text(encoding="utf8")),
                sys.argv[2] if len(sys.argv) > 2 else "auto",
            )
        )
    )


if __name__ == "__main__":
    main()
