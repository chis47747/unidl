"""Shared ``mediaexport`` v1 writer and third-party export adapters.

This module owns both directions of cross-tool export interoperability:

1. **Writer** (``build_mediaexport_document``, ``track_rows_from_streams``):
   Serializes UniDL exports as standard ``mediaexport`` v1 JSON with unique
   track IDs, per-track ``kids``, normalized codecs/ranges, shareable
   ``manifests[]``, side-loaded subtitles, and a lossless ``x-unidl`` block for
   UniDL's own native round-trip.
2. **Reader / third-party adapters** (``load``):
   Converts foreign export files (shared ``mediaexport`` v1, Unshackle v2, and
   legacy Unshackle track/series schemas) into UniDL's inert neutral playback
   model delivered strictly by the generic downloader without touching any
   installed service session or CDM.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from .chapters import Chapter
from .manifest_sources import BUNDLE_MARKER
from .naming import save_name_for
from .titles import Title, TitleKind

# ---------------------------------------------------------------------------
# mediaexport v1 writer (UniDL -> shared mediaexport v1 + lossless x-unidl)
# ---------------------------------------------------------------------------

MEDIAEXPORT_KIND = "mediaexport"
MEDIAEXPORT_VERSION = 1

_HEX_128_RE = re.compile(r"^[0-9a-f]{32}$")
_CDN_HEADERS = frozenset({"user-agent", "referer", "origin", "accept", "accept-language"})
_SHARED_DRM_SYSTEMS = frozenset({"widevine", "playready", "clearkey"})
_MANIFEST_URL_SUFFIXES = (".mpd", ".m3u8", ".m3u", ".ism", ".isml")

_VIDEO_RFC6381_PREFIXES = frozenset(
    {
        "avc1", "avc2", "avc3", "dva1", "dvav",
        "hev1", "hev2", "hev3", "hvc1", "hvc2", "hvc3",
        "dvh1", "dvhe", "lhv1", "lhe1",
        "vc-1", "vp08", "vp8", "vp09", "vp9", "av01", "lvc1",
    }
)
_AUDIO_RFC6381_PREFIXES = frozenset(
    {
        "mp4a", "ac-3", "ec-3", "ac-4", "opus",
        "dtsx", "dtsy", "dtsc", "dtsh", "dtsl", "dtse",
        "mha1", "mha2", "mhm1", "mhm2", "av3a", "alac", "flac",
    }
)

# Short uppercase service tags used by Unshackle (and shared with Service.TAG).
_SERVICE_TAGS: dict[str, str] = {
    "abc": "ABC",
    "abciview": "iview",
    "abema": "ABMA",
    "acorntv": "ACORN",
    "adn": "ADN",
    "aha": "AHA",
    "all4": "ALL4",
    "amazon": "AMZN",
    "amazonmusic": "AMUS",
    "amc": "AMCP",
    "angel": "ANGL",
    "apple": "ATV",
    "applemusic": "AM",
    "appletv": "ATV",
    "ard": "ARD",
    "arte": "ARTE",
    "astrogo": "ATGO",
    "atresplayer": "ATRP",
    "audible": "ADBL",
    "bahamut": "BAHA",
    "bbc": "iP",
    "bbciplayer": "iP",
    "bilibili": "BILI",
    "binge": "BNGE",
    "britbox": "BRIT",
    "canalplus": "CANALPLUS",
    "catchplay": "CTPL",
    "cbcgem": "GEM",
    "cbs": "CBS",
    "cctv": "CCTV",
    "channel4": "ALL4",
    "channel5": "MY5",
    "clarotv": "CLTV",
    "clarovideo": "CLVI",
    "coupangplay": "CPLAY",
    "crave": "CRAV",
    "criterion": "CRIT",
    "crunchyroll": "CR",
    "ctv": "CTV",
    "dazn": "DAZN",
    "discoveryplus": "DSCP",
    "disney": "DSNP",
    "disneynow": "DNOW",
    "disneyplus": "DSNP",
    "espn": "ESPN",
    "fandango": "VUDU",
    "francetv": "FTV",
    "friday": "FRDY",
    "globoplay": "GLBP",
    "hami": "HAMI",
    "hbomax": "HMAX",
    "hoopla": "HPLA",
    "hulu": "HULU",
    "iqiyi": "iQ",
    "itv": "ITVX",
    "itvx": "ITVX",
    "ivi": "IVI",
    "jiohotstar": "JHS",
    "joyn": "JOYN",
    "kanopy": "KNPY",
    "kayo": "KAYO",
    "kinopoisk": "KP",
    "m6": "M6",
    "magentatv": "MGTV",
    "max": "HMAX",
    "mediaset_es": "MSET",
    "meliplay": "MELI",
    "mgm": "MGM",
    "molotov": "MLTV",
    "moviesanywhere": "MA",
    "movistar": "MVST",
    "mubi": "MUBI",
    "my5": "MY5",
    "myvideo": "MYVD",
    "nbc": "NBC",
    "netflix": "NF",
    "nine": "9NOW",
    "nlziet": "NLZ",
    "novela": "NVLA",
    "novelaplay": "NVLA",
    "nowplayer": "NOWP",
    "nowtv": "NOW",
    "npo": "NPO",
    "okko": "OKKO",
    "osn": "OSN",
    "paramount": "PMTP",
    "paramountplus": "PMTP",
    "peacock": "PCOK",
    "plutotv": "PLUTO",
    "ptsplus": "PTSP",
    "raiplay": "RAI",
    "roku": "ROKU",
    "rtlplus": "RTL",
    "rtve": "RTVE",
    "sbs": "SBS",
    "sevenplus": "7PLUS",
    "shahid": "SHHD",
    "shudder": "SHDR",
    "skyshowtime": "SKST",
    "sling": "SLING",
    "sonyliv": "SLIV",
    "sooka": "SOOKA",
    "spotify": "SPOT",
    "stan": "STAN",
    "starz": "STRZ",
    "stctv": "STCTV",
    "tenplay": "10P",
    "tf1": "TF1",
    "tod": "TOD",
    "tubi": "TUBI",
    "tving": "TVING",
    "tvnz": "TVNZ",
    "udemy": "UDEMY",
    "unext": "UNEXT",
    "viaplay": "VPLY",
    "videoland": "VDL",
    "viki": "VIKI",
    "viu": "VIU",
    "vix": "VIX",
    "voyo": "VOYO",
    "vudu": "VUDU",
    "wavve": "WAVVE",
    "wetv": "WETV",
    "wowow": "WOWOW",
    "yango": "YANGO",
    "youku": "YK",
    "ysp": "YSP",
    "zdf": "ZDF",
    "zee5": "ZEE5",
}


def resolve_service_tag(service: str, explicit_tag: str = "") -> str:
    """Resolve a canonical non-empty service tag for ``mediaexport``."""
    if explicit_tag and explicit_tag.strip():
        return explicit_tag.strip()
    raw = str(service or "").strip()
    lowered = raw.casefold()
    base = lowered.removeprefix("remote_")
    if base in _SERVICE_TAGS:
        return _SERVICE_TAGS[base]
    try:
        from .. import services as _services

        for candidate in (raw, base):
            if not candidate:
                continue
            cls = _services.registry.for_id(candidate)
            if cls is not None:
                tag = str(getattr(cls, "TAG", "") or "").strip()
                if tag:
                    return tag
    except Exception:  # noqa: BLE001 - registry lookup is optional
        pass
    return (base or lowered or "unidl").upper()


def _http_url(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    scheme = urlsplit(text).scheme.lower()
    return text if scheme in {"http", "https"} else ""


def _cdn_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep only allowlisted CDN headers per the ``mediaexport`` specification."""
    if not isinstance(headers, Mapping):
        return {}
    return {
        str(k): str(v)
        for k, v in headers.items()
        if v is not None and str(k).casefold() in _CDN_HEADERS
    }


def _normalize_kid(value: Any) -> str:
    text = str(value or "").strip().strip("{}").replace("-", "").lower()
    if _HEX_128_RE.fullmatch(text) and text.strip("0"):
        return text
    return ""


def _normalize_key(value: Any) -> str:
    text = str(value or "").strip().replace("-", "").lower()
    return text if _HEX_128_RE.fullmatch(text) else ""


def _normalize_kids(values: Any) -> list[str]:
    if not values:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, Iterable):
        return []
    out: list[str] = []
    for item in values:
        kid = _normalize_kid(item)
        if kid and kid not in out:
            out.append(kid)
    return out


def _guess_manifest_type(url: str, hint: str = "") -> str:
    normalized_hint = str(hint or "").strip().lower()
    if normalized_hint in {"dash", "hls", "ism"}:
        return normalized_hint
    path = url.split("?", 1)[0].lower()
    if path.endswith(".mpd"):
        return "dash"
    if path.endswith((".m3u8", ".m3u")):
        return "hls"
    if path.endswith((".ism", ".isml", "/manifest")) or ".ism/" in path:
        return "ism"
    return ""


def _is_manifest_url(url: str) -> bool:
    path = url.split("?", 1)[0].lower()
    return path.endswith(_MANIFEST_URL_SUFFIXES) or ".ism/" in path or path.endswith("/manifest")


def _positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool) or value == "":
        return None
    try:
        parsed = int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


def _positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


def _parse_dimensions(resolution: Any, width: Any = None, height: Any = None) -> tuple[int | None, int | None]:
    w = _positive_int(width)
    h = _positive_int(height)
    if (w is None or h is None) and isinstance(resolution, str) and "x" in resolution.lower():
        raw_w, _, raw_h = resolution.lower().partition("x")
        w = w or _positive_int(raw_w)
        h = h or _positive_int(raw_h)
    return w, h


def _normalize_codec(raw: Any, media_type: str, extension: str = "") -> str:
    text = str(raw or "").strip()
    ext = str(extension or "").strip().lstrip(".").lower()
    if media_type == "video":
        if not text:
            return ""
        prefix = text.split(".", 1)[0].lower()
        if prefix in _VIDEO_RFC6381_PREFIXES:
            return text
        compact = re.sub(r"[^a-z0-9]+", "", text.lower())
        return {
            "hevc": "hevc",
            "h265": "hevc",
            "avc": "avc",
            "h264": "avc",
            "vvc": "vvc",
            "h266": "vvc",
            "vvc1": "vvc",
            "vvi1": "vvc",
            "av1": "av1",
            "vp9": "vp9",
            "vp8": "vp8",
            "vc1": "vc1",
            "lcevc": "lcevc",
        }.get(compact, text)
    if media_type == "audio":
        if not text:
            return ""
        prefix = text.split(".", 1)[0].lower()
        if prefix in _AUDIO_RFC6381_PREFIXES:
            return text
        compact = re.sub(r"[^a-z0-9+]+", "", text.lower())
        return {
            "eac3": "ec3",
            "ec3": "ec3",
            "dd+": "ec3",
            "ddp": "ec3",
            "ddplus": "ec3",
            "dolbydigitalplus": "ec3",
            "ac3": "ac3",
            "dd": "ac3",
            "dolbydigital": "ac3",
            "ac4": "ac4",
            "aac": "aac",
            "aaclc": "aac",
            "heaac": "aac",
            "xheaac": "aac",
            "usac": "aac",
            "opus": "opus",
            "vorbis": "ogg",
            "ogg": "ogg",
            "flac": "flac",
            "alac": "alac",
            "mp3": "mp3",
            "pcm": "pcm",
            "lpcm": "pcm",
            "dtshd": "dtshd",
            "dtshdma": "dtshd",
            "dtsx": "dtsx",
            "dts": "dts",
            "mpegh": "mpegh",
            "av3a": "av3a",
            "audiovivid": "av3a",
        }.get(compact, text)
    if media_type == "subtitle":
        for candidate in (text, ext):
            if not candidate:
                continue
            low = candidate.lower().strip()
            if low.startswith("stpp"):
                return "stpp"
            if low.startswith("wvtt"):
                return "wvtt"
            compact = re.sub(r"[^a-z0-9+]+", "", low)
            mapped = {
                "srt": "srt",
                "subrip": "srt",
                "vtt": "vtt",
                "webvtt": "vtt",
                "ttml": "ttml",
                "ttml+xml": "ttml",
                "dfxp": "ttml",
                "imsc1": "ttml",
                "xml": "ttml",
                "ass": "ass",
                "ssa": "ssa",
                "smi": "smi",
                "sami": "smi",
                "scc": "scc",
                "xscc": "scc",
                "sub": "sub",
                "microdvd": "sub",
                "mpl2": "mpl2",
                "tmp": "tmp",
            }.get(compact)
            if mapped:
                return mapped
        return text or ext
    return text


