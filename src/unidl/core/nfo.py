"""Kodi / Jellyfin / Emby / Plex compatible ``.nfo`` and artwork exporter.

Optional post-download helper (off by default) that writes UTF-8 XML ``.nfo``
sidecar metadata beside finished video artifacts and optionally saves ``poster``
/ ``thumb`` artwork without sending any service credentials or cookies.
"""

from __future__ import annotations

import ipaddress
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

from . import template
from .output_paths import render_episode_folder
from .poster_cache import read_cached_poster
from .redact import redact
from .transfer_history import primary_artifact_path, selected_streams

_VIDEO_EXTS = frozenset({".mkv", ".mp4", ".m4v", ".ts", ".mov", ".webm"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_MAX_ARTWORK_BYTES = 12 * 1024 * 1024


def _is_episode(title: Any) -> bool:
    if title is None:
        return False
    kind = getattr(getattr(title, "kind", None), "value", str(getattr(title, "kind", "") or "")).lower()
    if kind == "episode":
        return True
    if kind in {"movie", "extra", "clip", "event", "channel", "program", "station", "track"}:
        return False
    return getattr(title, "season", None) is not None or getattr(title, "episode", None) is not None


def _sub(parent: ET.Element, tag: str, value: object) -> None:
    text = "" if value is None else str(value).strip()
    if text:
        elem = ET.SubElement(parent, tag)
        elem.text = text


def _append_stream_details(root: ET.Element, tracks: Any) -> None:
    if tracks is None:
        return
    items = selected_streams(tracks)
    if not items:
        return
    fileinfo = ET.SubElement(root, "fileinfo")
    details = ET.SubElement(fileinfo, "streamdetails")
    for st in items:
        mtype = str(getattr(st, "media_type", "") or "").lower()
        if mtype == "video":
            ve = ET.SubElement(details, "video")
            _sub(ve, "codec", getattr(st, "codecs", ""))
            res = str(getattr(st, "resolution", "") or "")
            if "x" in res.lower():
                w, h = res.lower().split("x", 1)
                _sub(ve, "width", w.strip())
                _sub(ve, "height", h.strip())
            vr = str(getattr(st, "video_range", "") or "")
            if vr and vr.upper() != "SDR":
                _sub(ve, "hdrtype", vr.lower())
        elif mtype == "audio":
            ae = ET.SubElement(details, "audio")
            _sub(ae, "codec", getattr(st, "codecs", ""))
            _sub(ae, "language", getattr(st, "language", ""))
            _sub(ae, "channels", getattr(st, "channels", ""))
        elif mtype == "subtitle":
            se = ET.SubElement(details, "subtitle")
            _sub(se, "language", getattr(st, "language", ""))


def _pretty_xml(root: ET.Element) -> str:
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + ET.tostring(
        root, encoding="unicode"
    ) + "\n"


def build_nfo_xml(playback: Any, *, tracks: Any = None) -> tuple[str, str | None]:
    """Return ``(item_nfo_xml, optional_tvshow_nfo_xml)`` for ``playback``."""
    title = getattr(playback, "title", None)
    extra = getattr(title, "extra", None) if title is not None else None
    extra_map = extra if isinstance(extra, dict) else {}
    plot = str(
        getattr(title, "synopsis", "")
        or extra_map.get("synopsis")
        or extra_map.get("description")
        or extra_map.get("plot")
        or getattr(title, "description", "")
        or ""
    ).strip()
    year = str(getattr(title, "year", "") or "").strip()
    air_date = str(getattr(title, "air_date", "") or "").strip()
    service_id = str(getattr(title, "service", "") or "").strip()
    title_id = str(getattr(title, "id", "") or "").strip()

    if _is_episode(title):
        root = ET.Element("episodedetails")
        show_name = str(getattr(title, "name", "") or getattr(playback, "save_name", "")).strip()
        ep_name = str(getattr(title, "episode_name", "") or "").strip() or show_name
        _sub(root, "title", ep_name)
        _sub(root, "showtitle", show_name)
        season = getattr(title, "season", None)
        if season not in (None, ""):
            try:
                _sub(root, "season", int(season))
            except (TypeError, ValueError):
                _sub(root, "season", season)
        episode = getattr(title, "episode", None)
        if episode not in (None, ""):
            try:
                _sub(root, "episode", int(episode))
            except (TypeError, ValueError):
                _sub(root, "episode", episode)
        _sub(root, "aired", air_date)
        _sub(root, "year", year)
        _sub(root, "plot", plot)
        if service_id and title_id:
            uid = ET.SubElement(root, "uniqueid", {"type": service_id, "default": "true"})
            uid.text = title_id
        _append_stream_details(root, tracks)

        tvshow = ET.Element("tvshow")
        _sub(tvshow, "title", show_name)
        _sub(tvshow, "year", year)
        _sub(tvshow, "plot", plot)
        return _pretty_xml(root), _pretty_xml(tvshow)

    root = ET.Element("movie")
    kind_value = str(getattr(getattr(title, "kind", None), "value", getattr(title, "kind", "")) or "").lower()
    if kind_value in {"extra", "clip", "event"} and title is not None and callable(getattr(title, "full_label", None)):
        movie_name = str(title.full_label() or "").strip()
    else:
        movie_name = str(getattr(title, "name", "") or "").strip()
    if not movie_name:
        movie_name = str(getattr(playback, "save_name", "")).strip()
    _sub(root, "title", movie_name)
    _sub(root, "originaltitle", movie_name)
    _sub(root, "year", year)
    _sub(root, "premiered", air_date)
    _sub(root, "plot", plot)
    if service_id and title_id:
        uid = ET.SubElement(root, "uniqueid", {"type": service_id, "default": "true"})
        uid.text = title_id
    _append_stream_details(root, tracks)
    return _pretty_xml(root), None


def _series_directory(media: Path, title: Any, layout: str) -> Path | None:
    """Use shared names only inside a folder actually rendered with {series}."""
    if not layout or not _is_episode(title) or not title.name:
        return None
    service = title.service or ""
    parts = render_episode_folder(layout, title, service)
    if not parts or media.parent.parts[-len(parts):] != parts:
        return None
    prefix = []
    for component in layout.replace("\\", "/").split("/"):
        prefix.append(component)
        if "series" in template.variables(component):
            series = render_episode_folder("/".join(prefix), title, service)
            return media.parents[len(parts)].joinpath(*series)
    return None


def write_media_nfo(
    playback: Any,
    artifacts: Sequence[Path | str],
    *,
    tracks: Any = None,
    output_dir: Path | str | None = None,
    episode_folder_template: str = "",
    log: Callable[[str], None] | None = None,
) -> list[Path]:
    """Write ``.nfo`` metadata beside the primary finished video file."""
    primary = primary_artifact_path(artifacts, output_dir)
    if primary is None or not primary.is_file() or primary.suffix.lower() not in _VIDEO_EXTS:
        return []
    written: list[Path] = []
    item_xml, show_xml = build_nfo_xml(playback, tracks=tracks)
    item_nfo = primary.with_suffix(".nfo")
    try:
        item_nfo.write_text(item_xml, encoding="utf-8")
        written.append(item_nfo)
        show_dir = _series_directory(primary, playback.title, episode_folder_template)
        if show_xml and show_dir is not None:
            tvshow_nfo = show_dir / "tvshow.nfo"
            if not tvshow_nfo.exists():
                tvshow_nfo.write_text(show_xml, encoding="utf-8")
                written.append(tvshow_nfo)
    except OSError as exc:
        if callable(log):
            log(f"nfo export warning: {redact(str(exc))}")
    return written


def _extract_artwork_url(playback: Any) -> str:
    title = getattr(playback, "title", None)
    if title is not None:
        for attr in ("poster_url", "artwork_url", "cover_url", "thumb_url"):
            val = str(getattr(title, attr, "") or "").strip()
            if val:
                return val
        extra = getattr(title, "extra", None)
        if isinstance(extra, dict):
            for key in ("poster_url", "poster", "artwork_url", "cover", "thumbnail", "thumb_url"):
                val = str(extra.get(key) or "").strip()
                if val:
                    return val
    attachments = getattr(playback, "attachments", ()) or ()
    for att in attachments:
        kind = str(getattr(att, "kind", "") or "").lower()
        url = str(getattr(att, "url", "") or "").strip()
        if url and any(tok in kind for tok in ("poster", "cover", "keyart", "artwork", "thumb")):
            return url
    return ""


def _detect_image_ext(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _validate_artwork_url(url: str) -> str | None:
    text = str(url or "").strip()
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if scheme != "https" or not host or parsed.username is not None or parsed.password is not None:
        return None
    if host in _LOOPBACK_HOSTS or host == "localhost" or host.endswith(".localhost"):
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return text
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
        return None
    return text


def _fetch_artwork_bytes(url: str, *, timeout: float, proxy: str | None = None) -> bytes | None:
    current = _validate_artwork_url(url)
    # An optional public thumbnail is not a service request: never consult
    # netrc, send ambient proxy credentials, or replay cookies on redirects.
    with requests.Session() as session:
        session.trust_env = False
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        for _ in range(4):
            if not current:
                return None
            session.cookies.clear()
            with session.get(
                current,
                timeout=timeout,
                stream=True,
                allow_redirects=False,
                headers={"User-Agent": "UniDL-Artwork/1.0"},
            ) as resp:
                if 300 <= resp.status_code < 400:
                    location = str(resp.headers.get("Location") or "").strip()
                    if not location:
                        return None
                    current = _validate_artwork_url(urljoin(current, location))
                    continue
                resp.raise_for_status()
                buf = bytearray()
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > _MAX_ARTWORK_BYTES:
                        return None
                return bytes(buf)
        return None


def save_media_artwork(
    playback: Any,
    artifacts: Sequence[Path | str],
    *,
    cache_dir: Path | str | None = None,
    output_dir: Path | str | None = None,
    proxy: str | None = None,
    episode_folder_template: str = "",
    timeout: float = 10.0,
    log: Callable[[str], None] | None = None,
) -> list[Path]:
    """Save ``poster`` / ``thumb`` artwork beside finished video output (credential-free)."""
    primary = primary_artifact_path(artifacts, output_dir)
    if primary is None or not primary.is_file() or primary.suffix.lower() not in _VIDEO_EXTS:
        return []
    raw_url = _extract_artwork_url(playback)
    url = _validate_artwork_url(raw_url)
    if not url:
        return []

    data = read_cached_poster(Path(cache_dir) / "posters", url, max_bytes=_MAX_ARTWORK_BYTES) if cache_dir else None
    if data is not None and not _detect_image_ext(data):
        data = None

    if data is None:
        try:
            data = _fetch_artwork_bytes(url, timeout=timeout, proxy=proxy)
        except Exception as exc:
            if callable(log):
                log(f"artwork export warning: {redact(str(exc))}")
            return []
        if not data:
            return []

    ext = _detect_image_ext(data)
    if not ext:
        return []

    written: list[Path] = []
    title = getattr(playback, "title", None)
    try:
        if _is_episode(title):
            thumb_path = primary.with_name(f"{primary.stem}-thumb{ext}")
            if not thumb_path.exists():
                thumb_path.write_bytes(data)
                written.append(thumb_path)
        show_dir = _series_directory(primary, title, episode_folder_template)
        poster_path = show_dir / f"poster{ext}" if show_dir else primary.with_name(f"{primary.stem}-poster{ext}")
        if not poster_path.exists():
            poster_path.write_bytes(data)
            written.append(poster_path)
    except OSError as exc:
        if callable(log):
            log(f"artwork export warning: {redact(str(exc))}")
    return written


__all__ = [
    "build_nfo_xml",
    "save_media_artwork",
    "write_media_nfo",
]
