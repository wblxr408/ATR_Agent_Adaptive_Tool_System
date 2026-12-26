"""Local ATR microbenchmarks. JSON on stdout, Markdown on stderr."""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from atr.control.cache import ValidatedCache
from atr.control.registry import Registry
from atr.models import Settings, canonical, utcnow
from atr.native_tools import builtins
from atr.policy import Policy
from atr.runtime.native import NativeSandbox
from atr.runtime.sandbox import SandboxSpec
from atr.storage import Redactor, Store

CSV = {"operation": "parse", "text": "id,score\n01,39\n02,41\n"}
ROWS = [{"id": "01", "score": "39"}, {"id": "02", "score": "41"}]
SELECT = {"operation": "select", "value": ROWS, "path": [1, "score"]}
TEXT = {"operation": "unique_lines", "text": "alpha\nbeta\nalpha"}
INPUTS = {"native.csv": CSV, "native.json": SELECT, "native.text": TEXT}
EXPECTED = {name: {"tool": name, "value": value}
            for name, value in zip(INPUTS, (ROWS, "41", ["alpha", "beta"]), strict=True)}
EXPECTED["native.csv-json"] = {"parse": EXPECTED["native.csv"], "select": EXPECTED["native.json"]}


def benchmark(home: Path, iterations: int, warmup: int) -> dict[str, Any]:
    rows = []

    def measure(workload: str, variant: str, invoke: Callable[[], Any], expected: Any,
                reset: Callable[[], None] | None = None) -> None:
        samples = []
        for index in range(warmup + iterations):
            if reset:
                reset()
            start = time.perf_counter_ns()
            value = invoke()
            elapsed = (time.perf_counter_ns() - start) / 1_000_000
            if value != expected:
                raise RuntimeError(f"{workload} {variant} returned {value!r}")
            if index >= warmup:
                samples.append(elapsed)
        samples.sort()
        rows.append({"workload": workload, "variant": variant,
                     "p50_ms": samples[math.ceil(iterations * 0.50) - 1],
                     "p95_ms": samples[math.ceil(iterations * 0.95) - 1],
                     "mean_ms": round(statistics.mean(samples), 6)})

    programs = {p.manifest.id: p for p, _, _ in builtins() if p.manifest.id in INPUTS}
    policy = Policy()
    cancel = threading.Event()

    def native(runner: NativeSandbox, name: str, data: dict[str, Any]) -> Any:
        p = programs[name]
        m = p.manifest
        spec = SandboxSpec(m.entrypoint, canonical(data).encode(), p.sandbox_files(), home,
                           m.permissions, m.runtime, policy, 65536, runner.fingerprint())
        result = runner.run(spec, cancel)
        if result.status != "succeeded":
            raise RuntimeError(f"{name}: {result.error_code}")
        return json.loads(result.stdout)

    def execute(runner: NativeSandbox, name: str) -> Any:
        if name != "native.csv-json":
            return native(runner, name, INPUTS[name])
        # Measure both script executions with a real data dependency. No service,
        # admission, artifact, ledger or session initialization cost is included.
        parsed = native(runner, "native.csv", CSV)
        selected = native(runner, "native.json", {**SELECT, "value": parsed["value"]})
        return {"parse": parsed, "select": selected}

    for variant in ("cold", "warm_pool"):
        with NativeSandbox(use_pool=variant == "warm_pool") as runner:
            for program in programs.values():
                runner.approve(program)
            for name, expected in EXPECTED.items():
                measure(name, variant, lambda n=name, r=runner: execute(r, n), expected)

    with closing(Store(home, Redactor())) as store:
        registry = Registry(store, policy, Settings(), "perf", "env", utcnow)
        with store.transaction() as db:
            for i in range(128):
                p = programs["native.csv"].model_copy(deep=True)
                p.manifest.id = f"perf.item{i:03}"
                # Force compatibility checks on 125 higher-ranked incompatible
                # records before the three good hits. All are active and reviewed.
                p.manifest.description = "benchmark " * (10 if i < 125 else 1)
                if i < 125:
                    p.manifest.input_schema["required"].append("missing")
                p.files["main.py"] += f"\n# fixture {i}\n"
                registry._insert_version(db, p, time.time(), {})
                db.execute("INSERT INTO active VALUES (?, 'v1')", (p.manifest.id,))

        def search() -> list[str]:
            return sorted(hit["id"] for hit in registry.search("benchmark", inputs=CSV))

        def reset() -> None:
            registry.cache = ValidatedCache()

        targets = [f"perf.item{i}" for i in range(125, 128)]
        measure("search_128", "cold_cache", search, targets, reset)
        measure("search_128", "warm_cache", search, targets)

        def dedup() -> tuple[bool, str]:
            response = registry.create(p, "benchmark")
            return response["created"], response["tool_id"]

        measure("dedup_128", "indexed_v5", dedup, (False, "perf.item127"))
        return {"iterations": iterations, "warmup": warmup, "results": rows,
                "cache": registry.cache.stats(), "platform": sys.platform,
                "python": sys.version.split()[0], "schema": store.db.execute(
                    "PRAGMA user_version").fetchone()[0]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=5)
    args = parser.parse_args()
    if args.iterations < 1 or args.warmup < 0:
        parser.error("iterations must be positive and warmup nonnegative")
    with tempfile.TemporaryDirectory(prefix="atr-benchmark-") as root:
        result = benchmark(Path(root), args.iterations, args.warmup)
    print(json.dumps(result, indent=2))
    print("| workload | variant | p50 ms | p95 ms | mean ms |\n"
          "|---|---|---:|---:|---:|", file=sys.stderr)
    for row in result["results"]:
        print("| {workload} | {variant} | {p50_ms:.6f} | {p95_ms:.6f} | {mean_ms:.6f} |".format(
            **row), file=sys.stderr)


if __name__ == "__main__":
    main()