def _normalize_range(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    compact = re.sub(r"[^a-z0-9+]+", "", text)
    return {
        "sdr": "sdr",
        "hlg": "hlg",
        "hdr": "hdr10",
        "hdr10": "hdr10",
        "pq": "hdr10",
        "hdr10+": "hdr10p",
        "hdr10p": "hdr10p",
        "hdr10plus": "hdr10p",
        "hdrvivid": "vivid",
        "vivid": "vivid",
        "dv+hdr10+": "dv",
        "dv+hdr10": "dv",
        "dv+hlg": "dv",
        "dv": "dv",
        "dovi": "dv",
        "dolbyvision": "dv",
        "hybrid": "hybrid",
    }.get(compact, "")


def _unique_track_id(
    candidates: Iterable[Any],
    media_type: str,
    seed_parts: Sequence[Any],
    seen: set[str],
) -> str:
    """Return a guaranteed non-empty, unique, stable track ID within a title."""
    base = ""
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text:
            base = text
            break
    if not base:
        material = "\0".join(str(part or "") for part in seed_parts).encode("utf-8", errors="replace")
        prefix = {"video": "vid", "audio": "aud", "subtitle": "sub"}.get(media_type, "trk")
        base = f"{prefix}-{sha256(material).hexdigest()[:10]}"
    track_id = base
    suffix = 2
    while track_id in seen:
        track_id = f"{base}-{suffix}"
        suffix += 1
    seen.add(track_id)
    return track_id


def _canonical_media_type(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"video", "vid"}:
        return "video"
    if raw in {"audio", "aud"}:
        return "audio"
    if raw in {"subtitle", "subtitles", "sub", "text"}:
        return "subtitle"
    return ""


def _subtitle_flags(stream: Any) -> tuple[bool, bool, bool]:
    from ..downloader.models import subtitle_flags

    flags = subtitle_flags(stream)
    return "sdh" in flags, "forced" in flags, "cc" in flags


def _audio_descriptive(stream: Any) -> bool:
    extra = stream.extra if isinstance(getattr(stream, "extra", None), dict) else {}
    raw = extra.get("raw") if isinstance(extra.get("raw"), dict) else {}
    if any(
        bool(extra.get(k) or raw.get(k))
        for k in ("descriptive", "description", "audio_description")
    ):
        return True
    role_blob = " ".join(
        str(item or "")
        for item in (getattr(stream, "role", None), getattr(stream, "name", None))
    ).lower()
    return "description" in role_blob or "descriptive" in role_blob


def _stream_is_whole_file(stream: Any) -> bool:
    if getattr(stream, "is_live", False):
        return False
    url = _http_url(getattr(stream, "url", ""))
    if not url or _is_manifest_url(url):
        return False
    if getattr(stream, "manifest_type", "") not in {"json", "direct", "file", "service"}:
        return False
    segments = getattr(stream, "segments", None) or []
    if not segments:
        return True
    if len(segments) != 1:
        return False
    seg = segments[0]
    return (
        str(getattr(seg, "url", "") or "") == url
        and getattr(seg, "index", 0) in (0, None)
        and not getattr(seg, "byte_range", None)
    )


def track_rows_from_streams(
    streams: Sequence[Any],
    *,
    selected_ids: set[int] | None = None,
    default_headers: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build structured ``mediaexport`` track rows with unique IDs from ``StreamInfo`` objects."""
    from ..downloader import api as dl_api

    selected = selected_ids or set()
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for stream in streams:
        media_type = _canonical_media_type(getattr(stream, "media_type", ""))
        if not media_type:
            continue
        extra = stream.extra if isinstance(getattr(stream, "extra", None), dict) else {}
        raw = extra.get("raw") if isinstance(extra.get("raw"), dict) else {}
        url = _http_url(extra.get("subtitle_reference_url") or getattr(stream, "url", ""))
        url_base = url.split("?", 1)[0] if url else ""
        is_sidecar = media_type == "subtitle" and bool(
            extra.get("service_sidecar") == "subtitle"
            or extra.get("subtitle_reference_url")
            or extra.get("portable_subtitle_reference")
        )
        is_direct_file = _stream_is_whole_file(stream)

        raw_id = getattr(stream, "id", None) or raw.get("id")
        group_id = getattr(stream, "group_id", None)
        track_id = _unique_track_id(
            (raw_id, group_id),
            media_type,
            (
                media_type,
                getattr(stream, "language", ""),
                getattr(stream, "codecs", ""),
                getattr(stream, "resolution", ""),
                getattr(stream, "bandwidth", ""),
                getattr(stream, "channels", ""),
                getattr(stream, "role", ""),
                url_base,
            ),
            seen,
        )

        codec = _normalize_codec(
            getattr(stream, "codecs", None) or raw.get("codec") or raw.get("codecs") or raw.get("format"),
            media_type,
            extension=str(getattr(stream, "extension", "") or ""),
        )
        language = str(getattr(stream, "language", "") or "").strip()
        if language.casefold() == "und":
            language = ""
        bitrate = _positive_int(getattr(stream, "bandwidth", None) or raw.get("bitrate"))

        try:
            kids = _normalize_kids(dl_api.stream_key_ids(stream))
        except Exception:  # noqa: BLE001
            kids = _normalize_kids(extra.get("key_ids") or ([extra.get("kid")] if extra.get("kid") else []))

        row: dict[str, Any] = {
            "id": track_id,
            "type": media_type,
        }
        if codec:
            row["codec"] = codec
        if language:
            row["language"] = language
        if bitrate is not None:
            row["bitrate"] = bitrate

        if media_type == "video":
            width, height = _parse_dimensions(
                getattr(stream, "resolution", None),
                raw.get("width"),
                raw.get("height"),
            )
            if width is not None:
                row["width"] = width
            if height is not None:
                row["height"] = height
            fps = _positive_float(getattr(stream, "frame_rate", None) or raw.get("fps"))
            if fps is not None:
                row["fps"] = fps
            vrange = _normalize_range(getattr(stream, "video_range", None) or raw.get("video_range") or raw.get("range"))
            if vrange:
                row["range"] = vrange
            if getattr(stream, "is_3d", False):
                row["stereo"] = True
        elif media_type == "audio":
            channels = str(getattr(stream, "channels", "") or raw.get("channels") or "").strip()
            if channels:
                row["channels"] = channels
            if _flag(extra.get("audio_atmos")) or _flag(raw.get("audio_atmos")) or _flag(raw.get("atmos")):
                row["atmos"] = True
            if _audio_descriptive(stream):
                row["descriptive"] = True
        elif media_type == "subtitle":
            sdh, forced, cc = _subtitle_flags(stream)
            if sdh:
                row["sdh"] = True
            if forced:
                row["forced"] = True
            if cc:
                row["cc"] = True

        if id(stream) in selected:
            row["selected"] = True
        if kids:
            row["kids"] = kids

        # Preserve direct/sidecar metadata internally via non-serialized helpers
        # so finalize_mediaexport_tracks can emit ``url`` only where valid.
        merged_headers = _cdn_headers(default_headers)
        for hdr_source in (raw.get("headers"), extra.get("_unidl_source_headers"), extra.get("_unidl_subtitle_headers")):
            if isinstance(hdr_source, Mapping):
                merged_headers.update(_cdn_headers(hdr_source))

        row["_meta"] = {
            "url": url,
            "sidecar": is_sidecar,
            "direct_file": is_direct_file,
            "encrypted": bool(getattr(stream, "encrypted", False)),
            "original": bool(
                extra.get("is_original")
                or extra.get("original")
                or extra.get("subtitle_original")
                or raw.get("is_original")
            ),
            "headers": merged_headers,
        }
        rows.append(row)
    return rows


def _json_track_is_whole_file(tr: Mapping[str, Any]) -> bool:
    if tr.get("is_live"):
        return False
    url = _http_url(tr.get("url"))
    if not url or _is_manifest_url(url):
        return False
    segments = tr.get("segments") or []
    if not segments:
        return True
    if not isinstance(segments, list) or len(segments) != 1 or not isinstance(segments[0], Mapping):
        return False
    seg = segments[0]
    return (
        str(seg.get("url") or "") == url
        and seg.get("index") in (0, None)
        and not seg.get("byte_range")
        and not seg.get("key_uri")
        and not seg.get("data_base64")
    )


def _rows_from_json_document(
    document: Mapping[str, Any],
    *,
    default_headers: Mapping[str, Any] | None,
    seen: set[str],
    depth: int = 0,
) -> list[dict[str, Any]]:
    if depth >= 10 or not isinstance(document, Mapping):
        return []
    rows: list[dict[str, Any]] = []
    if BUNDLE_MARKER in document:
        for source in document.get("sources") or []:
            if not isinstance(source, Mapping):
                continue
            if source.get("type") == "json" and isinstance(source.get("document"), Mapping):
                src_headers = {**dict(default_headers or {}), **(source.get("headers") or {})}
                rows.extend(
                    _rows_from_json_document(
                        source["document"],
                        default_headers=src_headers,
                        seen=seen,
                        depth=depth + 1,
                    )
                )
        for sub in document.get("subtitle_sources") or []:
            if not isinstance(sub, Mapping):
                continue
            row = _row_from_subtitle_source(sub, default_headers=default_headers, seen=seen)
            if row is not None:
                rows.append(row)
        return rows

    typed_groups: list[tuple[str, Any]] = [
        ("video", document.get("video_tracks")),
        ("audio", document.get("audio_tracks")),
        ("subtitle", document.get("subtitle_tracks")),
    ]
    if isinstance(document.get("tracks"), list):
        for item in document["tracks"]:
            if isinstance(item, Mapping):
                kind = _canonical_media_type(item.get("kind") or item.get("type") or item.get("media_type"))
                if kind:
                    typed_groups.append((kind, [item]))

    for media_type, group in typed_groups:
        if not isinstance(group, list):
            continue
        for tr in group:
            if not isinstance(tr, Mapping):
                continue
            url = _http_url(tr.get("url"))
            url_base = url.split("?", 1)[0] if url else ""
            track_id = _unique_track_id(
                (tr.get("id"), tr.get("group_id")),
                media_type,
                (
                    media_type,
                    tr.get("language"),
                    tr.get("codec") or tr.get("codecs"),
                    tr.get("resolution") or f"{tr.get('width') or ''}x{tr.get('height') or ''}",
                    tr.get("bitrate") or tr.get("bandwidth"),
                    tr.get("channels"),
                    url_base,
                ),
                seen,
            )
            codec = _normalize_codec(
                tr.get("codecs") or tr.get("codec") or tr.get("format"),
                media_type,
                extension=str(tr.get("extension") or ""),
            )
            language = str(tr.get("language") or "").strip()
            if language.casefold() == "und":
                language = ""
            bitrate = _positive_int(tr.get("bandwidth") or tr.get("bitrate"))
            kids = _normalize_kids(
                tr.get("key_ids")
                or tr.get("kids")
                or ([tr["kid"]] if tr.get("kid") else [])
                or ([tr["key_id"]] if tr.get("key_id") else [])
            )

            row: dict[str, Any] = {"id": track_id, "type": media_type}
            if codec:
                row["codec"] = codec
            if language:
                row["language"] = language
            if bitrate is not None:
                row["bitrate"] = bitrate

            if media_type == "video":
                width, height = _parse_dimensions(tr.get("resolution"), tr.get("width"), tr.get("height"))
                if width is not None:
                    row["width"] = width
                if height is not None:
                    row["height"] = height
                fps = _positive_float(tr.get("frame_rate") or tr.get("fps"))
                if fps is not None:
                    row["fps"] = fps
                vrange = _normalize_range(tr.get("video_range") or tr.get("range"))
                if vrange:
                    row["range"] = vrange
                if tr.get("is_3d") or tr.get("stereo"):
                    row["stereo"] = True
            elif media_type == "audio":
                channels = str(tr.get("channels") or "").strip()
                if channels:
                    row["channels"] = channels
                if _flag(tr.get("audio_atmos")) or _flag(tr.get("atmos")):
                    row["atmos"] = True
                if _flag(tr.get("descriptive")) or _flag(tr.get("audio_description")):
                    row["descriptive"] = True
            elif media_type == "subtitle":
                kind_label = str(tr.get("subtitle_kind") or tr.get("kind") or "").lower()
                if _flag(tr.get("sdh")) or kind_label == "sdh":
                    row["sdh"] = True
                if _flag(tr.get("forced")) or _flag(tr.get("forced_track")) or kind_label == "forced":
                    row["forced"] = True
                if _flag(tr.get("cc")) or _flag(tr.get("closed_captions")) or kind_label == "cc":
                    row["cc"] = True

            if kids:
                row["kids"] = kids

            headers = _cdn_headers(default_headers)
            if isinstance(tr.get("headers"), Mapping):
                headers.update(_cdn_headers(tr["headers"]))
            row["_meta"] = {
                "url": url,
                "sidecar": media_type == "subtitle" and bool(url) and not _is_manifest_url(url),
                "direct_file": _json_track_is_whole_file(tr),
                "encrypted": bool(tr.get("encrypted") or kids),
                "original": bool(tr.get("is_original") or tr.get("original") or tr.get("subtitle_original")),
                "headers": headers,
            }
            rows.append(row)
    return rows


def _row_from_subtitle_source(
    sub: Mapping[str, Any],
    *,
    default_headers: Mapping[str, Any] | None,
    seen: set[str],
) -> dict[str, Any] | None:
    url = _http_url(sub.get("url"))
    if not url or _is_manifest_url(url):
        return None
    language = str(sub.get("language") or "").strip()
    if language.casefold() == "und":
        language = ""
    kind_label = str(sub.get("kind") or "normal").strip().lower()
    suffix = Path(urlsplit(url).path).suffix.lower().lstrip(".")
    codec = _normalize_codec(sub.get("format") or suffix, "subtitle", extension=suffix)
    track_id = _unique_track_id(
        (sub.get("id"),),
        "subtitle",
        ("subtitle", language, kind_label, url.split("?", 1)[0]),
        seen,
    )
    row: dict[str, Any] = {"id": track_id, "type": "subtitle"}
    if codec:
        row["codec"] = codec
    if language:
        row["language"] = language
    if kind_label == "sdh":
        row["sdh"] = True
    elif kind_label == "forced":
        row["forced"] = True
    elif kind_label == "cc":
        row["cc"] = True
    if sub.get("selected"):
        row["selected"] = True
    headers = _cdn_headers(default_headers)
    if isinstance(sub.get("headers"), Mapping):
        headers.update(_cdn_headers(sub["headers"]))
    row["_meta"] = {
        "url": url,
        "sidecar": True,
        "direct_file": True,
        "encrypted": False,
        "original": bool(sub.get("original")),
        "headers": headers,
    }
    return row


def _collect_bundle_sources(
    document: Mapping[str, Any],
    default_headers: Mapping[str, Any],
    *,
    references: list[tuple[str, dict[str, str], str, list[str] | None]],
    subtitle_sources: list[Mapping[str, Any]],
    depth: int = 0,
) -> None:
    if depth >= 10 or not isinstance(document, Mapping):
        return
    if BUNDLE_MARKER not in document:
        return
    for sub in document.get("subtitle_sources") or []:
        if isinstance(sub, Mapping):
            subtitle_sources.append(sub)
    for record in document.get("sources") or []:
        if not isinstance(record, Mapping):
            continue
        rec_type = str(record.get("type") or "").strip().lower()
        rec_headers = {**dict(default_headers), **(record.get("headers") or {})}
        if rec_type == "reference":
            url = _http_url(record.get("url"))
            if url:
                references.append((url, _cdn_headers(rec_headers), "", record.get("content_periods")))
        elif rec_type == "json" and isinstance(record.get("document"), Mapping):
            _collect_bundle_sources(
                record["document"],
                rec_headers,
                references=references,
                subtitle_sources=subtitle_sources,
                depth=depth + 1,
            )


def _extract_manifests(entry: Any) -> tuple[list[dict[str, Any]], list[Mapping[str, Any]]]:
    """Extract shareable ``mediaexport`` manifest objects and sidecar subtitle sources."""
    raw_refs: list[tuple[str, dict[str, str], str, list[str] | None]] = []
    subtitle_sources: list[Mapping[str, Any]] = []
    entry_cdn = _cdn_headers(getattr(entry, "headers", None))

    primary_url = str(getattr(entry, "manifest_url", "") or "").strip()
    base_url = _http_url(getattr(entry, "manifest_base_url", ""))
    if primary_url:
        shareable = _http_url(primary_url) or base_url
        if shareable:
            raw_refs.append((shareable, entry_cdn, "", None))
        for alt in getattr(entry, "alternate_manifest_urls", ()) or ():
            alt_url = _http_url(alt)
            if alt_url:
                raw_refs.append((alt_url, entry_cdn, "", None))
    elif isinstance(getattr(entry, "json_manifest", None), Mapping):
        jm = entry.json_manifest
        if BUNDLE_MARKER in jm:
            _collect_bundle_sources(
                jm,
                getattr(entry, "headers", None) or {},
                references=raw_refs,
                subtitle_sources=subtitle_sources,
            )

    manifests: list[dict[str, Any]] = []
    seen_refs = set()
    for url, headers, hint, periods in raw_refs:
        identity = (url, tuple(sorted(headers.items())), tuple(periods or ()))
        if identity in seen_refs:
            continue
        seen_refs.add(identity)
        item: dict[str, Any] = {"url": url}
        mtype = _guess_manifest_type(url, hint)
        if mtype:
            item["type"] = mtype
        if periods:
            item.update(type="dash", content_periods=list(periods))
        item["role"] = "primary" if not manifests else "extra"
        if headers:
            item["headers"] = dict(headers)
        manifests.append(item)
    return manifests, subtitle_sources


def _mediaexport_title_kind(title: Any) -> str:
    kind_val = (
        title.kind.value
        if isinstance(getattr(title, "kind", None), TitleKind)
        else str(getattr(title, "kind", "") or "movie")
    ).strip().lower()
    if kind_val in {"movie", "episode", "song", "clip"}:
        return kind_val
    if kind_val == "track":
        return "song"
    if kind_val == "extra":
        return "clip"
    return "movie"


def _infer_title_language(title: Any, raw_rows: Sequence[Mapping[str, Any]]) -> str:
    explicit = str(getattr(title, "language", "") or "").strip()
    if explicit and explicit.casefold() != "und":
        return explicit
    # Fall back to an original-language track, or an audio/video track, so
    # Unshackle's manifest parsers have a valid Title.language without ever
    # mislabelling a title from an arbitrary alphabetical subtitle track.
    candidates: list[tuple[int, str]] = []
    for row in raw_rows:
        lang = str(row.get("language") or "").strip()
        if not lang or lang.casefold() == "und":
            continue
        meta = row.get("_meta") if isinstance(row.get("_meta"), Mapping) else {}
        media_type = row.get("type")
        is_orig = bool(meta.get("original"))
        if media_type == "audio" and is_orig:
            priority = 0
        elif media_type == "video" and is_orig:
            priority = 1
        elif media_type == "subtitle" and is_orig:
            priority = 2
        elif media_type == "audio":
            priority = 3
        elif media_type == "video":
            priority = 4
        else:
            continue
        candidates.append((priority, lang))
    if not candidates:
        return ""
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _finalize_tracks(
    raw_rows: list[dict[str, Any]],
    subtitle_sources: list[Mapping[str, Any]],
    *,
    has_manifests: bool,
    keys_map: dict[str, str],
    default_headers: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    existing_sidecar_urls: set[str] = set()
    normalized_rows: list[dict[str, Any]] = []

    for row in raw_rows:
        has_meta = isinstance(row.get("_meta"), Mapping)
        meta = row.get("_meta") if has_meta else {}
        media_type = _canonical_media_type(row.get("type"))
        if not media_type:
            continue
        clean = {k: v for k, v in row.items() if k != "_meta" and v not in (None, "", [], {})}
        track_id = _unique_track_id(
            (clean.get("id"),),
            media_type,
            (media_type, clean.get("language"), clean.get("codec"), meta.get("url") or clean.get("url")),
            seen_ids,
        )
        clean["id"] = track_id
        clean["type"] = media_type
        if "kids" in clean:
            kids = _normalize_kids(clean["kids"])
            if kids:
                clean["kids"] = kids
            else:
                clean.pop("kids", None)

        url = _http_url(meta.get("url") or clean.get("url"))
        is_sidecar = bool(meta.get("sidecar")) if has_meta else bool(url and not _is_manifest_url(url) and has_manifests)
        is_direct = bool(meta.get("direct_file")) if has_meta else bool(url and not _is_manifest_url(url) and not has_manifests)
        headers = _cdn_headers(meta.get("headers") or clean.get("headers"))

        if has_manifests:
            # In mediaexport v1, a row with ``url`` alongside ``manifests[]`` is
            # a side-load. Keep ``url`` only on true sidecars, never manifest tracks.
            clean.pop("url", None)
            clean.pop("headers", None)
            if is_sidecar and url and not _is_manifest_url(url):
                clean["url"] = url
                existing_sidecar_urls.add(url)
                if headers:
                    clean["headers"] = headers
        else:
            # No top-level manifest: only whole-file URL rows are playable.
            if not (url and (is_direct or is_sidecar) and not _is_manifest_url(url)):
                clean.pop("url", None)
                clean.pop("headers", None)
            else:
                clean["url"] = url
                if bool(meta.get("encrypted")):
                    clean["encrypted"] = True
                if is_sidecar:
                    existing_sidecar_urls.add(url)
                if headers:
                    clean["headers"] = headers

        normalized_rows.append(
            {
                "_encrypted": bool(meta.get("encrypted")),
                "row": clean,
            }
        )

    # Append any subtitle_sources not already represented as sidecar rows.
    for sub in subtitle_sources:
        url = _http_url(sub.get("url"))
        if not url or url in existing_sidecar_urls:
            continue
        row = _row_from_subtitle_source(sub, default_headers=default_headers, seen=seen_ids)
        if row is None:
            continue
        meta = row.pop("_meta", {})
        clean = {k: v for k, v in row.items() if v not in (None, "", [], {})}
        clean["url"] = url
        headers = _cdn_headers(meta.get("headers"))
        if headers:
            clean["headers"] = headers
        existing_sidecar_urls.add(url)
        normalized_rows.append({"_encrypted": False, "row": clean})

    # Unshackle's ImportService treats any direct-file Video/Audio row without
    # ``kids`` as clear whenever ANY other row in the title lists ``kids``.
    # Ensure encrypted direct-file video/audio rows never drop their encryption.
    if not has_manifests and keys_map:
        direct_rows = [item for item in normalized_rows if item["row"].get("url")]
        any_row_kids = any(item["row"].get("kids") for item in direct_rows)
        if any_row_kids:
            title_kids = list(keys_map.keys())
            for item in direct_rows:
                row = item["row"]
                if (
                    item["_encrypted"]
                    and row.get("type") in {"video", "audio"}
                    and not row.get("kids")
                ):
                    row["kids"] = list(title_kids)

    return [item["row"] for item in normalized_rows]


def _parse_generator(app: str) -> dict[str, str]:
    text = str(app or "").strip()
    if not text:
        return {"app": "unidl"}
    parts = text.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "unidl":
        return {"app": "unidl", "version": parts[1].strip()}
    return {"app": text}


def _entry_keys_map(entry: Any, global_keys: dict[str, str]) -> dict[str, str]:
    keys_map: dict[str, str] = {}
    for pair in getattr(entry, "keys", ()) or ():
        raw_kid, sep, raw_key = str(pair).partition(":")
        if not sep:
            continue
        kid = _normalize_kid(raw_kid)
        key = _normalize_key(raw_key)
        if not kid or not key:
            continue
        existing = global_keys.get(kid)
        if existing is not None and existing != key:
            continue
        global_keys.setdefault(kid, key)
        keys_map.setdefault(kid, key)
    return keys_map


def _entry_drm_list(entry: Any) -> list[dict[str, Any]]:
    system = str(getattr(entry, "drm_system", "") or "").strip().lower()
    if system == "clearkeycenc":
        system = "clearkey"
    if system not in _SHARED_DRM_SYSTEMS:
        return []
    item: dict[str, Any] = {"system": system}
    pssh = str(getattr(entry, "pssh", "") or "").strip()
    wrm = str(getattr(entry, "wrm_header", "") or "").strip()
    if pssh:
        item["pssh"] = pssh
    if wrm:
        item["wrm_header"] = wrm
    return [item]


def _entry_chapters(entry: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for chapter in getattr(entry, "chapters", ()) or ():
        doc = chapter.as_document()
        start = doc.get("start_ms")
        if start is None:
            continue
        try:
            row: dict[str, Any] = {"start_ms": int(start)}
        except (TypeError, ValueError):
            continue
        if doc.get("end_ms") is not None:
            try:
                row["end_ms"] = int(doc["end_ms"])
            except (TypeError, ValueError):
                pass
        if doc.get("title"):
            row["title"] = str(doc["title"])
        if doc.get("kind"):
            row["kind"] = str(doc["kind"])
        out.append(row)
    return out


def build_mediaexport_document(document: Any, *, native_version: int) -> dict[str, Any]:
    """Serialize a UniDL ``Document`` as a ``mediaexport`` v1 JSON object."""
    service_id = str(getattr(document, "service", "") or "").strip()
    service_name = str(getattr(document, "service_name", "") or "").strip()
    service_tag = resolve_service_tag(service_id, str(getattr(document, "service_tag", "") or ""))
    created = str(getattr(document, "created", "") or "").strip() or datetime.now().isoformat(timespec="seconds")
    app = str(getattr(document, "app", "") or "").strip()

    global_keys: dict[str, str] = {}
    seen_title_ids: set[str] = set()
    titles_out: list[dict[str, Any]] = []

    for index, entry in enumerate(getattr(document, "entries", ()) or (), start=1):
        # Validate and construct the lossless UniDL entry payload first so
        # source_manifest() enforces all UniDL export invariants before writing.
        if getattr(entry, "import_sources", None):
            entry = entry._bundled_import()
        native_entry_doc = entry.as_document()
        x_unidl: dict[str, Any] = {
            "version": native_version,
            **({"service": service_id} if service_id else {}),
            **({"service_name": service_name} if service_name else {}),
            **({"app": app} if app else {}),
            **native_entry_doc,
        }

        title = getattr(entry, "title", None)
        raw_tid = str(getattr(title, "id", "") or "").strip() if title is not None else ""
        base_tid = raw_tid or f"title-{index}"
        tid = base_tid
        suffix = 2
        while tid in seen_title_ids:
            tid = f"{base_tid}-{suffix}"
            suffix += 1
        seen_title_ids.add(tid)

        kind = _mediaexport_title_kind(title) if title is not None else "movie"
        title_name = str(getattr(title, "name", "") or "").strip() if title is not None else ""
        episode_name = str(getattr(title, "episode_name", "") or "").strip() if title is not None else ""
        save_name = str(getattr(entry, "save_name", "") or "").strip()

        manifests, bundle_subtitles = _extract_manifests(entry)
        keys_map = _entry_keys_map(entry, global_keys)
        drm_list = _entry_drm_list(entry)
        chapters = _entry_chapters(entry)

        if getattr(entry, "track_rows", None):
            raw_rows = [dict(row) for row in entry.track_rows]
        elif isinstance(getattr(entry, "json_manifest", None), Mapping):
            raw_rows = _rows_from_json_document(
                entry.json_manifest,
                default_headers=getattr(entry, "headers", None),
                seen=set(),
            )
        else:
            raw_rows = []

        language = _infer_title_language(title, raw_rows)
        final_tracks = _finalize_tracks(
            raw_rows,
            bundle_subtitles,
            has_manifests=bool(manifests),
            keys_map=keys_map,
            default_headers=getattr(entry, "headers", None),
        )

        title_doc: dict[str, Any] = {
            "id": tid,
            "kind": kind,
            "title": (episode_name or title_name or save_name or tid) if kind == "episode" else (title_name or save_name or tid),
        }
        if kind == "episode" and title_name:
            title_doc["series"] = title_name
        if title is not None:
            if isinstance(getattr(title, "season", None), int):
                title_doc["season"] = title.season
            if isinstance(getattr(title, "episode", None), int):
                title_doc["episode"] = title.episode
            year_int = _positive_int(getattr(title, "year", None))
            if year_int is not None:
                title_doc["year"] = year_int
            if language:
                title_doc["language"] = language
            if getattr(title, "artist", None):
                title_doc["artist"] = str(title.artist)
            if getattr(title, "album", None):
                title_doc["album"] = str(title.album)
            if isinstance(getattr(title, "track_number", None), int):
                title_doc["track_number"] = title.track_number
        elif language:
            title_doc["language"] = language

        if save_name:
            title_doc["release_name"] = save_name
        if manifests:
            title_doc["manifests"] = manifests
        if drm_list:
            title_doc["drm"] = drm_list
        if keys_map:
            title_doc["keys"] = keys_map
        if chapters:
            title_doc["chapters"] = chapters
        if final_tracks:
            title_doc["tracks"] = final_tracks
        if not manifests and not any(
            row.get("url") and row.get("type") in {"video", "audio"} for row in final_tracks
        ):
            # Inline-only manifest (for example, UniDL media-manifest export mode
            # without remote URLs). Mark with ``crit`` so mediaexport/Unshackle
            # skips it cleanly instead of failing the file, while UniDL restores
            # the full native entry from ``x-unidl``.
            title_doc["crit"] = ["inline-manifests"]
        title_doc["x-unidl"] = x_unidl
        titles_out.append(title_doc)

    service_obj: dict[str, str] = {"tag": service_tag}
    if service_name:
        service_obj["name"] = service_name
    return {
        "kind": MEDIAEXPORT_KIND,
        "version": MEDIAEXPORT_VERSION,
        "generator": _parse_generator(app),
        "created": created,
        "service": service_obj,
        "titles": titles_out + [row for row, _ in getattr(document, "refused", ())],
    }


# ---------------------------------------------------------------------------
# Third-party export readers (mediaexport v1, Unshackle v2, legacy schemas)
# ---------------------------------------------------------------------------

UNSHACKLE_V2 = "unshackle-v2"
UNSHACKLE_LEGACY_TRACKS = "unshackle-legacy-tracks"
UNSHACKLE_LEGACY_SERIES = "unshackle-legacy-series"
MEDIAEXPORT = "mediaexport"

_HEX_128 = re.compile(r"[0-9a-f]{32}", re.IGNORECASE)
_MANIFEST_SUFFIXES = {
    ".mpd": "DASH",
    ".m3u": "HLS",
    ".m3u8": "HLS",
    ".ism": "ISM",
}
_DIRECT_SUFFIXES = {
    ".aac",
    ".ac3",
    ".ass",
    ".ec3",
    ".eac3",
    ".m4a",
    ".m4s",
    ".mka",
    ".mkv",
    ".mp3",
    ".mp4",
    ".ogg",
    ".opus",
    ".srt",
    ".ssa",
    ".ttml",
    ".vtt",
    ".webm",
}
_EPISODE_MARKER = re.compile(r"(?i)(?<![A-Za-z0-9])S(?P<season>\d{1,3})E(?P<episode>\d{1,4})(?!\d)")
_YEAR_MARKER = re.compile(r"(?:\(|\b)(?P<year>(?:19|20)\d{2})(?:\)|\b)")


def load(raw: Mapping[str, Any]):
    """Recognize and convert one supported non-UniDL export document."""
    from .exports import ExportError

    if _looks_like_mediaexport(raw):
        return _load_mediaexport(raw)
    if _looks_like_unshackle_v2(raw):
        return _load_unshackle_v2(raw)
    if _looks_like_unshackle_legacy_series(raw):
        return _load_unshackle_legacy_series(raw)
    if _looks_like_unshackle_legacy_tracks(raw):
        return _load_unshackle_legacy_tracks(raw)
    version = raw.get("version") if isinstance(raw, Mapping) else None
    raise ExportError(
        "not a supported export"
        " (third-party readers: mediaexport, Unshackle v2 and legacy track/series exports; "
        f"document version: {version!r})"
    )


def _looks_like_mediaexport(raw: Mapping[str, Any]) -> bool:
    return raw.get("kind") == "mediaexport"


def supported_titles(titles, *, native: bool):
    """Validate the entire inventory, then isolate unsupported capabilities by title."""
    from .exports import ExportError

    seen = set()
    accepted, refused = [], []
    known = {"inline-manifests"} if native else set()
    for position, title in enumerate(titles, 1):
        if not isinstance(title, dict):
            raise ExportError(f"mediaexport title {position} is not an object")
        title_id = str(title.get("id") or f"title-{position}").strip()
        if title_id in seen:
            raise ExportError(f"mediaexport contains duplicate title id {title_id!r}")
        seen.add(title_id)
        if "crit" in title:
            critical = title["crit"]
            if (not isinstance(critical, list) or not critical or any(
                not isinstance(token, str) or not token.strip() or token in {"id", "kind", "crit"}
                for token in critical
            ) or len(set(critical)) != len(critical)):
                raise ExportError(f"mediaexport title {title_id!r} has invalid crit")
            unsupported = [token for token in critical if token not in known]
            if unsupported:
                reason = f"mediaexport title {title_id!r} requires unsupported field {unsupported[0]!r}"
                refused.append((title, reason))
                continue
        accepted.append(title)
    if not accepted:
        raise ExportError(refused[0][1] if refused else "mediaexport has no titles in it")
    return accepted, refused


def _load_mediaexport(raw: Mapping[str, Any]):
    """Read the shared mediaexport v1 shape into the inert UniDL model.

    This adapter deliberately consumes only settled shared fields. In particular,
    it does not interpret HLS AES URI records or frozen ``segments`` inventories
    until their cross-tool download semantics are finalized.
    """
    from .exports import Document, ExportError

    version = raw.get("version")
    if type(version) is not int or version < 1:
        raise ExportError(f"mediaexport version must be an integer, got {version!r}")
    if version > 1:
        raise ExportError(f"mediaexport version {version} is newer than this build (1)")
    service = raw.get("service")
    if not isinstance(service, Mapping) or not str(service.get("tag") or "").strip():
        raise ExportError("mediaexport does not say which service it came from")
    titles = raw.get("titles")
    if not isinstance(titles, list) or not titles:
        raise ExportError("mediaexport has no titles in it")

    titles, refused = supported_titles(titles, native=False)
    entries = [_mediaexport_entry(title, position=index) for index, title in enumerate(titles, 1)]
    generator = raw.get("generator")
    return Document(
        service=str(service.get("tag")).strip(),
        service_name=str(service.get("name") or service.get("tag")).strip(),
        app=str(generator.get("app") or "mediaexport") if isinstance(generator, Mapping) else "mediaexport",
        refused=refused,
        created=str(raw.get("created") or ""),
        entries=entries,
        source_format=MEDIAEXPORT,
    )


def _mediaexport_entry(title: Mapping[str, Any], *, position: int):
    from .exports import Entry, ExportError

    title_id = str(title.get("id") or f"title-{position}").strip()
    kind = str(title.get("kind") or "movie").strip().casefold()
    if kind not in {"movie", "episode", "song", "clip"}:
        kind = "movie"
    title_kind = {"song": TitleKind.TRACK, "clip": TitleKind.CLIP}.get(kind)
    if title_kind is None:
        title_kind = TitleKind(kind)
    name = str(title.get("title") or "").strip()
    if not name:
        raise ExportError(f"mediaexport title {title_id!r} has no title")

    manifests: list[Mapping[str, Any]] = []
    raw_manifests = title.get("manifests") or []
    if not isinstance(raw_manifests, list):
        raise ExportError(f"mediaexport title {title_id!r} manifests must be a list")
    for manifest in raw_manifests:
        if not isinstance(manifest, Mapping) or not str(manifest.get("url") or "").strip():
            continue
        manifests.append(manifest)

    tracks = title.get("tracks") or []
    if not isinstance(tracks, list):
        raise ExportError(f"mediaexport title {title_id!r} tracks must be a list")
    # A row with a URL is executable only when its type is a side-load. Rows
    # without a URL remain informational and are intentionally not fabricated
    # into a source URL.
    track_docs: list[dict[str, Any]] = []
    for index, row in enumerate(tracks, start=1):
        if not isinstance(row, Mapping):
            continue
        url = _url(row.get("url"))
        if not url:
            continue
        media_type = str(row.get("type") or "").strip().casefold()
        if media_type not in {"video", "audio", "subtitle"}:
            continue
        document = dict(row)
        document.update(
            id=str(row.get("id") or f"track-{index}"),
            type=media_type,
            url=url,
            descriptor=_manifest_type(row.get("descriptor"), url),
        )
        track_docs.append(document)

    primary = next(
        (m for m in manifests if str(m.get("role") or "").casefold() == "primary"),
        next((m for m in manifests if str(m.get("role") or "").casefold() != "extra"), None),
    )
    if primary is None and manifests:
        primary = manifests[0]
    if primary is not None:
        manifests = [primary, *(item for item in manifests if item is not primary)]
    manifest_urls = [str(m["url"]).strip() for m in manifests]
    if primary is not None:
        primary_url = str(primary["url"]).strip()
        alternates = tuple(url for url in manifest_urls if url != primary_url)
    else:
        primary_url = ""
        alternates = ()

    # If there is no manifest, direct side-load rows are still a valid title.
    json_manifest = _json_manifest(
        Title(
            id=title_id,
            kind=title_kind,
            name=name,
            service="third-party",
        ),
        track_docs,
    ) if track_docs else None
    if not primary_url and json_manifest is None:
        raise ExportError(f"mediaexport title {title_id!r} has no downloadable manifest or track URL")

    # Keep Entry's URL inventory available for the picker. At playback bind
    # each manifest to its own headers, never to the primary CDN's context.
    json_plus_manifests = bool(json_manifest and primary_url)
    effective_primary_url = "" if json_plus_manifests else primary_url
    effective_alternates = tuple(manifest_urls) if json_plus_manifests else alternates
    records = []
    for manifest, url in zip(manifests, manifest_urls, strict=True):
        record = {"type": "reference", "url": url, "headers": _mediaexport_headers(manifest)}
        if "content_periods" in manifest:
            periods = manifest["content_periods"]
            if (_manifest_type(manifest.get("type"), url) != "DASH" or not isinstance(periods, list)
                    or not periods or not all(isinstance(p, str) and p.strip() for p in periods)):
                raise ExportError(f"mediaexport title {title_id!r} has invalid DASH content_periods")
            record["content_periods"] = list(periods)
        records.append(record)
    bundle = json_plus_manifests or len(records) > 1 or any("content_periods" in item for item in records)

    key_pairs = _mediaexport_keys(title.get("keys"), title_id=title_id)
    drm_system, pssh, wrm_header, protected = _mediaexport_drm(title.get("drm"), title_id=title_id)
    if protected and not key_pairs:
        note = "protected tracks contain no exported content key"
    else:
        note = ""
    note_parts = ["third-party export · generic downloader · no service login or license"]
    if note:
        note_parts.append(note)
    return Entry(
        save_name=str(title.get("release_name") or name),
        title=Title(
            id=title_id,
            kind=title_kind,
            name=str(title.get("series") or name) if kind == "episode" else name,
            episode_name=name if kind == "episode" else None,
            season=_optional_int(title.get("season")),
            episode=_optional_int(title.get("episode")),
            year=_optional_text(title.get("year")),
            language=_optional_text(title.get("language")),
            service="third-party",
        ),
        manifest_url=effective_primary_url,
        alternate_manifest_urls=effective_alternates,
        merge_manifests=json_plus_manifests or len(manifest_urls) > 1,
        import_sources=tuple(records) if bundle else (),
        json_manifest=json_manifest,
        headers=_mediaexport_headers(primary),
        note=" · ".join(note_parts),
        drm_system=drm_system,
        pssh=pssh,
        wrm_header=wrm_header,
        keys=key_pairs,
        chapters=_mediaexport_chapters(title.get("chapters"), title_id=title_id),
        summary=f"mediaexport · {len(tracks)} exported track(s) · {len(key_pairs)} content key(s)",
    )


def _mediaexport_headers(manifest: Mapping[str, Any] | None) -> dict[str, str]:
    return _cdn_headers(manifest.get("headers") if manifest else None)


def _mediaexport_keys(value: Any, *, title_id: str) -> list[str]:
    from .exports import ExportError

    if value in (None, {}):
        return []
    if not isinstance(value, Mapping):
        raise ExportError(f"mediaexport title {title_id!r} keys must be an object")
    found: dict[str, str] = {}
    for raw_kid, raw_key in value.items():
        if not raw_kid or not raw_key:
            continue
        kid = _kid(raw_kid)
        key = str(raw_key).strip().casefold().replace("-", "")
        if not _HEX_128.fullmatch(key):
            raise ExportError(f"mediaexport title {title_id!r} has an invalid content key")
        previous = found.get(kid)
        if previous is not None and previous != key:
            raise ExportError(f"mediaexport title {title_id!r} contains conflicting keys for KID {kid}")
        found.setdefault(kid, key)
    return [f"{kid}:{key}" for kid, key in found.items()]


def _mediaexport_drm(value: Any, *, title_id: str) -> tuple[str, str, str, bool]:
    from .exports import ExportError

    if value in (None, []):
        return "", "", "", False
    if not isinstance(value, list):
        raise ExportError(f"mediaexport title {title_id!r} drm must be a list")
    systems: list[str] = []
    pssh = ""
    wrm_header = ""
    for item in value:
        if not isinstance(item, Mapping):
            continue
        system = str(item.get("system") or "").strip().casefold()
        if system and system not in systems:
            systems.append(system)
        if not pssh and item.get("pssh"):
            pssh = str(item["pssh"])
        if not wrm_header and item.get("wrm_header"):
            wrm_header = str(item["wrm_header"])
    return (systems[0] if systems else "", pssh, wrm_header, bool(value))


def _mediaexport_chapters(value: Any, *, title_id: str) -> list[Chapter]:
    from .exports import ExportError

    if value in (None, []):
        return []
    if not isinstance(value, list):
        raise ExportError(f"mediaexport title {title_id!r} chapters must be a list")
    chapters: list[Chapter] = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, Mapping):
            raise ExportError(f"mediaexport title {title_id!r} chapter {index} is invalid")
        try:
            chapters.append(Chapter.from_document(item))
        except (TypeError, ValueError) as exc:
            raise ExportError(f"mediaexport title {title_id!r} chapter {index} is invalid ({exc})") from exc
    return chapters


def _looks_like_unshackle_v2(raw: Mapping[str, Any]) -> bool:
    titles = raw.get("titles")
    # The map-shaped title collection is Unshackle's distinguishing v2 shape.
    # Require its entries to look like exported title records as well, so a
    # future downloader's unrelated {version, service, titles} document is not
    # silently interpreted as this format.
    has_title_record = bool(
        isinstance(titles, Mapping)
        and any(
            isinstance(value, Mapping)
            and ("meta" in value or "tracks" in value)
            for value in titles.values()
        )
    )
    return (
        raw.get("version") == 2
        and bool(str(raw.get("service") or "").strip())
        and has_title_record
    )


def _looks_like_unshackle_legacy_tracks(raw: Mapping[str, Any]) -> bool:
    """Recognize the old ``title -> human label -> track`` export shape."""
    if not raw or any(key in raw for key in ("kind", "version", "titles", "seasons")):
        return False
    track_documents: list[Mapping[str, Any]] = []
    for title in raw.values():
        if not isinstance(title, Mapping) or not title:
            return False
        if not all(isinstance(track, Mapping) for track in title.values()):
            return False
        track_documents.extend(track for track in title.values() if isinstance(track, Mapping))
    return bool(track_documents) and all(
        bool(_url(track.get("url") or track.get("manifest_url")))
        for track in track_documents
    )


def _looks_like_unshackle_legacy_series(raw: Mapping[str, Any]) -> bool:
    """Recognize Unshackle's older series/season/episode collection."""
    seasons = raw.get("seasons")
    if not (
        isinstance(seasons, Mapping)
        and seasons
        and bool(str(raw.get("service") or "").strip())
        and bool(str(raw.get("name") or "").strip())
    ):
        return False
    for season in seasons.values():
        if not isinstance(season, Mapping):
            return False
        episodes = season.get("episodes")
        if not isinstance(episodes, Mapping):
            return False
        for episode in episodes.values():
            if not isinstance(episode, Mapping) or not isinstance(episode.get("tracks"), Mapping):
                return False
    return True


def _load_unshackle_v2(raw: Mapping[str, Any]):
    from .exports import Document, ExportError

    service = str(raw.get("service") or "").strip()
    titles = raw.get("titles")
    if not isinstance(titles, Mapping) or not titles:
        raise ExportError("Unshackle v2 export has no titles")

    region = str(raw.get("region") or "").strip().upper()
    entries = []
    for fallback_id, value in titles.items():
        if not isinstance(value, Mapping):
            raise ExportError(
                f"Unshackle title {fallback_id!r} is not an object"
            )
        entries.append(
            _unshackle_entry(
                service,
                str(fallback_id),
                value,
                region=region,
            )
        )

    return Document(
        service=service,
        service_name=f"{service} · Unshackle",
        app="Unshackle",
        entries=entries,
        source_format=UNSHACKLE_V2,
    )


def _load_unshackle_legacy_tracks(raw: Mapping[str, Any]):
    """Convert the pre-v2 map whose track names carried most metadata."""
    from .exports import Document, ExportError

    entries = []
    for position, (title_label, value) in enumerate(raw.items(), start=1):
        if not isinstance(value, Mapping):
            raise ExportError(f"legacy title {title_label!r} is not an object")
        title = _legacy_label_title(str(title_label), position=position)
        tracks = [
            _legacy_label_track(str(label), track, position=index)
            for index, (label, track) in enumerate(value.items(), start=1)
            if isinstance(track, Mapping)
        ]
        if not tracks:
            raise ExportError(f"legacy title {title_label!r} has no tracks")
        keys = _key_pool(tracks, title_id=title.id)
        entries.append(
            _legacy_entry(
                title,
                tracks,
                keys=keys,
                source_label="Unshackle legacy track export",
            )
        )

    if not entries:
        raise ExportError("Unshackle legacy track export has no titles")
    return Document(
        service="third-party",
        service_name="Unshackle · legacy track export",
        app="Unshackle",
        entries=entries,
        source_format=UNSHACKLE_LEGACY_TRACKS,
    )


def _load_unshackle_legacy_series(raw: Mapping[str, Any]):
    """Convert the older series catalog with tracks nested under episodes."""
    from .exports import Document, ExportError

    service = str(raw.get("service") or "third-party").strip()
    series_name = str(raw.get("name") or raw.get("id") or "Untitled series").strip()
    seasons = raw.get("seasons")
    if not isinstance(seasons, Mapping):
        raise ExportError("Unshackle legacy series export has invalid seasons")

    entries = []
    for season_label, season in seasons.items():
        if not isinstance(season, Mapping):
            raise ExportError(f"Unshackle season {season_label!r} is not an object")
        episodes = season.get("episodes")
        if not isinstance(episodes, Mapping):
            raise ExportError(f"Unshackle season {season_label!r} has invalid episodes")
        for episode_label, episode in episodes.items():
            if not isinstance(episode, Mapping):
                raise ExportError(
                    f"Unshackle episode {season_label!r}/{episode_label!r} is not an object"
                )
            title_id = str(
                episode.get("id")
                or _stable_id("episode", series_name, season_label, episode_label)
            )
            title = Title(
                id=title_id,
                kind=TitleKind.EPISODE,
                name=series_name,
                year=_optional_text(raw.get("year")),
                season=_optional_int(season_label),
                episode=_optional_int(episode_label),
                episode_name=_optional_text(episode.get("episode_name")),
                language=_optional_text(raw.get("language")),
                service=service.lower(),
            )
            track_root = episode.get("tracks")
            if not isinstance(track_root, Mapping):
                raise ExportError(f"Unshackle episode {title_id!r} has invalid tracks")
            tracks = _legacy_series_tracks(track_root, title_id=title_id)
            exported_keys = _key_list(
                track_root.get("keys"),
                title_id=title_id,
            )
            keys = _combine_key_pairs(
                _key_pool(tracks, title_id=title_id),
                exported_keys,
                title_id=title_id,
            )
            chapters = _chapters(track_root.get("chapters"), title_id=title_id)
            entries.append(
                _legacy_entry(
                    title,
                    tracks,
                    keys=keys,
                    chapters=chapters,
                    source_label="Unshackle legacy series export",
                )
            )

    if not entries:
        raise ExportError("Unshackle legacy series export has no episodes")
    return Document(
        service=service,
        service_name=f"{service} · Unshackle legacy",
        app="Unshackle",
        entries=entries,
        source_format=UNSHACKLE_LEGACY_SERIES,
    )


def _legacy_entry(
    title: Title,
    tracks: list[Mapping[str, Any]],
    *,
    keys: list[str],
    source_label: str,
    chapters: list[Chapter] | None = None,
):
    from .exports import Entry, ExportError

    manifest_url, alternates, json_manifest, source_count = _delivery_sources(
        title,
        tracks,
    )
    if not manifest_url and json_manifest is None:
        raise ExportError(f"{source_label} title {title.id!r} has no downloadable source")
    drm_system, pssh, wrm_header, protected = _drm_summary(tracks)
    protected = protected or any(
        bool(track.get("keys")) or _flag(track.get("encrypted"))
        for track in tracks
    )
    note_parts = ["third-party export · generic downloader · no service login or license"]
    if source_count > 1:
        note_parts.append(f"{source_count} exported manifest sources merged")
    if protected and not keys:
        note_parts.append("protected tracks contain no exported content key")
    return Entry(
        save_name=save_name_for(title) or title.id,
        title=title,
        manifest_url=manifest_url,
        alternate_manifest_urls=alternates,
        merge_manifests=source_count > 1,
        json_manifest=json_manifest,
        note=" · ".join(note_parts),
        drm_system=drm_system,
        pssh=pssh,
        wrm_header=wrm_header,
        keys=keys,
        chapters=list(chapters or []),
        summary=(
            f"{source_label} · {len(tracks)} exported track(s) · "
            f"{len(keys)} content key(s)"
        ),
    )


def _legacy_label_title(label: str, *, position: int) -> Title:
    cleaned = label.strip() or f"Title {position}"
    year_match = _YEAR_MARKER.search(cleaned)
    year = year_match.group("year") if year_match else None
    episode_match = _EPISODE_MARKER.search(cleaned)
    title_id = _stable_id("title", cleaned)
    if episode_match:
        before = cleaned[: episode_match.start()]
        if year_match and year_match.start() < episode_match.start():
            before = before[: year_match.start()]
        series = before.strip(" ._-()") or cleaned
        episode_name = cleaned[episode_match.end() :].strip(" ._-") or None
        return Title(
            id=title_id,
            kind=TitleKind.EPISODE,
            name=series,
            year=year,
            season=int(episode_match.group("season")),
            episode=int(episode_match.group("episode")),
            episode_name=episode_name,
            service="third-party",
        )
    name = cleaned[: year_match.start()].strip(" ._-()") if year_match else cleaned
    return Title(
        id=title_id,
        kind=TitleKind.MOVIE,
        name=name or cleaned,
        year=year,
        service="third-party",
    )


def _legacy_label_track(
    label: str,
    track: Mapping[str, Any],
    *,
    position: int,
) -> Mapping[str, Any]:
    from .exports import ExportError

    url = _url(track.get("url") or track.get("manifest_url"))
    if not url:
        raise ExportError(f"legacy track {position} has no URL")
    media_type = _legacy_media_type(track.get("type"), label)
    if not media_type:
        raise ExportError(f"legacy track {position} has no recognizable media type")
    result = dict(track)
    result.update(
        id=str(track.get("id") or _stable_id(media_type, label, url)),
        type=media_type,
        url=url,
    )
    raw_urls = track.get("url") or track.get("urls")
    if isinstance(raw_urls, (list, tuple)):
        all_urls = [candidate for candidate in (_url(item) for item in raw_urls) if candidate]
        if len(all_urls) > 1:
            result["all_urls"] = all_urls
    fields = [part.strip() for part in label.split("|")]
    result.setdefault("codec", _legacy_codec(fields, media_type))
    result.setdefault("language", _legacy_language(fields))
    if media_type == "video":
        result.setdefault("resolution", _legacy_resolution(label))
        result.setdefault("fps", _legacy_fps(label))
        result.setdefault("range", _legacy_video_range(label))
    elif media_type == "audio":
        result.setdefault("channels", _legacy_channels(label))
    else:
        result.setdefault("forced", "[forced]" in label.casefold())
        result.setdefault("sdh", "[sdh]" in label.casefold())
        result.setdefault("cc", "[cc]" in label.casefold())
    return {key: value for key, value in result.items() if value not in (None, "")}


def _legacy_series_tracks(
    root: Mapping[str, Any],
    *,
    title_id: str,
) -> list[Mapping[str, Any]]:
    from .exports import ExportError

    tracks: list[Mapping[str, Any]] = []
    for group, media_type in (
        ("videos", "video"),
        ("audios", "audio"),
        ("subtitles", "subtitle"),
    ):
        collection = root.get(group) or {}
        if not isinstance(collection, Mapping):
            raise ExportError(f"Unshackle episode {title_id!r} {group} must be an object")
        for label, value in collection.items():
            items = value if isinstance(value, list) else [value]
            for position, item in enumerate(items, start=1):
                if isinstance(item, str):
                    document: dict[str, Any] = {"url": item}
                elif isinstance(item, Mapping):
                    document = dict(item)
                else:
                    raise ExportError(
                        f"Unshackle episode {title_id!r} {group} track {position} is invalid"
                    )
                # The legacy series schema stores both a resolved media-playlist
                # URL and the master that produced it. Keep the resolved child;
                # importing must not rebuild a different ladder from the master.
                url = _url(document.get("url") or document.get("manifest_url"))
                if not url:
                    raise ExportError(
                        f"Unshackle episode {title_id!r} {group} track {position} has no URL"
                    )
                document.update(
                    id=str(
                        document.get("id")
                        or _stable_id(media_type, title_id, label, position, url)
                    ),
                    type=media_type,
                    url=url,
                    descriptor=_manifest_type(document.get("descriptor"), url),
                )
                document.pop("manifest_url", None)
                language, display_name = _legacy_language_label(str(label))
                if not document.get("language"):
                    document["language"] = language
                if not document.get("name"):
                    document["name"] = display_name
                if media_type == "video":
                    fields = [part.strip() for part in str(label).split("|")]
                    if not document.get("codec"):
                        document["codec"] = _legacy_codec(fields, "video")
                    if not document.get("resolution"):
                        document["resolution"] = document.get("quality") or _legacy_resolution(str(label))
                    if "fps" not in document:
                        document["fps"] = document.get("framerate") or _legacy_fps(str(label))
                    if not document.get("range"):
                        document["range"] = _legacy_video_range(str(label))
                elif media_type == "audio":
                    fields = [part.strip() for part in str(label).split("|")]
                    if not document.get("codec"):
                        document["codec"] = _legacy_codec(fields, "audio")
                    if not document.get("channels"):
                        document["channels"] = _legacy_channels(str(label))
                elif media_type == "subtitle":
                    fields = [part.strip() for part in str(label).split("|")]
                    if not document.get("codec"):
                        document["codec"] = _legacy_codec(fields, "subtitle")
                    lowered = str(label).casefold()
                    document.setdefault("forced", "forced" in lowered)
                    document.setdefault("sdh", "sdh" in lowered)
                    document.setdefault("cc", "closed caption" in lowered)
                tracks.append(
                    {key: value for key, value in document.items() if value not in (None, "")}
                )
    if not tracks:
        raise ExportError(f"Unshackle episode {title_id!r} has no downloadable tracks")
    return tracks


def _stable_id(*values: Any) -> str:
    material = "\0".join(str(value) for value in values).encode("utf-8", errors="replace")
    return sha256(material).hexdigest()[:16]


def _legacy_media_type(value: Any, label: str) -> str:
    explicit = str(value or "").strip().casefold()
    aliases = {
        "vid": "video",
        "video": "video",
        "aud": "audio",
        "audio": "audio",
        "sub": "subtitle",
        "subtitle": "subtitle",
        "text": "subtitle",
    }
    if explicit in aliases:
        return aliases[explicit]
    prefix = re.match(r"(?i)^\s*(VID|VIDEO|AUD|AUDIO|SUB|SUBTITLE|TEXT)\b", label)
    return aliases.get(prefix.group(1).casefold(), "") if prefix else ""


def _legacy_codec(fields: list[str], media_type: str) -> str | None:
    if not fields:
        return None
    # Full labels start with VID/AUD/SUB; compact series group labels often
    # start directly with the codec (for example ``AAC | 2.0 | en``).
    offset = 1 if fields[0].casefold() in {"vid", "video", "aud", "audio", "sub", "subtitle", "text"} else 0
    if media_type == "video":
        pattern = r"(?i)(H\.?26[45]|HEVC|AVC|AV1|VP9|VP8|VVC)"
    elif media_type == "audio":
        pattern = r"(?i)(E-?AC-?3|EC-?3|AC-?3|AAC|DD\+?|ATMOS|OPUS|FLAC)"
    else:
        pattern = None
    candidates = [field.strip(" []") for field in fields[offset:] if field.strip(" []")]
    if pattern:
        for candidate in candidates:
            match = re.search(pattern, candidate)
            if match:
                return match.group(1)
    return candidates[0] if candidates else None


def _legacy_language(fields: list[str]) -> str | None:
    for field in fields[2:]:
        candidate = field.strip(" []")
        if re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z]{2,8})?", candidate):
            return candidate
    return None


