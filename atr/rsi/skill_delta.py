"""Local, evidence-bound edits. Catalog approval is always external to this module."""

from __future__ import annotations

import re
from collections.abc import Callable

from pydantic import PrivateAttr

from atr.errors import ATRError
from atr.rsi.contracts import SkillDeltaPatch, SkillPatchOp
from atr.skills import Catalog, Skill


class _Draft(Skill):
    # Carry the host's original limit through successive in-memory search generations.
    _original_bytes: int = PrivateAttr(default=0)


def _normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def _protected(body: str, markers: tuple[str, ...]) -> list[str]:
    """Freeze the entire Markdown section containing each protected marker."""
    sections = re.split(r"(?m)(?=^#{1,6}\s)", body)
    if any(not m or m not in body for m in markers):
        raise ATRError("protected_section", "a required marker is absent")
    return [section for section in sections if any(m in section for m in markers)]


def _check_phrases(skill: Skill) -> None:
    triggers = [_normalize(t) for t in skill.triggers]
    exclusions = [_normalize(t) for t in skill.exclusions]
    if (len(set(triggers)) != len(triggers) or len(set(exclusions)) != len(exclusions)
            or any(ex in trigger for trigger in triggers for ex in exclusions)):
        raise ATRError("skill_boundary", "duplicate or unreachable routing phrase")


def apply_skill_delta(
    skill: Skill, patch: SkillDeltaPatch, *, max_ops: int = 4, max_body_growth_bytes: int = 128,
    max_body_growth_ratio: float = 0.15, protected_markers: tuple[str, ...] = (),
) -> Skill:
    if (patch.target != skill.id or patch.base_version != skill.version
            or patch.new_version != f"v{int(skill.version[1:]) + 1}"):
        raise ATRError("skill_version", "patch must advance this exact skill by one version")
    if not 1 <= len(patch.operations) <= max_ops:
        raise ATRError("skill_budget", "operation limit exceeded")
    draft = _Draft.model_validate(skill.model_dump())
    draft.version = patch.new_version
    original = len(skill.body.encode()) if isinstance(skill.body, str) else 0
    draft._original_bytes = skill._original_bytes if isinstance(skill, _Draft) else original
    for operation in patch.operations:
        op, target, value = operation.op, operation.target, operation.value
        if not value.strip():
            raise ATRError("skill_patch", "empty patch value")
        if op == "add_trigger":
            draft.triggers.append(_normalize(value))
        elif op == "add_exclusion":
            draft.exclusions.append(_normalize(value))
        elif op == "refine_trigger":
            if not target or target not in draft.triggers or _normalize(target) not in _normalize(value):
                raise ATRError("skill_boundary", "refinement must narrow an existing trigger")
            draft.triggers[draft.triggers.index(target)] = _normalize(value)
        elif op == "require_input":
            if value in draft.requires:
                raise ATRError("skill_patch", "input already required")
            draft.requires.append(value)
        else:
            body = draft.body
            if not isinstance(body, str):
                raise ATRError("skill_content", "pinned files require a separate host revision")
            if op == "add_parameter_hint":
                draft.body = body + "\n" + value
            else:
                if not target or body.count(target) != 1:
                    raise ATRError("skill_patch", "section must match exactly once")
                if op == "compress_section" and len(value.encode()) >= len(target.encode()):
                    raise ATRError("skill_budget", "compression must reduce byte size")
                draft.body = body.replace(target, value, 1)
            if _protected(body, protected_markers) != _protected(draft.body, protected_markers):
                raise ATRError("protected_section", "protected text changed")
            size = len(draft.body.encode())
            for base in (original, draft._original_bytes):
                if size - base > min(max_body_growth_bytes, base * max_body_growth_ratio):
                    raise ATRError("skill_budget", "body growth exceeds the frozen budget")
        _check_phrases(draft)
    # Revalidate list mutations, including length bounds. There is no generic field setter.
    checked = _Draft.model_validate(draft.model_dump())
    checked._original_bytes = draft._original_bytes
    return checked


def evaluate_skill_routing(
    skill: Skill, positive_queries: list[str], negative_queries: list[str], *,
    catalog_eligible_check: Callable[[Skill, str], bool] | None = None,
) -> dict[str, float]:
    catalog = Catalog(skills=[skill])

    def matched(query: str) -> bool:
        allowed = catalog_eligible_check is None or catalog_eligible_check(skill, query)
        return allowed and bool(catalog.search(query, [skill]))

    tp = sum(map(matched, positive_queries))
    fp = sum(map(matched, negative_queries))
    return {
        "tp": tp, "fp": fp, "fn": len(positive_queries) - tp, "tn": len(negative_queries) - fp,
        "precision": tp / max(1, tp + fp), "recall": tp / max(1, len(positive_queries)),
        "fpr": fp / max(1, len(negative_queries)),
    }


def synthesize_skill_boundary_patch(
    skill: Skill, missed_positives: list[str], false_positives: list[str], *,
    new_version: str, evidence_refs: list[str],
) -> SkillDeltaPatch:
    """Keep the shortest supplied phrases covering the examples. Never invent evidence."""
    triggers = [_normalize(p) for p in skill.triggers]
    exclusions = [_normalize(p) for p in skill.exclusions]
    ops: list[SkillPatchOp] = []
    positives = {_normalize(p) for p in missed_positives}
    negatives = {_normalize(p) for p in false_positives}
    for phrase in sorted(positives, key=lambda p: (len(p), p)):
        if phrase and not any(t in phrase for t in triggers + exclusions):
            triggers.append(phrase)
            ops.append(SkillPatchOp(op="add_trigger", value=phrase))
    for phrase in sorted(negatives, key=lambda p: (len(p), p)):
        if (phrase and not any(t in phrase for t in exclusions)
                and not any(phrase in p for p in [*triggers, *positives])):
            exclusions.append(phrase)
            ops.append(SkillPatchOp(op="add_exclusion", value=phrase))
    if not ops:
        raise ATRError("empty_proposal", "no distinct, compatible boundary edit")
    return SkillDeltaPatch(target=skill.id, base_version=skill.version, new_version=new_version,
                           operations=ops, evidence_refs=evidence_refs)
