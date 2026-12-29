"""Decision contract shared by prompt evidence and explicit local calculations."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction

_LEVEL = r"(?:[0-9]{1,3}(?:\.[0-9]{1,24})?|\.[0-9]{1,24})(?:[eE][+-]?[0-9]{1,2})?(?:\s*%)?"
_ALPHA = (
    r"(?:\balpha\b|α|显著性?(?:判断)?(?:水平|阈值|标准|门槛)|"
    r"\bsignificance (?:level|threshold)\b)"
)
_P = r"(?:\bp(?:[-_ ]?value)?\b|adjusted[-_ ]?p\b)(?:\s*值)?"
_COMPARE = r"(?:<=|≤|<|不大于|不高于|不超过|小于等于|小于|低于|至多|at most|less than)"
_CHOICE = re.compile(
    rf"(?:{_ALPHA}\s*(?:设为|设定为|设置为|取|用|为|是|of|is|=|:)?|"
    rf"{_P}\s*(?:须|必须|应当|应|must be)?\s*(?P<op>{_COMPARE}))\s*(?P<number>{_LEVEL})"
    r"(?![a-z0-9%]|\.[0-9]|\s*(?:[+*/÷×−-]|(?:或|和|or|and|、|,)\s*[0-9.]))",
    re.I | re.ASCII,
)
_UNBOUND = re.compile(
    rf"α|显著性?(?:判断)?(?:水平|阈值|标准|门槛)|\bsignificance (?:level|threshold)\b|"
    rf"\balpha\b\s*(?:=|:|[0-9]|\.|[<>]|为|设|取|用|is\b)|"
    rf"{_P}\s*(?:{_COMPARE}|[>=≥]|大于|超过|高于|阈值)|"
    r"(?:[0-9.]|%)\s*(?:[<>]=?|≤|≥)\s*p\b",
    re.I | re.ASCII,
)


@dataclass(frozen=True)
class Decision:
    """Compare exact tails before rounding. Decimal text retains the requested cutoff."""

    alpha: Decimal = Decimal("0.05")
    strict: bool = False

    def __post_init__(self) -> None:
        if not self.alpha.is_finite() or not 0 < self.alpha < 1:
            raise ValueError("alpha must be between zero and one")

    @classmethod
    def parse(cls, text: str, strict: bool = False) -> Decision:
        if not re.fullmatch(_LEVEL, text):
            raise ValueError("unsupported alpha")
        with localcontext() as ctx:
            ctx.prec = 40
            value = Decimal(text.rstrip("%")) / (100 if text.endswith("%") else 1)
            return cls(value.normalize(), strict)

    def accepts(self, p: Fraction | float) -> bool:
        limit = Fraction(self.alpha)
        return p < limit if self.strict else p <= limit

    def record(self) -> dict[str, str]:
        return {"alpha": format(self.alpha, "f"), "operator": "<" if self.strict else "<="}


DEFAULT_DECISION = Decision()


def bind_decision(text: str) -> tuple[Decision | None, str]:
    """Extract one fully bound threshold or let the host handle an ambiguous request."""
    levels: set[Decimal] = set()
    comparisons: set[bool] = set()

    def take(match: re.Match[str]) -> str:
        levels.add(Decision.parse(match["number"]).alpha)
        if match["op"]:
            comparisons.add(match["op"].lower() in {"<", "小于", "低于", "less than"})
        return " "

    other = _CHOICE.sub(take, text)
    if len(levels) > 1 or len(comparisons) > 1 or _UNBOUND.search(other):
        raise ValueError("unsupported or conflicting threshold")
    if not levels:
        return None, other
    return Decision(levels.pop(), True in comparisons), other
