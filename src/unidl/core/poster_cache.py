"""Shared on-disk thumbnail format for preview and finished artwork."""
import hashlib
import time
from pathlib import Path

POSTER_DISK_TTL_SECONDS = 7 * 24 * 3600


def poster_disk_path(directory: Path, url: str) -> Path:
    return directory / (hashlib.sha256(url.encode("utf-8")).hexdigest()[:20] + ".img")


def read_cached_poster(directory: Path, url: str, *, max_bytes: int | None = None) -> bytes | None:
    path = poster_disk_path(directory, url)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        stat = path.stat()
        if time.time() - stat.st_mtime > POSTER_DISK_TTL_SECONDS:
            path.unlink(missing_ok=True)
            return None
        if max_bytes is not None and stat.st_size > max_bytes:
            return None
        with path.open("rb") as stream:
            data = stream.read(-1 if max_bytes is None else max_bytes + 1)
        return data if max_bytes is None or len(data) <= max_bytes else None
    except OSError:
        return None
