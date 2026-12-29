"""Small, deterministic field index over already eligible descriptions."""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from atr.roi_gate import GateDecision, analyze_prompt_intent

_CJK = r"\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af\U00020000-\U000323af"
_RUN = re.compile(f"[{_CJK}]+")
_WORD = re.compile(rf"[{_CJK}]+|[^\W_{_CJK}]+")
_STOP = {"please", "the", "a", "to", "and", "请", "请把", "帮我", "native"}


def normalize_query(text: str) -> str:
    return " ".join(_WORD.findall(unicodedata.normalize("NFKC", text).casefold()))


def cjk_ngrams(text: str) -> list[str]:
    return [
        run[i : i + n]
        for run in _RUN.findall(text)
        for n in (2, 3)
        for i in range(len(run) - n + 1)
    ]


def _terms(text: str) -> list[str]:
    normal = normalize_query(text)
    return [t for t in normal.split() + cjk_ngrams(normal) if t not in _STOP]


@dataclass(frozen=True)
class RetrievalDoc:
    doc_id: str
    version: str = "v1"
    aliases: Sequence[str] = ()
    operations: Sequence[str] = ()
    description: str = ""
    triggers: Sequence[str] = ()
    exclusions: Sequence[str] = ()
    positive_examples: Sequence[str] = ()
    input_kinds: Sequence[str] = ()
    output_kinds: Sequence[str] = ()


# Keep intent vocabulary independent of immutable, already approved manifests.
# The same hints can be used by the standard-library-only prompt hook. They
# confer no capability: callers must restrict to their own eligible versions.
_NATIVE_ACTIONS: dict[str, tuple[str, ...]] = {
    "native.diff": (
        "compare",
        "diff",
        "differences",
        "mismatch",
        "不一致",
        "比较",
        "对比",
        "差异",
        "对账",
    ),
    "native.pipeline": ("pipeline", "流水线", "多步", "管道"),
    "native.table": (
        "分组",
        "汇总",
        "聚合",
        "求和",
        "均值",
        "平均",
        "单元格",
        "筛选",
        "合计",
        "aggregate",
        "group",
        "sum",
        "average",
        "cell",
        "filter",
        "top",
        "row",
    ),
    "native.text": (
        "去重",
        "行排序",
        "字符统计",
        "重复行",
        "统计字数",
        "deduplicate",
        "dedup",
        "unique lines",
        "sort lines",
        "duplicate lines",
        "word count",
    ),
    "native.csv": (
        "CSV 转 JSON",
        "CSV 转成 JSON",
        "CSV 转换为 JSON",
        "CSV to JSON",
        "parse CSV",
        "write CSV",
        "解析 CSV",
        "生成 CSV",
    ),
    "native.json": ("JSON keys", "format JSON", "JSON path", "键名", "格式化 JSON"),
}


def native_intents(query: str) -> list[str]:
    """Rank operation evidence before bare format names such as CSV."""
    normal = normalize_query(query)
    selected = [
        tool
        for tool, phrases in _NATIVE_ACTIONS.items()
        if any(_phrase(p, normal) for p in phrases)
    ]
    if "native.table" not in selected and re.search(
        r"第\s*[\d一二两三四五六七八九十百千]+\s*(?:个数据)?行|末行|最后一行", normal
    ):
        selected.insert(0, "native.table")
    for name in ("csv", "json", "text"):
        if _phrase(name, normal) and "native." + name not in selected:
            selected.append("native." + name)
    return selected


@dataclass(frozen=True)
class RankedCandidate:
    doc_id: str
    version: str
    score: float
    margin: float
    exact: bool
    negative_hit: bool
    components: dict[str, float]


@dataclass(frozen=True)
class SelectiveDecision:
    decision: Literal["REUSE", "DIRECT", "DEFER"]
    selected: str | None = None
    version: str | None = None
    reason: str = ""


def _phrase(phrase: str, normalized: str) -> bool:
    part = normalize_query(phrase)
    if not part:
        return False
    if _RUN.fullmatch(part):
        return part in normalized
    return f" {part} " in f" {normalized} "


