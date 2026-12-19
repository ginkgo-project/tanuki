"""Token usage and cost, from Messages API responses."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass

from tanuki.config import LongContextPrice, Price


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    requests: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Usage":
        return cls(**{k: d.get(k, 0) for k in cls.__dataclass_fields__})


def add_usage(total: Usage, api_usage: dict, price: Price) -> Usage:
    """Add one response's usage; cost = sum of tokens × price per million, at the request's level."""
    i = int(api_usage.get("input_tokens") or 0)
    o = int(api_usage.get("output_tokens") or 0)
    cw = int(api_usage.get("cache_creation_input_tokens") or 0)
    cr = int(api_usage.get("cache_read_input_tokens") or 0)
    breakdown = api_usage.get("cache_creation")
    cw_1h = int(breakdown.get("ephemeral_1h_input_tokens") or 0) if isinstance(breakdown, dict) else 0
    cw_1h = min(cw_1h, cw)
    p: Price | LongContextPrice = price
    if price.long_context is not None and i + cw + cr > price.long_context.above_tokens:
        p = price.long_context
    write_1h = p.cache_write if p.cache_write_1h is None else p.cache_write_1h
    cost = (i * p.input + o * p.output + (cw - cw_1h) * p.cache_write + cw_1h * write_1h
            + cr * p.cache_read) / 1e6
    return Usage(total.input_tokens + i, total.output_tokens + o, total.cache_write_tokens + cw,
                 total.cache_read_tokens + cr, total.cost_usd + cost, total.requests + 1)


def parse_sse_usage(chunks: Iterable[bytes]) -> dict:
    """Usage of a streamed response: message_start's usage, updated by each message_delta."""
    usage: dict = {}
    data = b"".join(chunks).replace(b"\r\n", b"\n")
    for event in data.split(b"\n\n"):
        for line in event.split(b"\n"):
            if not line.startswith(b"data:"):
                continue
            try:
                payload = json.loads(line[5:].strip())
            except ValueError:
                continue
            if payload.get("type") == "message_start":
                usage.update((payload.get("message") or {}).get("usage") or {})
            elif payload.get("type") == "message_delta":
                # message_delta usage values are running totals.
                usage.update({k: v for k, v in (payload.get("usage") or {}).items() if v is not None})
    keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens",
            "cache_creation")
    return {k: usage[k] for k in keys if k in usage}
