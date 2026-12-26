"""Mutual exclusion shared by the daemon and the installer."""

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from apive.paths import resolve_paths
from apive.private_file import lock_exclusively
from apive.service.process import pid_is_running


class _LocalAgentDaemonLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.closed = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.path.unlink(missing_ok=True)


def _read_local_agent_lock(lock_path: Path | None = None) -> dict[str, Any] | None:
    path = (lock_path or resolve_paths().local_agent_lock_path).expanduser()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _acquire_local_agent_daemon_lock(lock_path: Path | None = None) -> _LocalAgentDaemonLock | None:
    path = (lock_path or resolve_paths().local_agent_lock_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(
            {
                "pid": os.getpid(),
                "started_at": datetime.now(timezone.utc).isoformat(),
                "command": sys.argv,
            },
            indent=2,
        )
        + "\n"
    )
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        reclaim = False
    except FileExistsError:
        if path.is_symlink() or not path.is_file():
            return None
        fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        reclaim = True
    # Serialize publication and stale PID reclamation on the same inode. The
    # PID file itself holds the claim after we release the short write lock.
    with os.fdopen(fd, "r+", encoding="utf-8") as handle:
        lock_exclusively(fd)
        if reclaim:
            try:
                existing = json.load(handle)
            except ValueError:
                return None
            if (
                not isinstance(existing, dict)
                or type(existing.get("pid")) is not int
                or pid_is_running(existing["pid"])
                or not os.path.samestat(os.fstat(fd), path.stat())
            ):
                return None
            handle.seek(0)
            handle.truncate()
        handle.write(payload)
    return _LocalAgentDaemonLock(path)
