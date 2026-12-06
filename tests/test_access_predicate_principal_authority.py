"""The HTTP request body is never the source of authorization identity.

A caller cannot impersonate another user by stuffing ``user_id`` into the
search request body: the server resolves the principal server-side, and the
public request schema rejects identity fields supplied by callers.
"""
from __future__ import annotations
from datetime import datetime, timezone
from apive.models import (
    Memory,
    SHARED_PROJECT_KEY,
    Visibility,
    content_hash,
)
WORKSPACE = Visibility.WORKSPACE.value
PRIVATE = Visibility.PRIVATE.value
def _memory(mid: str, content: str, *, visibility: str, owner: str | None) -> Memory:
    now = datetime.now(timezone.utc)
    return Memory(
        id=mid,
        memory_type="fact",
        content=content,
        content_hash=content_hash(content + mid),
        visibility=visibility,
        owner_user_id=owner,
        project_key=SHARED_PROJECT_KEY,
        created_at=now,
        updated_at=now,
        status="active",
    )