def _legacy_language_label(label: str) -> tuple[str | None, str | None]:
    language, separator, name = label.partition(" - ")
    candidate = language.strip()
    if re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z]{2,8})?", candidate):
        return candidate, name.strip() or None
    return None, label.strip() or None


def _legacy_resolution(label: str) -> str | None:
    match = re.search(r"\b\d{2,5}x\d{2,5}\b", label, re.IGNORECASE)
    if match:
        return match.group(0).lower()
    match = re.search(r"\b\d{3,4}p\b", label, re.IGNORECASE)
    return match.group(0).lower() if match else None


def _legacy_fps(label: str) -> str | None:
    match = re.search(r"\b(\d+(?:\.\d+)?)\s*FPS\b", label, re.IGNORECASE)
    return match.group(1) if match else None


def _legacy_channels(label: str) -> str | None:
    match = re.search(r"(?:^|\|)\s*(\d+(?:\.\d+)?)\s*(?=\||$)", label)
    return match.group(1) if match else None


def _legacy_video_range(label: str) -> str | None:
    upper = label.upper()
    ranges = []
    if any(token in upper for token in ("DOLBY VISION", "DOVI", " DV ")):
        ranges.append("DV")
    if "HDR10+" in upper or "HDR10P" in upper:
        ranges.append("HDR10+")
    elif "HDR10" in upper or " HDR " in upper:
        ranges.append("HDR10")
    if ranges:
        return "+".join(ranges)
    return "SDR" if "SDR" in upper else None


