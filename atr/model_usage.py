"""Provider usage decoder, drafted by Agnes and reviewed by the host developer."""

from __future__ import annotations

from typing import Any


def decode_usage(payload: dict[str, Any], *, system_one: bool = False) -> dict[str, Any]:
    usage = payload.get("usage", {})
    if not isinstance(usage, dict):
        raise ValueError("usage must be an object")

    def counter(data: dict[str, Any], key: str) -> int:
        value = data.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("token counters must be nonnegative integers")
        return value

    incoming_key, outgoing_key = (
        ("input_tokens", "output_tokens") if system_one
        else ("prompt_tokens", "completion_tokens")
    )
    incoming, outgoing = counter(usage, incoming_key), counter(usage, outgoing_key)
    details = usage.get("prompt_tokens_details", {})
    if not isinstance(details, dict):
        raise ValueError("prompt token details must be an object")
    if not system_one and "cached_tokens" in details:
        cached, cache_known = counter(details, "cached_tokens"), True
    else:
        cached = counter(usage, "cached_input_tokens")
        cache_known = "cached_input_tokens" in usage
    if cached > incoming:
        raise ValueError("cached tokens cannot exceed input tokens")
    return {"input_tokens": incoming, "output_tokens": outgoing,
            "cached_input_tokens": cached, "cache_known": cache_known,
            "usage_complete": incoming_key in usage and outgoing_key in usage}
