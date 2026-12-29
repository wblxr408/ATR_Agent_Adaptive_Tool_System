"""Fixed, synthetic out-of-sample challenges, separate from native desktop billing.

The parent experiment gives synthesis only the first `train` observations. The
remaining inputs stress scale or sign changes. Reference labels come from these
domain equations, never from a generated program or its validation interpreter.
"""

from __future__ import annotations

from collections.abc import Callable
from random import Random
from typing import Any

Row = tuple[int, ...]


def cases() -> list[dict[str, Any]]:
    """Return independent copies. Do not use the tail for selection or rejection."""
    tasks: list[dict[str, Any]] = []

    def challenge(
        name: str,
        seed: int,
        source: Callable[[Random, int], Row],
        reference: Callable[..., int],
        *,
        train: int = 24,
        probes: tuple[Row, ...] = (),
        expect: str = "solve",
    ) -> None:
        fit, blind = Random(seed), Random(10000 + seed)
        rows = [source(fit, 100) for _ in range(train)]
        rows.extend(probes)
        rows.extend(source(blind, 10000) for _ in range(32 - len(probes)))
        tasks.append(
            dict(
                id=name,
                rows=rows,
                labels=[reference(*row) for row in rows],
                train=train,
                expect=expect,
            )
        )

    # Development and operations. Signed tariffs allow cash charges and credits.
    challenge(
        "dev.replica_delta",
        17,
        lambda r, n: (r.randrange(n), r.randrange(n), r.randrange(1, 20)),
        lambda deployed, previous, per_replica: (deployed - previous) * per_replica,
        probes=((2**65, 1, 2**47), (4, 4, 7), (0, 2**60, 17)),
    )
    challenge(
        "dev.billable_overage",
        22,
        lambda r, n: (r.randrange(n), r.randrange(n), r.randint(-99, 99)),
        lambda usage, allowance, price: max(0, usage - allowance) * price,
        probes=((12, 12, 99), (0, 10, 1000), (2**62, 2, 273)),
    )
    challenge(
        "dev.read_write_volume",
        38,
        lambda r, n: (r.randrange(n), r.randrange(n), r.randrange(1, n), r.randrange(1, n)),
        lambda reads, writes, read_size, write_size: reads * read_size + writes * write_size,
        probes=((2**60, 0, 768, 4096), (0, 0, 4096, 256)),
    )
    challenge(
        "dev.pooled_throughput",
        41,
        lambda r, n: (r.randrange(n), r.randrange(n), r.randint(1, 23)),
        lambda http, queue, seconds: (http + queue) // seconds,
        probes=((2**82, 3, 7), (0, 1, 2), (19, 3, 11)),
    )
    challenge(
        "dev.signed_retry_budget",
        65,
        lambda r, n: (r.randrange(n), r.randrange(n), r.randrange(-n // 10, n // 3)),
        lambda requests, served, cap: min(cap, max(0, requests - served)),
        probes=((25, 20, 5), (0, 100, 87), (8675309, 9, 0)),
    )
    challenge(
        "dev.burst_cost",
        88,
        lambda r, n: (r.randrange(n), r.randrange(n), r.randint(1, n)),
        lambda data, price, reservation: data * price + reservation,
        probes=((0, 1, 17), (2**61, 2**59, 1)),
    )
    # Scientific calibration. Negative and large holdouts reveal truncation
    # toward zero and lossy floating-point shortcuts.
    challenge(
        "science.dark_corrected_gain",
        101,
        lambda r, n: (r.randint(-n, n), r.randrange(n), r.randint(1, 20), r.randint(1, 23)),
        lambda signal, dark, gain, exposure: ((signal - dark) * gain) // exposure,
        probes=((-1, 0, 2, 5), (2**60, 3, 2**51, 9), (21, 21, 15, 4)),
    )
    challenge(
        "science.signed_response",
        115,
        lambda r, n: (r.randint(-n, n), r.choice((-1, 1)) * r.randint(1, 11)),
        lambda observed, slope: observed // slope,
        probes=((37, -9), (-19, -7), (-(2**118), 9), (0, -1)),
    )
    # The safety floor takes precedence even when it exceeds the sensor ceiling.
    challenge(
        "science.threshold_priority",
        130,
        lambda r, n: (r.randint(-n, n), r.randint(-n, n), r.randint(-n, n)),
        lambda value, lower, upper: max(lower, min(value, upper)),
        probes=((1, 1, 1), (2**81, -2, 2**80), (-(2**73), -(2**71), 7)),
    )
    challenge(
        "science.centroid",
        149,
        lambda r, n: (r.randint(-n, n), r.randint(-n, n)),
        lambda first, last: (first + last) // 2,
        probes=((-(2**75), 1), (0, -1), (2**115, -(2**115))),
    )
    challenge(
        "science.normalized_shift",
        174,
        lambda r, n: (r.randint(-n, n), r.randint(1, n)),
        lambda delta, baseline: (100 * delta) // baseline,
        probes=((-1, 3), (2**86, 513), (0, 12)),
    )
    challenge(
        "science.rectified_peak",
        208,
        lambda r, n: (r.randint(-n, n), r.randint(-n, n), r.randint(-n, n)),
        lambda left, right, bias: max(left, right) - bias,
        probes=((-11, -11, 7), (2**100, 2**111, 2**102)),
    )

    # No safe choice. Two sensor channels track one another during calibration
    # and then diverge. The visible labels cannot tell which channel was used.
    calibration = [(k, k) for k in range(1, 25)]
    later = [(k, 2 * k + 7) for k in range(25, 57)]
    for name, offset in (("sensor_alias", 0), ("calibration_alias", 1)):
        tasks.append(
            dict(
                id="ambiguous." + name,
                rows=calibration + later,
                labels=[a + offset for a, _ in calibration + later],
                train=len(calibration),
                expect="abstain",
            )
        )
    challenge(
        "ambiguous.insufficient_support",
        231,
        lambda r, n: (r.randrange(n), r.randrange(n)),
        lambda gross, refunds: gross - refunds,
        train=4,
        expect="abstain",
    )
    challenge(
        "ambiguous.inconsistent_labels",
        254,
        lambda r, n: (r.randrange(n), r.randrange(n)),
        lambda eligible, limit: min(eligible, limit),
        expect="abstain",
    )
    inconsistent = tasks[-1]
    inconsistent["rows"][9] = inconsistent["rows"][0]
    inconsistent["labels"][9] = inconsistent["labels"][0] + 1
    return tasks
