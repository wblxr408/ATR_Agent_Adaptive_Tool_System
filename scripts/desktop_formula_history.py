"""Reconstruct masked examples from existing public desktop records.

Only complete desktop reports are used. No raw conversations or private paths
are required. Each record points to one turn in an immutable prior report.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_SOURCES = (
    "main",
    "reverse",
    "preview",
    "challenge",
    "bounded",
    "ledger-f",
    "ledger-g",
    "ledger-h",
    "ledger-i",
    "ledger-j",
    "ledger-k",
)
_FIELDS = {
    "incoming": "input_tokens",
    "cached": "cached_input_tokens",
    "generated": "output_tokens",
}
_STAGES = ("first", "second", "transfer")


def _observations() -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    observations = []
    for suffix in _SOURCES:
        path = f"docs/desktop-start-{suffix}.json"
        original = json.loads((Path(__file__).resolve().parents[1] / path).read_bytes())
        for arm in ("off", "auto"):
            for index, row in enumerate(original["rows"][arm]):
                name, trial = row["name"], row["trial"]
                if not row["meter"]["complete"] or not name.endswith(("_dev", "_sci")):
                    raise ValueError("Unexpected trial in the frozen set")
                stage = (
                    "transfer" if name.endswith("_sci") else "first" if trial <= 10 else "second"
                )
                for t in row["meter"]["turns"]:
                    proof = dict(
                        file=path, arm=arm, row=index, task=name, trial=trial, turn=t["turn"]
                    )
                    observations.append((stage, t, proof))
    return observations


def cases() -> list[dict[str, Any]]:
    """Use two development cohorts for synthesis and four labelled science turns for reuse."""
    observations = _observations()
    result = []
    for family, usage, label, target in (
        ("inbound", "usage", "uncached_input", "uncached"),
        ("delegated", "agent_usage", "agent_noncached", "charged"),
    ):
        canonical = list(_FIELDS) if family == "delegated" else ["incoming", "cached"]
        seen: dict[tuple[int, ...], int] = {}
        for index, stage in enumerate(_STAGES):
            # The three phases are a domain split, not a chronological forecast.
            # Rotate the schema while deduplicating in the original column order.
            fields = canonical[index:] + canonical[:index]
            task: dict[str, Any] = dict(
                id=f"{family}.{stage}",
                family=family,
                stage=stage,
                target=target,
                fields=fields,
                train=4 if stage == "transfer" else 16,
                rows=[],
                labels=[],
                sources=[],
                duplicates=[],
            )
            for part, turn, proof in observations:
                if stage != part:
                    continue
                record = tuple(turn[usage][_FIELDS[k]] for k in canonical)
                if record in seen:
                    if seen[record] != turn[label]:
                        raise ValueError("Conflicting frozen observations")
                    task["duplicates"].append(proof)
                    continue
                seen[record] = turn[label]
                task["rows"].append(record[index:] + record[:index])
                task["labels"].append(turn[label])
                task["sources"].append(proof)
            result.append(task)
    return result
