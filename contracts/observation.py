"""Minimum observation envelope validation; not a market data provider."""

import re
from functools import lru_cache
from datetime import datetime
from typing import Any

FIELDS = frozenset({
    "schema_version", "entity_id", "source", "source_time",
    "received_time", "quality", "payload",
})

# Reject offsets that fromisoformat normalizes and precision it would truncate.
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("expected an ISO 8601 timestamp")
    return _timestamp(value)


@lru_cache(maxsize=1024)
def _timestamp(value: str) -> datetime:
    if not _TIMESTAMP.fullmatch(value):
        raise ValueError("expected an ISO 8601 timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid timestamp") from exc
    if result.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return result


def validate_observation(value: dict[str, Any]) -> None:
    """Raise ValueError on invalid structure; no freshness or provenance claim."""
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise ValueError("unexpected observation fields")
    if type(value["schema_version"]) is not int or value["schema_version"] != 0:
        raise ValueError("unsupported schema")
    for field in ("entity_id", "source"):
        label = value[field]
        if (not isinstance(label, str) or not label or label != label.strip()
                or not label.isprintable()):
            raise ValueError(f"invalid {field}")
    received = parse_timestamp(value["received_time"])
    raw_source = value["source_time"]
    source = parse_timestamp(raw_source) if raw_source is not None else None
    if source is not None and source > received:
        raise ValueError("source time is after receipt")
    quality = value["quality"]
    if quality in ("available", "stale"):
        if source is None or not isinstance(value["payload"], dict) or not value["payload"]:
            raise ValueError("observed data requires source time and payload")
    elif quality in ("missing", "error"):
        if value["payload"] is not None:
            raise ValueError("missing or failed data cannot contain a payload")
    else:
        raise ValueError("unsupported quality status")
