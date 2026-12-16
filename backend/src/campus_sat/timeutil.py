"""Shared time formatting for API views."""

from __future__ import annotations

from datetime import datetime, timezone


def iso_utc(value: datetime) -> str:
    """ISO-8601 in UTC. SQLite drops tzinfo, so naive values are taken as UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()
