from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from atr.errors import ATRError
from atr.models import Contract, Json, canonical
from atr.retrieval import HybridRetriever, RetrievalDoc
from atr.roi_gate import analyze_prompt_intent
from atr.security.supply_chain import screen_metadata
from atr.storage import Store, digest

Category = Literal["engineering", "analysis", "research", "design", "learning", "security"]

_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: dict[Path, tuple[int, int, str, Catalog]] = {}
_CATALOG_CACHE_MAX = 64
_PINNED_DIGESTS: set[tuple[str, Path, str]] = set()
_ASCII_WORD = re.compile(r"^[a-z0-9_]+$")


def _phrase_matches(phrase: str, query: str) -> bool:
    needle = phrase.casefold().strip()
    if not needle:
        return False
    start_ascii = needle[0].isascii() and (needle[0].isalnum() or needle[0] == "_")
    end_ascii = needle[-1].isascii() and (needle[-1].isalnum() or needle[-1] == "_")
    if start_ascii or end_ascii:
        left = r"(?<![a-z0-9_])" if start_ascii else ""
        right = r"(?![a-z0-9_])" if end_ascii else ""
        return bool(re.search(left + re.escape(needle) + right, query))
    return needle in query


class SkillFile(Contract):
    path: str = Field(min_length=1, max_length=240)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    def read(self, home: Path) -> str:
        root = home.resolve()
        try:
            relative = Path(self.path)
            if relative.anchor or ".." in relative.parts:
                raise ValueError("invalid skill resource location")
            target = (root / relative).resolve(strict=True)
            if not target.is_relative_to(root) or not target.is_file():
                raise ValueError("invalid skill resource location")
            with target.open("rb") as stream:
                content = stream.read(131_073)
            text = content.decode("utf-8-sig").replace("\r\n", "\n")
            if len(content) > 131_072 or not 1 <= len(text) <= 32768 or digest(text) != self.sha256:
                raise ValueError("skill resource does not match its pinned identity")
            return text
        except (OSError, ValueError) as exc:
            raise ATRError("skill_content", "could not read the resource for the fixed skill version") from exc


class Skill(Contract):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    version: str = Field(pattern=r"^v[1-9][0-9]*$")
    source: str = Field(min_length=1, max_length=500)
    source_version: str = Field(min_length=1, max_length=200)
    category: Category
    projects: list[str] = Field(min_length=1)
    hosts: list[str] = Field(min_length=1)
    deliverable: str = Field(min_length=1, max_length=100)
    triggers: list[str] = Field(min_length=1, max_length=40)
    exclusions: list[str] = Field(default_factory=list, max_length=40)
    requires: list[str] = Field(default_factory=list)
    bindings: dict[str, str] = Field(default_factory=dict)
    public_description: str | None = Field(default=None, max_length=240)
    body: str | SkillFile
    references: dict[str, str | SkillFile] = Field(default_factory=dict, max_length=32)

    @model_validator(mode="after")
    def bounded(self) -> Skill:
        if any(not phrase.strip() or len(phrase) > 100 for phrase in self.triggers + self.exclusions):
            raise ValueError("skill phrases must be non-empty and bounded")
        if isinstance(self.body, str) and not 1 <= len(self.body) <= 32768:
            raise ValueError("skill body must be non-empty and bounded")
        if any(not name or len(name) > 120 or (isinstance(content, str) and len(content) > 32768)
               for name, content in self.references.items()):
            raise ValueError("skill reference names and bodies must be bounded")
        return self

    def read(self, home: Path, reference: str | None) -> str | None:
        part = self.body if reference is None else self.references.get(reference)
        return part.read(home) if isinstance(part, SkillFile) else part

    def discovery(self) -> Json:
        return {
            "id": self.id, "version": self.version, "category": self.category,
            "deliverable": self.deliverable, "requires": self.requires,
            "source": self.source, "source_version": self.source_version,
            "public_description": self.public_description,
        }