def _unshackle_entry(
    service: str,
    fallback_id: str,
    entry: Mapping[str, Any],
    *,
    region: str,
):
    from .exports import Entry, ExportError

    meta = entry.get("meta") or {}
    if not isinstance(meta, Mapping):
        raise ExportError(f"Unshackle title {fallback_id!r} has invalid metadata")
    title = _unshackle_title(service, fallback_id, meta)
    tracks = _track_documents(entry.get("tracks"), title_id=fallback_id)
    keys = _key_pool(tracks, title_id=fallback_id)
    chapters = _chapters(entry.get("chapters"), title_id=fallback_id)
    manifest_url, alternates, json_manifest, source_count = _delivery_sources(
        title,
        tracks,
        top_url=entry.get("manifest_url"),
        top_type=entry.get("manifest_type"),
    )

    if not manifest_url and json_manifest is None:
        raise ExportError(
            f"Unshackle title {fallback_id!r} has no downloadable manifest or track URL"
        )

    drm_system, pssh, wrm_header, protected = _drm_summary(tracks)
    note_parts = ["third-party export · generic downloader · no service login or license"]
    if region:
        note_parts.append(f"source region {region}; choose a UniDL proxy separately if needed")
    if source_count > 1:
        note_parts.append(f"{source_count} exported manifest sources merged")
    if protected and not keys:
        note_parts.append("protected tracks contain no exported content key")

    return Entry(
        save_name=save_name_for(title) or fallback_id,
        title=title,
        manifest_url=manifest_url,
        alternate_manifest_urls=alternates,
        merge_manifests=source_count > 1,
        json_manifest=json_manifest,
        is_live=bool(entry.get("is_live")),
        note=" · ".join(note_parts),
        drm_system=drm_system,
        pssh=pssh,
        wrm_header=wrm_header,
        keys=keys,
        chapters=chapters,
        summary=(
            f"Unshackle v2 · {len(tracks)} exported track(s) · "
            f"{len(keys)} content key(s)"
        ),
    )


