"""Compare client migration results against host-owned quality and cost criteria."""

from __future__ import annotations

import math
from collections.abc import Sequence
from decimal import ROUND_CEILING, Decimal

from atr.models import Json

FAMILIES = ("single", "multi", "near")
CLIENTS = ("codex", "claude")


def _amount(value: object) -> Decimal | None:
    if type(value) in {int, float}:
        amount = Decimal(str(value))
        if amount.is_finite() and amount >= 0:
            return amount
    return None


def _estimate(usage: Json | None, rates: tuple[Decimal, Decimal, Decimal, Decimal],
              input_limit: int) -> Decimal | None:
    keys = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
    if not usage or any(type(usage.get(key)) is not int or usage[key] < 0 for key in keys):
        return None
    incoming, cached, written, outgoing = (usage[key] for key in keys)
    if cached + written > incoming or incoming > input_limit:
        return None
    counts = (incoming - cached - written, cached, written, outgoing)
    return sum((count * rate for count, rate in zip(counts, rates, strict=True)), Decimal(0)) / 1_000_000


def price_migration(pairs: dict[str, Json], *, input_rate: float, cached_rate: float,
                    write_rate: float, output_rate: float, setup_usd: float | None = None,
                    input_limit: int = 272_000) -> Json:
    """Price a validated pair from metered usage or separate confirmed receipts."""
    rates = tuple(Decimal(str(value)) for value in (input_rate, cached_rate, write_rate, output_rate))
    setup = _amount(setup_usd)
    if any(not rate.is_finite() or rate < 0 for rate in rates) or input_limit <= 0 or (
            setup_usd is not None and setup is None):
        raise ValueError("prices and setup costs require finite nonnegative rates")
    rate_card = (rates[0], rates[1], rates[2], rates[3])
    result: Json = {}
    for family, pair in pairs.items():
        before, after = pair.get("baseline", {}), pair.get("atr", {})
        equivalent = before.get("passed") is True and after.get("passed") is True
        computed_before = _estimate(before.get("usage"), rate_card, input_limit)
        computed_after = _estimate(after.get("usage"), rate_card, input_limit)
        billed_before, billed_after = (_amount(before.get("confirmed_usd")),
                                       _amount(after.get("confirmed_usd")))
        estimated = (computed_before - computed_after
                     if equivalent and computed_before is not None and computed_after is not None else None)
        confirmed = (billed_before - billed_after
                     if equivalent and billed_before is not None and billed_after is not None else None)
        break_even = (int((setup / confirmed).to_integral_value(rounding=ROUND_CEILING))
                      if setup is not None and confirmed is not None and confirmed > 0 else None)
        result[family] = {
            "equivalent": equivalent,
            "estimated_baseline_usd": float(computed_before) if computed_before is not None else None,
            "estimated_atr_usd": float(computed_after) if computed_after is not None else None,
            "estimated_net_usd": float(estimated) if estimated is not None else None,
            "confirmed_net_usd": float(confirmed) if confirmed is not None else None,
            "break_even_reuses": break_even,
            "confirmed_break_even_possible": confirmed > 0 if confirmed is not None else None,
        }
    return result


def migration_gate(evidence: dict[str, Json], *, clients: Sequence[str] = CLIENTS) -> Json:
    if not clients or len(set(clients)) != len(clients) or not set(clients) <= set(CLIENTS):
        raise ValueError("select distinct supported clients for migration")
    report: Json = {}
    for family in FAMILIES:
        reasons = []
        for client in clients:
            data = evidence.get(client, {})
            if data.get("cases", {}).get(family) is not True:
                reasons.append(f"{client}:quality")
            if data.get("misfires") != 0:
                reasons.append(f"{client}:routing")
            saving = data.get("net_usd", {}).get(family)
            if type(saving) not in {int, float} or not math.isfinite(saving) or saving <= 0:
                reasons.append(f"{client}:net_cost")
            if data.get("unauthorized_effects") != 0:
                reasons.append(f"{client}:authority")
        report[family] = {"status": "hold" if reasons else "eligible", "reasons": reasons}
    return report