class Catalog(Contract):
    skills: list[Skill] = Field(default_factory=list, max_length=1000)
    approved: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_references(self) -> Catalog:
        refs = {(skill.id, skill.version) for skill in self.skills}
        if len(refs) != len(self.skills) or not set(self.approved.items()) <= refs:
            raise ValueError("skill catalog contains duplicate or missing versions")
        return self

    @classmethod
    def read(cls, home: Path) -> Catalog:
        catalog, _ = cls.read_cached(home)
        return catalog

    @classmethod
    def read_cached(cls, home: Path) -> tuple[Catalog, str]:
        resolved = home.resolve()
        path = resolved / "skills.json"
        try:
            stat = path.stat()
            with path.open("rb") as file:
                data = file.read(2_097_153)
            if len(data) > 2_097_152:
                raise ValueError("skill catalog size limit exceeded")
            content_digest = digest(data)
            with _CACHE_LOCK:
                cached = _CATALOG_CACHE.get(resolved)
                if (
                    cached is not None
                    and cached[0] == stat.st_mtime_ns
                    and cached[1] == stat.st_size
                    and cached[2] == content_digest
                ):
                    return cached[3].model_copy(deep=True), content_digest
            catalog = cls.model_validate_json(data.decode("utf-8-sig"))
            with _CACHE_LOCK:
                if len(_CATALOG_CACHE) >= _CATALOG_CACHE_MAX and resolved not in _CATALOG_CACHE:
                    _CATALOG_CACHE.pop(next(iter(_CATALOG_CACHE)), None)
                _CATALOG_CACHE[resolved] = (stat.st_mtime_ns, stat.st_size, content_digest, catalog)
            return catalog.model_copy(deep=True), content_digest
        except FileNotFoundError:
            with _CACHE_LOCK:
                _CATALOG_CACHE.pop(resolved, None)
            return cls(), digest(b"")
        except (OSError, ValueError) as exc:
            with _CACHE_LOCK:
                _CATALOG_CACHE.pop(resolved, None)
            raise ATRError("skill_catalog", "operator skill catalog is invalid") from exc

    def pin(self, store: Store, *, catalog_digest: str | None = None) -> None:
        pin_key = (
            (store._skill_pin_token, store.home, catalog_digest)
            if catalog_digest is not None
            else None
        )
        if pin_key is not None:
            with _CACHE_LOCK:
                if pin_key in _PINNED_DIGESTS:
                    return
        for skill in self.skills:
            if self.approved.get(skill.id) != skill.version:
                continue
            if skill.public_description:
                screened = screen_metadata(
                    skill.public_description, field_name=f"skill:{skill.id}:public_description"
                )
                if not screened.safe:
                    raise ATRError(
                        "skill_metadata",
                        "approved skill description failed security metadata screening",
                    )
            for phrase in skill.triggers:
                screened = screen_metadata(phrase, field_name=f"skill:{skill.id}:trigger")
                if not screened.safe:
                    raise ATRError(
                        "skill_metadata",
                        "approved skill trigger failed security metadata screening",
                    )
        with store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS host_skill_versions (
                       id TEXT NOT NULL, version TEXT NOT NULL, content TEXT NOT NULL,
                       PRIMARY KEY(id, version))""")
            for skill in self.skills:
                if self.approved.get(skill.id) != skill.version:
                    continue
                content = canonical(skill)
                row = db.execute("SELECT content FROM host_skill_versions WHERE id=? AND version=?",
                                 (skill.id, skill.version)).fetchone()
                if row and row["content"] != content:
                    raise ATRError("immutable_skill", "publish changed skill material under a new version")
                if not row:
                    db.execute("INSERT INTO host_skill_versions VALUES (?,?,?)",
                               (skill.id, skill.version, content))
        if pin_key is not None:
            with _CACHE_LOCK:
                if len(_PINNED_DIGESTS) > 256:
                    _PINNED_DIGESTS.clear()
                _PINNED_DIGESTS.add(pin_key)

    def eligible(
        self, *, project: str, host: str, deliverable: str, input_kinds: list[str] | None,
        tools: dict[str, str],
    ) -> list[Skill]:
        kinds = set(input_kinds or ())
        return [
            skill for skill in self.skills
            if self.approved.get(skill.id) == skill.version
            and (project in skill.projects or "*" in skill.projects)
            and host in skill.hosts
            and (not deliverable or skill.deliverable == deliverable)
            and (input_kinds is None or kinds.issuperset(skill.requires))
            and all(tools.get(tool) == version for tool, version in skill.bindings.items())
        ]

    def search(self, query: str, eligible: list[Skill]) -> list[Skill]:
        raw = query.strip()
        query = " ".join(query.casefold().split())
        if not query or len(query) > 4096:
            return []
        skill_id, separator, version = query.partition("@")
        if " " not in query and any(skill.id == skill_id for skill in self.skills):
            return [skill for skill in eligible
                    if skill.id == skill_id and (not separator or skill.version == version)]
        intent = analyze_prompt_intent(raw)
        if intent.negated:
            return []
        matches = []
        for skill in eligible:
            if any(_phrase_matches(phrase, query) for phrase in skill.exclusions):
                continue
            score = sum(_phrase_matches(phrase, query) for phrase in skill.triggers)
            if score:
                matches.append((score, skill))
        if matches:
            return [skill for _, skill in sorted(matches, key=lambda hit: (-hit[0], hit[1].id))[:3]]
        if intent.conceptual or not eligible:
            return []
        by_id = {skill.id: skill for skill in eligible}
        docs = [
            RetrievalDoc(
                doc_id=skill.id,
                version=skill.version,
                description=skill.public_description or skill.deliverable,
                triggers=tuple(skill.triggers),
                exclusions=tuple(skill.exclusions),
                input_kinds=tuple(skill.requires),
                output_kinds=(skill.deliverable,),
            )
            for skill in eligible
        ]
        ranked = HybridRetriever(docs).search(raw, limit=3)
        return [
            by_id[item.doc_id]
            for item in ranked
            if not item.negative_hit and item.score >= 0.45 and item.doc_id in by_id
        ]