def _delivery_sources(
    title: Title,
    tracks: list[Mapping[str, Any]],
    *,
    top_url: Any = None,
    top_type: Any = None,
) -> tuple[str, tuple[str, ...], dict[str, Any] | None, int]:
    """Split exported sources into a typed direct/HLS source and manifests."""
    hls_tracks = [
        track
        for track in tracks
        if _manifest_type(track.get("descriptor"), track.get("url")) == "HLS"
    ]
    direct_tracks = [
        track
        for track in tracks
        if _manifest_type(track.get("descriptor"), track.get("url")) == "URL"
    ]
    # HLS exports deliberately retain media-playlist URLs per track. Reusing
    # those avoids re-contacting a master playlist that may mint different or
    # already-expired child tokens. Direct side-loaded tracks can share the same
    # typed JSON source.
    json_tracks: list[Mapping[str, Any]] = [*hls_tracks, *direct_tracks]
    manifest_urls: list[str] = []
    top = _url(top_url)
    declared_type = _manifest_type(top_type, top)
    # A resolved HLS ladder uses the exported child URLs above and does not need
    # its master again. A master-only export still needs that top URL. DASH/ISM
    # top-level manifests are always real sources to merge.
    if top and (declared_type in {"DASH", "ISM"} or not hls_tracks):
        manifest_urls.append(top)
    for track in tracks:
        track_type = _manifest_type(track.get("descriptor"), track.get("url"))
        if track_type not in {"DASH", "ISM"}:
            continue
        url = _url(track.get("url"))
        if url and url not in manifest_urls:
            manifest_urls.append(url)

    json_manifest = _json_manifest(title, json_tracks) if json_tracks else None
    if json_manifest is not None:
        # The JSON source is the primary variant. DASH/ISM URLs, if any, are
        # additional generic variants merged by the inert import service.
        return "", tuple(manifest_urls), json_manifest, 1 + len(manifest_urls)
    manifest_url = manifest_urls[0] if manifest_urls else ""
    return manifest_url, tuple(manifest_urls[1:]), None, len(manifest_urls)


