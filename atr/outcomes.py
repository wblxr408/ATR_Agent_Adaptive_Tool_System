"""Account for every attempt, keeping missing and repeated observations visible."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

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
        pair[arm] = row
    result: Row = {"lost": [], "gained": [], "gaps": gaps, "pairs": len(cases)}
    for key, pair in cases.items():
        if len(pair) != 2 or pair[candidate].get("controls") != pair["native"].get("controls"):
            gaps.append(key)
        elif pair["native"]["passed"] != pair[candidate]["passed"]:
            result["lost" if pair["native"]["passed"] else "gained"].append(key)
    for arm in ("native", candidate):
        full = cache = out = passed = unexpected = 0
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
            if (
                not all(
                    type(u.get(k)) is int and u[k] >= 0
                    for k in ("input_tokens", "cached_input_tokens", "output_tokens")
                )
                or u["input_tokens"] < u["cached_input_tokens"]
            ):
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
            "tokens_per_pass": (full + out) / passed if passed and not missing else None,
        }
    before, after = (result[arm]["tokens_per_pass"] for arm in ("native", candidate))
    saving = 1 - after / before if before and after is not None and not gaps else None
    result["saving"] = saving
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