class HybridRetriever:
    def __init__(self, docs: Iterable[RetrievalDoc]) -> None:
        self.docs = list(docs)
        self.index: list[Counter[str]] = []
        df: Counter[str] = Counter()
        for doc in self.docs:
            terms: Counter[str] = Counter()
            for weight, fields in (
                (3, (doc.doc_id, *doc.aliases, *doc.operations, *doc.triggers)),
                (2, (*doc.input_kinds, *doc.output_kinds, *doc.positive_examples)),
                (1, (doc.description,)),
            ):
                for field in fields:
                    terms.update(_terms(field) * weight)
            self.index.append(terms)
            df.update(terms.keys())
        self.idf = {
            word: 1 + math.log((1 + len(self.docs)) / (1 + freq)) for word, freq in df.items()
        }

    def rank(
        self, query: str, *, limit: int | None = None, deliverable: str = ""
    ) -> list[RankedCandidate]:
        normalized = normalize_query(query)
        raw = unicodedata.normalize("NFKC", query).casefold().strip()
        requested = re.fullmatch(r"([\w.-]+)@(v\d+)", raw)
        intent = analyze_prompt_intent(query)
        words = sorted(set(_terms(query)))
        # Out-of-vocabulary tokens should not count less than rare indexed words.
        total = sum(self.idf.get(t, 1 + math.log(1 + len(self.docs))) for t in words) or 1
        results = []
        for doc, terms in zip(self.docs, self.index, strict=True):
            identifier = doc.doc_id.casefold()
            pinned = raw == f"{identifier}@{doc.version.casefold()}"
            if requested and not pinned:
                continue
            identity = pinned or raw == identifier
            exact = identity or any(raw == alias.casefold() for alias in doc.aliases)
            hits = [word for word in words if word in terms]
            if not hits and not exact:
                continue
            negative = (
                intent.negated
                or intent.conceptual
                or any(_phrase(x, normalized) for x in doc.exclusions)
            )
            # Saturating field-weighted TF-IDF, normalized against query evidence.
            lexical = sum(self.idf[t] * terms[t] / (terms[t] + 0.15) for t in hits) / total
            action = any(_phrase(x, normalized) for x in (*doc.operations, *doc.triggers))
            example = any(_phrase(x, normalized) for x in doc.positive_examples)
            output = any(
                _phrase(x, normalize_query(deliverable) if deliverable else normalized)
                for x in doc.output_kinds
            )
            mismatch = bool(deliverable and doc.output_kinds and not output)
            components = {
                "tfidf": 0.65 * lexical,
                "action": 0.2 * action,
                "deliverable": 0.15 * output,
                "example": 0.15 * example,
                "negative": -0.6 * mismatch,
            }
            score = min(0.98, max(0.0, sum(components.values())))
            if exact:
                score = 1.0 if identity else 0.99
            if negative:
                score = 0.0
            results.append(
                RankedCandidate(doc.doc_id, doc.version, score, 0, exact, negative, components)
            )
        results.sort(key=lambda r: (-r.score, r.doc_id, r.version))
        return [
            replace(r, margin=r.score - (results[i + 1].score if i + 1 < len(results) else 0))
            for i, r in enumerate(results[:limit])
        ]

    search = rank


def select_candidate(
    ranked: Sequence[RankedCandidate],
    *,
    min_score: float = 0.55,
    min_margin: float = 0.15,
    roi: GateDecision | None = None,
) -> SelectiveDecision:
    if roi and not roi.allow_atr:
        return SelectiveDecision(
            "DEFER" if roi.decision == "DEFER" else "DIRECT", reason=roi.reason
        )
    if not ranked or ranked[0].negative_hit:
        return SelectiveDecision("DIRECT", reason="no eligible match")
    first = ranked[0]
    if (
        first.score < min_score
        or (first.margin < min_margin and not first.exact)
        or (first.exact and first.margin == 0)
    ):
        return SelectiveDecision("DEFER", reason="weak or ambiguous evidence")
    return SelectiveDecision("REUSE", first.doc_id, first.version, "compatible match")