def _unshackle_title(
    service: str,
    fallback_id: str,
    meta: Mapping[str, Any],
) -> Title:
    title_id = str(meta.get("id") or fallback_id)
    kind_text = str(meta.get("type") or "movie").strip().casefold()
    if kind_text == "episode":
        series = str(
            meta.get("series_title")
            or meta.get("series")
            or meta.get("title")
            or meta.get("name")
            or fallback_id
        ).strip()
        episode_name = str(meta.get("name") or "").strip() or None
        if episode_name == series:
            episode_name = None
        return Title(
            id=title_id,
            kind=TitleKind.EPISODE,
            name=series,
            year=_optional_text(meta.get("year")),
            season=_optional_int(meta.get("season")),
            episode=_optional_int(meta.get("number") or meta.get("episode")),
            episode_name=episode_name,
            language=_optional_text(meta.get("language")),
            service=service.lower(),
        )
    return Title(
        id=title_id,
        kind=TitleKind.MOVIE,
        name=str(meta.get("name") or meta.get("title") or fallback_id).strip(),
        year=_optional_text(meta.get("year")),
        language=_optional_text(meta.get("language")),
        service=service.lower(),
    )


def _track_documents(value: Any, *, title_id: str) -> list[Mapping[str, Any]]:
    from .exports import ExportError

    if value in (None, {}):
        return []
    if not isinstance(value, Mapping):
        raise ExportError(f"Unshackle title {title_id!r} tracks must be an object")
    tracks: list[Mapping[str, Any]] = []
    for track_id, track in value.items():
        if not isinstance(track, Mapping):
            raise ExportError(
                f"Unshackle title {title_id!r} track {track_id!r} is not an object"
            )
        if "id" not in track:
            track = {**track, "id": str(track_id)}
        tracks.append(track)
    return tracks


