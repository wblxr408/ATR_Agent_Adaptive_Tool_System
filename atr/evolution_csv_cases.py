"""Independent fixtures for development-only CSV coverage."""

from __future__ import annotations

import csv
import io

from atr.control.authority import TrustedCase
from atr.evolution import ReplayCase
from atr.evolution_pilot import output_rule
from atr.models import Json, canonical


def development_cases(existing: set[str]) -> tuple[list[ReplayCase], Json]:
    rows = [{"name": "厦门,中国", "note": ""}, {"name": "北京", "note": 'line\n"quoted"'}]
    configurations = [
        ("quoted-empty", ["name", "note"], "utf-8", 3),
        ("header-order", ["note", "name"], "utf-8", 2),
        ("bom", ["name", "note"], "utf-8-sig", 2),
    ]
    cases = []
    duplicate = 0
    for label, fields, encoding, difficulty in configurations:
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        # The input boundary decodes bytes. Expected rows come from the source
        # objects, independently of the parser and of the workflow output.
        text = buffer.getvalue().encode(encoding).decode("utf-8-sig")
        candidate = {"full": text, "preview": text, "nonempty": text}
        signature = canonical(candidate)
        if signature in existing:
            duplicate += 1
            continue
        existing.add(signature)
        name = f"generated-{label}"
        cases.append(ReplayCase(id=name, pool="confirmation" if label == "header-order" else "development",
            source=f"csv-writer-v1:{label}:{encoding}:difficulty-{difficulty}", case=TrustedCase(
                name=name, inputs=candidate, rule=output_rule(rows))))
    return cases, {"requested": len(configurations), "generated": len(cases), "duplicates": duplicate,
                   "difficulty": {case.id: int(case.source[-1]) for case in cases},
                   "boundaries": ["quoted-delimiter", "empty-cell", "embedded-newline", "reordered-header",
                                  "utf8-bom-normalization"]}
