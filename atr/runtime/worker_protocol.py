"""Private v1 worker framing. Only bounded UTF-8 JSON crosses the pipes."""

from __future__ import annotations

import json
from typing import IO, Any

MAX_FRAME_BYTES = (32 << 20) + 4096  # two hex digits per output byte plus metadata


class ProtocolError(ValueError):
    def __init__(self, code: str = "bad_frame") -> None:
        super().__init__(code)
        self.code = code


def _exact(stream: IO[bytes], length: int) -> bytes:
    chunk = stream.read(length)
    if not chunk:
        raise ProtocolError("native_exit")
    if len(chunk) == length:
        return chunk
    buffer = bytearray(chunk)
    while len(buffer) < length:
        chunk = stream.read(length - len(buffer))
        if not chunk:
            raise ProtocolError()
        buffer.extend(chunk)
    return bytes(buffer)


def _invalid(_: str) -> None:
    raise ProtocolError()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ProtocolError()
    return obj


def read_frame(stream: IO[bytes], expected_id: str | None = None, *,
               max_bytes: int = MAX_FRAME_BYTES) -> dict[str, Any]:
    length = int.from_bytes(_exact(stream, 4), "big")
    if not 0 < length <= min(max_bytes, MAX_FRAME_BYTES):
        raise ProtocolError()
    try:
        message = json.loads(_exact(stream, length).decode("utf-8"),
                             parse_constant=_invalid, object_pairs_hook=_unique)
    except (ValueError, RecursionError) as exc:
        raise ProtocolError() from exc
    if (not isinstance(message, dict) or type(message.get("v")) is not int
            or message["v"] != 1 or not isinstance(message.get("id"), str)
            or not message["id"] or len(message["id"]) > 128
            or (expected_id is not None and message["id"] != expected_id)):
        raise ProtocolError()
    return message


def write_frame(stream: IO[bytes], message: dict[str, Any]) -> None:
    payload = json.dumps(message, ensure_ascii=False, allow_nan=False,
                         separators=(",", ":")).encode()
    if not 0 < len(payload) <= MAX_FRAME_BYTES:
        raise ProtocolError()
    stream.write(len(payload).to_bytes(4, "big"))
    stream.write(payload)
    stream.flush()