def _key_pool(
    tracks: list[Mapping[str, Any]],
    *,
    title_id: str,
) -> list[str]:
    from .exports import ExportError

    found: dict[str, str] = {}
    for track in tracks:
        track_id = str(track.get("id") or "unknown")
        values = track.get("keys") or {}
        if not isinstance(values, Mapping):
            raise ExportError(
                f"Unshackle title {title_id!r} track {track_id!r} keys must be an object"
            )
        for raw_kid, raw_key in values.items():
            kid = _kid(raw_kid)
            key = str(raw_key or "").strip().lower().replace("-", "")
            if not _HEX_128.fullmatch(key):
                raise ExportError(
                    f"Unshackle title {title_id!r} track {track_id!r} has an invalid content key"
                )
            previous = found.get(kid)
            if previous is not None and previous != key:
                raise ExportError(
                    f"Unshackle title {title_id!r} contains conflicting keys for KID {kid}"
                )
            found.setdefault(kid, key)
    return [f"{kid}:{key}" for kid, key in found.items()]


def _key_list(value: Any, *, title_id: str) -> list[str]:
    """Validate a legacy top-level list of already-resolved KID:key pairs."""
    from .exports import ExportError

    if value in (None, [], {}):
        return []
    if isinstance(value, Mapping):
        values = [f"{kid}:{key}" for kid, key in value.items()]
    elif isinstance(value, list):
        values = value
    else:
        raise ExportError(f"Unshackle title {title_id!r} keys must be a list or object")
    pairs: list[str] = []
    for position, raw_pair in enumerate(values, start=1):
        raw_kid, separator, raw_key = str(raw_pair or "").partition(":")
        if not separator:
            raise ExportError(
                f"Unshackle title {title_id!r} key {position} is not KID:key"
            )
        kid = _kid(raw_kid)
        key = raw_key.strip().lower().replace("-", "")
        if not _HEX_128.fullmatch(key):
            raise ExportError(
                f"Unshackle title {title_id!r} key {position} has an invalid content key"
            )
        pairs.append(f"{kid}:{key}")
    return _combine_key_pairs(pairs, title_id=title_id)


