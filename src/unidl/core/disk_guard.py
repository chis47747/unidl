"""Disk-space guard and safe stale temp / cache cleanup."""

from __future__ import annotations

import os
import re
import shutil
import time
from collections.abc import Iterable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .transfer_history import format_size_bytes

DEFAULT_DISK_WARN_GB = 5.0
CRITICAL_DISK_MB = 512.0
STALE_TASK_SECONDS = 24 * 3600


@dataclass(frozen=True, slots=True)
class DiskSpaceStatus:
    """Free/used space report for a target filesystem."""

    path: Path
    total_bytes: int
    used_bytes: int
    free_bytes: int
    warn_threshold_bytes: int
    low: bool
    critical: bool

    @property
    def used_percent(self) -> int:
        if self.total_bytes <= 0:
            return 0
        return max(0, min(100, round(self.used_bytes * 100 / self.total_bytes)))

    def summary(self) -> str:
        free_s = format_size_bytes(self.free_bytes) or "0 B"
        total_s = format_size_bytes(self.total_bytes) or "0 B"
        return f"{free_s} free / {total_s} ({self.used_percent}% used)"


@dataclass(frozen=True, slots=True)
class StaleTempEntry:
    """One removable temporary artifact or directory."""

    path: Path
    size_bytes: int
    age_hours: float
    kind: str  # temp | poster


def _existing_ancestor(path: Path) -> Path | None:
    cur = Path(path).expanduser()
    for candidate in (cur, *cur.parents):
        try:
            if candidate.exists():
                return candidate
        except OSError:
            continue
    return None


def inspect_disk_space(
    path: Path | str,
    *,
    estimated_bytes: int = 0,
    warn_gb: float = DEFAULT_DISK_WARN_GB,
    critical_mb: float = CRITICAL_DISK_MB,
) -> DiskSpaceStatus | None:
    """Inspect filesystem free space for ``path``, returning ``None`` if unavailable."""
    anchor = _existing_ancestor(Path(path))
    if anchor is None:
        return None
    try:
        usage = shutil.disk_usage(anchor)
    except OSError:
        return None
    warn_bytes = max(0, int(float(warn_gb or 0) * (1024**3)))
    if estimated_bytes > 0:
        warn_bytes = max(warn_bytes, int(estimated_bytes * 1.2))
    critical_bytes = max(0, int(float(critical_mb or 0) * (1024**2)))
    low = warn_bytes > 0 and usage.free < warn_bytes
    critical = critical_bytes > 0 and usage.free < critical_bytes
    return DiskSpaceStatus(
        path=anchor,
        total_bytes=int(usage.total),
        used_bytes=int(usage.used),
        free_bytes=int(usage.free),
        warn_threshold_bytes=warn_bytes,
        low=low,
        critical=critical,
    )


def _tree_size(path: Path) -> int:
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return path.stat().st_size
    except OSError:
        return 0
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            fp = Path(root) / name
            try:
                if not fp.is_symlink():
                    total += fp.stat().st_size
            except OSError:
                continue
    return total


def _is_protected(candidate: Path, active_resolved: tuple[Path, ...]) -> bool:
    try:
        cand_res = candidate.resolve()
    except OSError:
        return True
    for act in active_resolved:
        if cand_res == act or act in cand_res.parents or cand_res in act.parents:
            return True
    return False


@contextmanager
def _idle_task(path: Path, min_age_seconds: float):
    """Yield a task's age only while its existing downloader lock is held."""
    from ..downloader.track_resume import task_cache_lock

    lock = path.with_name(f".{path.name}.resume.lock")
    with ExitStack() as stack:
        age = None
        try:
            if (re.search(r"_[0-9a-f]{12}$", path.name) and path.is_dir()
                    and not path.is_symlink() and lock.is_file() and not lock.is_symlink()):
                stack.enter_context(task_cache_lock(path, lambda: None, wait=False))
                elapsed = time.time() - max(path.stat().st_mtime, lock.stat().st_mtime)
                if elapsed >= min_age_seconds and not any(
                    (path / item).exists() for item in (".unidl-live-cache", "live", "pipe")
                ):
                    age = elapsed
        except OSError:
            pass  # Busy, removed, or inaccessible: never offer or remove it.
        yield age


def scan_stale_temp(
    temp_dir: Path | str,
    *,
    active_paths: Iterable[Path | str] = (),
    min_age_seconds: float = STALE_TASK_SECONDS,
) -> list[StaleTempEntry]:
    """List top-level entries in ``temp_dir`` not owned by any active transfer."""
    root = Path(temp_dir).expanduser()
    if not root.is_dir():
        return []
    active_resolved: list[Path] = []
    for item in active_paths:
        if not item:
            continue
        try:
            active_resolved.append(Path(item).expanduser().resolve())
        except OSError:
            continue
    active_tuple = tuple(active_resolved)
    entries: list[StaleTempEntry] = []
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        return []
    for child in children:
        if child.name.startswith(".") or child.is_symlink():
            continue
        if _is_protected(child, active_tuple):
            continue
        with _idle_task(child, min_age_seconds) as age:
            if age is not None:
                entries.append(StaleTempEntry(child, _tree_size(child), age / 3600.0, "temp"))
    return entries


def scan_poster_cache(cache_dir: Path | str) -> tuple[int, int]:
    """Return ``(file_count, total_bytes)`` inside ``<cache_dir>/posters``."""
    posters = Path(cache_dir).expanduser() / "posters"
    if not posters.is_dir():
        return 0, 0
    count = 0
    total = 0
    try:
        for child in posters.iterdir():
            if child.is_symlink() or not child.is_file():
                continue
            try:
                total += child.stat().st_size
                count += 1
            except OSError:
                continue
    except OSError:
        return 0, 0
    return count, total


def clean_stale_entries(entries: Iterable[StaleTempEntry], *, root_dir: Path | str,
                        min_age_seconds: float = STALE_TASK_SECONDS) -> tuple[int, int]:
    """Safely delete ``entries`` strictly inside ``root_dir``. Returns ``(removed_count, freed_bytes)``."""
    try:
        resolved_root = Path(root_dir).expanduser().resolve()
    except OSError:
        return 0, 0
    removed = 0
    freed = 0
    for entry in entries:
        target = entry.path
        if target.is_symlink():
            continue
        try:
            resolved_target = target.resolve()
            if resolved_target.parent != resolved_root:
                continue
        except (OSError, ValueError):
            continue
        try:
            with _idle_task(target, min_age_seconds) as age:
                if age is None:
                    continue
                shutil.rmtree(target)
                removed += 1
                freed += entry.size_bytes
        except OSError:
            continue
    return removed, freed


def clear_poster_cache(cache_dir: Path | str) -> tuple[int, int]:
    """Delete cached poster thumbnails under ``<cache_dir>/posters``."""
    posters = Path(cache_dir).expanduser() / "posters"
    if not posters.is_dir():
        return 0, 0
    removed = 0
    freed = 0
    try:
        for child in list(posters.iterdir()):
            if child.is_symlink() or not child.is_file():
                continue
            try:
                sz = child.stat().st_size
                child.unlink()
                removed += 1
                freed += sz
            except OSError:
                continue
    except OSError:
        pass
    return removed, freed


__all__ = [
    "CRITICAL_DISK_MB",
    "DEFAULT_DISK_WARN_GB",
    "DiskSpaceStatus",
    "StaleTempEntry",
    "clean_stale_entries",
    "clear_poster_cache",
    "inspect_disk_space",
    "scan_poster_cache",
    "scan_stale_temp",
]
