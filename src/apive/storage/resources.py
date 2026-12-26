"""Local capacity checks at the boundary that admits new ingestion."""

from __future__ import annotations

import asyncio
import ctypes
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apive.config import AppConfig

MIB = 1024**2


class ResourceGuardBlocked(RuntimeError):
    code = "resource_guard_blocked"

    def __init__(self, reasons: list[str]):
        self.reasons = reasons
        super().__init__(
            "Ingestion paused. "
            + " ".join(reasons)
            + " Reads, search and export remain available. Free resources or use Apive Cloud for larger workloads."
        )


def _rss() -> int | None:
    if sys.platform.startswith("linux"):
        try:
            return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, IndexError, ValueError):
            pass
    try:
        if sys.platform == "win32":

            class ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_uint32),
                    ("page_fault_count", ctypes.c_uint32),
                    ("peak_working_set", ctypes.c_size_t),
                    ("working_set", ctypes.c_size_t),
                    ("quota_and_pagefile", ctypes.c_size_t * 6),
                ]

            counters = ProcessMemoryCounters(cb=ctypes.sizeof(ProcessMemoryCounters))
            handle = ctypes.c_void_p(ctypes.windll.kernel32.GetCurrentProcess())
            if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return counters.working_set
            return None
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    except (OSError, AttributeError, ImportError):
        return None


def _available_ram() -> int | None:
    try:
        if sys.platform == "darwin":
            stats = subprocess.check_output(["/usr/bin/vm_stat"], text=True, timeout=2)
            page = int(stats.split("page size of ")[1].split()[0])
            return page * sum(int(n) for n in re.findall(r"Pages (?:free|inactive|speculative):\s+(\d+)", stats))
        if sys.platform == "win32":
            # MEMORYSTATUSEX begins with length and load DWORDs, then total and available physical RAM.
            status = (ctypes.c_uint64 * 8)()
            status[0] = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(status):
                return status[2]
        elif sys.platform.startswith("linux"):
            return int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0]) * 1024
    except (OSError, AttributeError, IndexError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _bytes(path: Path) -> int:
    try:
        if path.is_symlink():
            return 0
        if path.is_dir():
            return sum(_bytes(child) for child in path.iterdir())
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _local_snapshot(config: AppConfig, *, inventory: bool) -> dict[str, int | None]:
    root = config.base_dir.absolute()
    disk = shutil.disk_usage(next(p for p in (root, *root.parents) if p.exists()))
    result = dict(free_disk_bytes=disk.free, total_disk_bytes=disk.total, available_ram_bytes=_available_ram())
    if inventory:
        storage = config.storage
        result.update(
            sqlite_bytes=_bytes(Path(storage.db_path)),
            wal_bytes=sum(_bytes(Path(str(storage.db_path) + suffix)) for suffix in ("-wal", "-shm")),
            documents_bytes=_bytes(Path(storage.docs_path)),
            chroma_bytes=_bytes(Path(storage.chroma_path)),
            process_rss_bytes=_rss(),
        )
    return result


async def collect_resource_snapshot(config: AppConfig, db, *, view=None, inventory: bool = True) -> dict[str, Any]:
    snapshot = await asyncio.to_thread(_local_snapshot, config, inventory=inventory)
    active = view.in_use if view is not None else await db.get_active_vector_index()
    count = view.vector_count if view is not None else None
    if count is None and active:
        count = sum(c.get("vector_count") or 0 for c in active["collections"].values())
    return dict(snapshot, vector_count=count or 0, vector_dimension=active["dimension"] if active else None)


@dataclass
class LocalResourceGuard:
    config: AppConfig

    def evaluate(self, snapshot: dict[str, Any]) -> tuple[str, list[str]]:
        limits = self.config.resource_guards
        blocked, warnings = [], []
        if not limits.enabled:
            return "ok", []
        for key, minimum, name in (
            ("free_disk_bytes", limits.min_free_disk_mb, "disk space"),
            ("available_ram_bytes", limits.min_available_ram_mb, "available memory"),
        ):
            value = snapshot.get(key)
            if value is not None and value < 2 * minimum * MIB:
                reasons = blocked if value < minimum * MIB else warnings
                reasons.append(f"Low {name} ({value // MIB} MiB, minimum {minimum} MiB).")
        count = snapshot.get("vector_count")
        if count is not None and count >= 0.8 * limits.max_vectors:
            reasons = blocked if count >= limits.max_vectors else warnings
            reasons.append(f"Vector count {count} of {limits.max_vectors}. Remove unused sources.")
        if blocked:
            return "error", blocked + warnings
        return ("warning", warnings) if warnings else ("ok", [])
