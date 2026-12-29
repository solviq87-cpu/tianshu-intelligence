"""Minimum observation envelope validation; not a market data provider."""

from datetime import datetime
from typing import Any

FIELDS = frozenset({
    "schema_version", "entity_id", "source", "source_time",
    "received_time", "quality", "payload",
})


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or "T" not in value:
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
        if not isinstance(value[field], str) or not value[field].strip():
            raise ValueError(f"missing {field}")
    received = _timestamp(value["received_time"])
    raw_source = value["source_time"]
    source = _timestamp(raw_source) if raw_source is not None else None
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
