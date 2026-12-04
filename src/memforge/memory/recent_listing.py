"""Request-bound keyset cursors for listing recent Memories."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone

from memforge.retrieval.filters import MemorySourceFilter, MemoryTimeRange
from memforge.storage.adapters.context import AccessScope
from memforge.storage.adapters.protocols import RecentMemoryItem


def recent_listing_fingerprint(
    *,
    source_filter: MemorySourceFilter,
    time_range: MemoryTimeRange,
    memory_types: tuple[str, ...],
    scope: AccessScope,
) -> str:
    payload = {
        "source_ids": sorted(source_filter.source_ids),
        "repo_identifiers": sorted(source_filter.repo_identifiers),
        "start_at": time_range.after.astimezone(timezone.utc).isoformat() if time_range.after else None,
        "end_at": time_range.before.astimezone(timezone.utc).isoformat() if time_range.before else None,
        "date_type": time_range.date_type,
        "memory_types": sorted(memory_types),
        "scope": {
            "user_id": scope.user_id,
            "include_private": scope.include_private,
            "allowed_statuses": list(scope.allowed_statuses),
            "active_project": scope.active_project,
            "scope_mode": scope.scope_mode,
            "active_repo_identifier": scope.active_repo_identifier,
        },
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def encode_recent_listing_cursor(
    *,
    fingerprint: str,
    listing_watermark: datetime,
    after: RecentMemoryItem,
) -> str:
    payload = {
        "v": 1,
        "f": fingerprint,
        "s": listing_watermark.astimezone(timezone.utc).isoformat(),
        "a": after.sort_at.astimezone(timezone.utc).isoformat(),
        "i": after.memory_id,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(encoded).rstrip(b"=").decode("ascii")


def decode_recent_listing_cursor(
    cursor: str,
    *,
    fingerprint: str,
) -> tuple[datetime, RecentMemoryItem]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        if not isinstance(payload, dict):
            raise ValueError
        if payload.get("v") != 1 or payload.get("f") != fingerprint:
            raise ValueError
        listing_watermark = datetime.fromisoformat(str(payload["s"]).replace("Z", "+00:00"))
        sort_at = datetime.fromisoformat(str(payload["a"]).replace("Z", "+00:00"))
        memory_id = str(payload["i"]).strip()
        if (
            listing_watermark.tzinfo is None
            or listing_watermark.utcoffset() is None
            or sort_at.tzinfo is None
            or sort_at.utcoffset() is None
            or not memory_id
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("cursor is invalid or does not match the recent-memory request") from exc
    return listing_watermark.astimezone(timezone.utc), RecentMemoryItem(
        memory_id=memory_id,
        sort_at=sort_at.astimezone(timezone.utc),
    )