def _combine_key_pairs(*groups: list[str], title_id: str) -> list[str]:
    from .exports import ExportError

    found: dict[str, str] = {}
    for pair in (pair for group in groups for pair in group):
        kid, separator, key = str(pair).partition(":")
        if not separator:
            raise ExportError(f"Unshackle title {title_id!r} contains an invalid key pair")
        previous = found.get(kid)
        if previous is not None and previous != key:
            raise ExportError(
                f"Unshackle title {title_id!r} contains conflicting keys for KID {kid}"
            )
        found.setdefault(kid, key)
    return [f"{kid}:{key}" for kid, key in found.items()]


def _kid(value: Any) -> str:
    from .exports import ExportError

    text = str(value or "").strip().strip("{}")
    try:
        return UUID(text).hex
    except ValueError:
        compact = text.lower().replace("-", "")
        if _HEX_128.fullmatch(compact):
            return compact
    raise ExportError(f"Unshackle export contains an invalid KID {text!r}")


def _drm_summary(
    tracks: list[Mapping[str, Any]],
) -> tuple[str, str, str, bool]:
    systems: list[str] = []
    pssh = ""
    wrm_header = ""
    protected = False
    for track in tracks:
        values = track.get("drm") or []
        if isinstance(values, Mapping):
            values = [values]
        if not isinstance(values, list):
            continue
        for drm in values:
            if not isinstance(drm, Mapping):
                continue
            protected = True
            raw_system = str(drm.get("system") or "widevine").strip().casefold()
            system = {
                "wv": "widevine",
                "widevine": "widevine",
                "pr": "playready",
                "playready": "playready",
                "clearkeycenc": "clearkeycenc",
                "clearkey": "clearkeycenc",
            }.get(raw_system, raw_system)
            if system and system not in systems:
                systems.append(system)
            init_data = str(
                drm.get("pssh_b64") or drm.get("pssh") or ""
            ).strip()
            if system == "playready":
                header = str(drm.get("wrm_header") or "").strip()
                if not header and init_data:
                    # Unshackle normally exports the PlayReady object as base64
                    # PSSH.  Convert it locally when pyplayready is available;
                    # this is parsing only and never creates a challenge.  A
                    # key-complete import does not need the hint, so absence of
                    # the optional library remains harmless.
                    try:
                        from .playready import wrm_headers_from_pssh

                        header = next(iter(wrm_headers_from_pssh(init_data)), "")
                    except Exception:  # noqa: BLE001 - optional parser only
                        header = ""
                if header and not wrm_header:
                    wrm_header = header
            elif init_data and not pssh:
                pssh = init_data
    return (systems[0] if systems else "", pssh, wrm_header, protected)


def _json_manifest(
    title: Title,
    tracks: list[Mapping[str, Any]],
) -> dict[str, Any] | None:
    buckets: dict[str, list[dict[str, Any]]] = {
        "video_tracks": [],
        "audio_tracks": [],
        "subtitle_tracks": [],
    }
    for track in tracks:
        media_type = str(track.get("type") or "").strip().casefold()
        bucket = {
            "video": "video_tracks",
            "audio": "audio_tracks",
            "subtitle": "subtitle_tracks",
            "text": "subtitle_tracks",
        }.get(media_type)
        if bucket is None:
            continue
        converted = _json_track(track, media_type=media_type)
        if converted:
            buckets[bucket].append(converted)
    if not any(buckets.values()):
        return None
    document = {
        "id": title.id,
        "type": title.kind.value,
        "name": title.name,
        "season": title.season,
        "episode": title.episode,
        "episode_name": title.episode_name,
        "original_language": title.language,
        **buckets,
    }
    # Third-party exports already carry each HLS rendition's metadata. The
    # generic parser uses this private marker to defer child-playlist requests
    # until the user selects a track; normal service JSON manifests are unchanged.
    if any(track.get("manifest_url") for bucket in buckets.values() for track in bucket):
        document["_unidl_lazy_hls"] = True
    return document


def _json_track(
    track: Mapping[str, Any],
    *,
    media_type: str,
) -> dict[str, Any] | None:
    raw_url = track.get("url")
    url = _url(raw_url)
    if not url:
        return None
    manifest_type = _manifest_type(track.get("descriptor"), url)
    result: dict[str, Any] = {
        "id": str(track.get("id") or ""),
        "language": _optional_text(track.get("language")),
        "name": _optional_text(track.get("name")),
        "codec": _optional_text(track.get("codec")),
        "bitrate": _optional_int(track.get("bitrate")),
    }
    if headers := _cdn_headers(track.get("headers")):
        result["headers"] = headers
    if manifest_type == "HLS":
        result["manifest_url"] = url
    else:
        result["url"] = url
    # Unshackle permits a track to carry fallback URLs.  The native JSON parser
    # uses the first URL as the stable source (as its other JSON producers do),
    # while retaining the complete list in the opaque field for diagnostics and
    # future fallback policy.
    if isinstance(raw_url, (list, tuple)):
        urls = [candidate for candidate in (_url(item) for item in raw_url) if candidate]
        if len(urls) > 1:
            result["all_urls"] = urls

    keys = track.get("keys") or {}
    drm = track.get("drm") or []
    raw_kids = track.get("kids") or []
    result["encrypted"] = bool(keys or drm or raw_kids or _flag(track.get("encrypted")))
    if isinstance(keys, Mapping) and keys:
        kids = [_kid(value) for value in keys]
        kid = kids[0]
        # ``kid`` is the public portable-JSON spelling; ``key_id`` is also
        # emitted because the native parser exposes it as ``extra["key_id"]``
        # for vault matching and segment diagnostics.
        result["kid"] = kid
        result["key_id"] = kid
        if len(kids) > 1:
            result["key_ids"] = list(dict.fromkeys(kids))
    elif isinstance(raw_kids, list) and raw_kids:
        normalized_kids = [_kid(value) for value in raw_kids if value]
        if normalized_kids:
            kid = normalized_kids[0]
            result["kid"] = kid
            result["key_id"] = kid
            if len(normalized_kids) > 1:
                result["key_ids"] = list(dict.fromkeys(normalized_kids))
    elif isinstance(drm, list):
        for item in drm:
            if not isinstance(item, Mapping):
                continue
            kids = item.get("kids") or []
            if isinstance(kids, list) and kids:
                normalized_kids = [_kid(value) for value in kids]
                kid = normalized_kids[0]
                result["kid"] = kid
                result["key_id"] = kid
                if len(normalized_kids) > 1:
                    result["key_ids"] = list(dict.fromkeys(normalized_kids))
                break

    if media_type == "video":
        result.update(
            width=_optional_int(track.get("width")),
            height=_optional_int(track.get("height")),
            resolution=_optional_text(track.get("resolution")),
            fps=_optional_text(track.get("fps")),
            video_range=_optional_text(track.get("range")),
        )
    elif media_type == "audio":
        result.update(
            channels=_optional_text(track.get("channels")),
            descriptive=_flag(track.get("descriptive")),
            audio_atmos=_flag(track.get("atmos")) or _flag(track.get("audio_atmos")),
            joc=_optional_int(track.get("joc")),
            is_original=_flag(track.get("is_original_lang")),
        )
    else:
        result.update(
            forced=_flag(track.get("forced")),
            sdh=_flag(track.get("sdh")),
            cc=_flag(track.get("cc")),
        )
    return {key: value for key, value in result.items() if value not in (None, "")}


def _chapters(value: Any, *, title_id: str) -> list[Chapter]:
    from .exports import ExportError

    if not value:
        return []
    if not isinstance(value, list):
        raise ExportError(f"Unshackle title {title_id!r} chapters must be a list")
    chapters: list[Chapter] = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, Mapping):
            raise ExportError(
                f"Unshackle title {title_id!r} chapter {index} is not an object"
            )
        name = str(item.get("name") or "").strip()
        # Unshackle may include its nameless 00:00:00 baseline marker. It carries
        # no navigation information and UniDL chapters intentionally require a
        # title or kind.
        if not name:
            continue
        try:
            start_ms = _timestamp_ms(item.get("timestamp"))
        except ValueError as exc:
            raise ExportError(
                f"Unshackle title {title_id!r} chapter {index} has an invalid timestamp ({exc})"
            ) from exc
        chapters.append(Chapter(start_ms=start_ms, title=name))
    return chapters


def _timestamp_ms(value: Any) -> int:
    if isinstance(value, bool) or value in (None, ""):
        raise ValueError("timestamp is missing")
    if isinstance(value, (int, float)):
        if float(value) < 0:
            raise ValueError("timestamp cannot be negative")
        return round(float(value) * 1000)
    text = str(value).strip()
    parts = text.split(":")
    if len(parts) not in {2, 3}:
        raise ValueError("expected MM:SS or HH:MM:SS")
    try:
        seconds = float(parts[-1])
        minutes = int(parts[-2])
        hours = int(parts[-3]) if len(parts) == 3 else 0
    except ValueError as exc:
        raise ValueError("timestamp contains a non-number") from exc
    if min(hours, minutes, seconds) < 0 or minutes >= 60 or seconds >= 60:
        raise ValueError("timestamp is outside clock bounds")
    return round((hours * 3600 + minutes * 60 + seconds) * 1000)


def _manifest_type(value: Any, url: Any = None) -> str:
    text = str(value or "").strip().upper()
    aliases = {
        "M3U": "HLS",
        "M3U8": "HLS",
        "SMOOTH": "ISM",
        "SMOOTHSTREAMING": "ISM",
        "DIRECT": "URL",
        "": "",
    }
    text = aliases.get(text, text)
    suffix = urlsplit(_url(url)).path.casefold()
    # Some legacy exports labelled every segmented track ``DASH`` even when
    # the resolved URL was a standalone MP4. Trust the URL in that case: asking
    # the manifest parser to read an MP4 produces a misleading DASH error.
    if text in {"DASH", "ISM"} and any(suffix.endswith(ext) for ext in _DIRECT_SUFFIXES):
        return "URL"
    if text in {"DASH", "HLS", "ISM", "URL"}:
        return text
    if suffix.endswith(".ism/manifest") or suffix.endswith(".isml/manifest"):
        return "ISM"
    for ending, manifest_type in _MANIFEST_SUFFIXES.items():
        if suffix.endswith(ending):
            return manifest_type
    return "URL"


def _url(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        for item in value:
            result = _url(item)
            if result:
                return result
        return ""
    text = str(value or "").strip()
    return text if text else ""


def _optional_text(value: Any) -> str | None:
    text = str(value).strip() if value not in (None, "") else ""
    return text or None


def _optional_int(value: Any) -> int | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().casefold() in {"1", "true", "yes", "y", "on"}
    return bool(value)


__all__ = [
    "MEDIAEXPORT",
    "MEDIAEXPORT_KIND",
    "MEDIAEXPORT_VERSION",
    "UNSHACKLE_LEGACY_SERIES",
    "UNSHACKLE_LEGACY_TRACKS",
    "UNSHACKLE_V2",
    "build_mediaexport_document",
    "load",
    "resolve_service_tag",
    "track_rows_from_streams",
]
