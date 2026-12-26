"""Per-registry LRU for validated content only. Byte weights use serialized UTF-8."""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, cast

from jsonschema import Draft202012Validator

from atr.models import Manifest, Program, canonical
from atr.storage import digest


class ValidatedCache:
    def __init__(self, max_entries: int = 512, max_bytes: int = 32 << 20) -> None:
        if min(max_entries, max_bytes) < 0:
            raise ValueError("cache bounds must be nonnegative")
        self.max_entries, self.max_bytes = max_entries, max_bytes
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[str, ...], tuple[object, int]] = OrderedDict()
        self._bytes = self._hits = self._misses = self._evictions = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"hits": self._hits, "misses": self._misses, "evictions": self._evictions,
                    "bytes": self._bytes, "entries": len(self._items)}

    def _get[T](self, key: tuple[str, ...], size: int, load: Callable[[], T]) -> T:
        with self._lock:
            if key in self._items:
                self._items.move_to_end(key)
                self._hits += 1
                return cast(T, self._items[key][0])
            self._misses += 1
            value = load()
            if self.max_entries and size <= self.max_bytes:
                while len(self._items) >= self.max_entries or self._bytes + size > self.max_bytes:
                    _, (_, removed) = self._items.popitem(last=False)
                    self._bytes -= removed
                    self._evictions += 1
                self._items[key] = value, size
                self._bytes += size
            return value

    def program(self, ref: str, content: bytes) -> Program:
        value = self._get(("program", ref, digest(content)), len(content),
                          lambda: Program.model_validate_json(content))
        return value.model_copy(deep=True)

    def _manifest(self, serialized: str) -> Manifest:
        raw = serialized.encode()
        return self._get(("manifest", digest(raw)), len(raw),
                         lambda: Manifest.model_validate_json(raw))

    def manifest(self, serialized: str) -> Manifest:
        return self._manifest(serialized).model_copy(deep=True)

    def matching_manifest(self, serialized: str, inputs: dict[str, Any] | None) -> Manifest | None:
        # Reject incompatible records before paying for a deep copy. Only detached
        # models can leave this cache, including calls into policy code.
        value = self._manifest(serialized)
        if inputs is not None and not self.is_valid(value.input_schema, inputs):
            return None
        return value.model_copy(deep=True)

    def is_valid(self, schema: dict[str, Any], inputs: dict[str, Any]) -> bool:
        # Manifest already checked both schemas. Keep the validator and its schema
        # private, detached from any caller-owned dictionaries.
        raw = canonical(schema).encode()
        validator = self._get(("draft202012", digest(raw)), len(raw),
                              lambda: Draft202012Validator(json.loads(raw)))
        return validator.is_valid(inputs)
