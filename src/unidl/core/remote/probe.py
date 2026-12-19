"""Local optional resources and bounded playlist probes."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urljoin

from ..lyrics import LyricLine, Lyrics, parse_ttml
from .transport import _resource_headers, _setting_bool

LOG = logging.getLogger(__name__)


def _walk_json_path(obj: Any, path: Any) -> Any:
    cur = obj
    if not isinstance(path, (list, tuple)):
        return None
    for step in path:
        if isinstance(step, int) and isinstance(cur, list):
            if -len(cur) <= step < len(cur):
                cur = cur[step]
            else:
                return None
        elif isinstance(step, str) and isinstance(cur, Mapping):
            if step in cur:
                cur = cur[step]
            else:
                return None
        else:
            return None
    return cur


_LRC_TS_RE = re.compile(r"\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]")


def _parse_lrc_text(text: str, *, language: str = "", lyrics_id: str = "") -> Lyrics | None:
    lines: list[LyricLine] = []
    text = str(text or "").lstrip("\ufeff")
    offset = re.search(r"(?im)^\s*\[offset:\s*([+-]?\d{1,9})\s*\]", text)
    shift = int(offset[1]) if offset else 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matches = list(_LRC_TS_RE.finditer(line))
        if not matches:
            if line.startswith("[") and line.endswith("]"):
                continue
            lines.append(LyricLine(text=line))
            continue
        lyric_text = _LRC_TS_RE.sub("", line).strip()
        if not lyric_text:
            continue
        for match in matches:
            mins = int(match.group(1))
            secs = int(match.group(2))
            frac = match.group(3) or ""
            ms = int(frac.ljust(3, "0")[:3]) if frac else 0
            lines.append(LyricLine(text=lyric_text, start_ms=max(0, (mins * 60 + secs) * 1000 + ms + shift)))
    if not lines:
        return None
    lines.sort(key=lambda item: (item.start_ms is None, item.start_ms or 0))
    return Lyrics(
        id=str(lyrics_id or ""),
        source_type="lyrics",
        language=str(language or ""),
        timing="line" if any(item.start_ms is not None for item in lines) else "static",
        lines=tuple(lines),
    )


def _find_nested_items_container(obj: Any, container_key: str, items_key: str) -> Mapping[str, Any] | None:
    stack: list[Any] = [obj]
    seen = 0
    while stack and seen < 4096:
        cur = stack.pop()
        seen += 1
        if isinstance(cur, Mapping):
            sub = cur.get(container_key)
            if isinstance(sub, Mapping) and isinstance(sub.get(items_key), list):
                return cur
            for val in cur.values():
                if isinstance(val, (Mapping, list)):
                    stack.append(val)
        elif isinstance(cur, list):
            for val in cur:
                if isinstance(val, (Mapping, list)):
                    stack.append(val)
    return None


def _parse_json_lines_lyrics(payload: Any, spec: Mapping[str, Any]) -> Lyrics | None:
    container: Mapping[str, Any] | None = None
    raw_lines: Any = None
    nested = spec.get("find_container_with_items")
    if isinstance(nested, list) and len(nested) == 2:
        container = _find_nested_items_container(payload, str(nested[0]), str(nested[1]))
        if container is not None:
            raw_lines = container.get(str(nested[0]), {}).get(str(nested[1]))
    if raw_lines is None:
        paths = spec.get("lines_paths")
        if isinstance(paths, list):
            for path in paths:
                candidate = _walk_json_path(payload, path)
                if isinstance(candidate, list) and candidate:
                    raw_lines = candidate
                    break
    if raw_lines is None and isinstance(spec.get("lines_path"), list):
        candidate = _walk_json_path(payload, spec["lines_path"])
        if isinstance(candidate, list):
            raw_lines = candidate
    if not isinstance(raw_lines, list) or not raw_lines:
        return None

    text_key = str(spec.get("text_key") or "words")
    start_key = str(spec.get("start_ms_key") or "startTimeMs")
    end_key = str(spec.get("end_ms_key") or "endTimeMs")
    start_path = spec.get("start_ms_path") if isinstance(spec.get("start_ms_path"), list) else None
    end_path = spec.get("end_ms_path") if isinstance(spec.get("end_ms_path"), list) else None
    infer_end_ms = _setting_bool(spec.get("infer_end_ms"), False)

    sync_val = ""
    if container is not None and spec.get("sync_type_key"):
        sync_val = str(container.get(str(spec["sync_type_key"])) or "").strip().upper()
    elif isinstance(spec.get("sync_type_path"), list):
        sync_val = str(_walk_json_path(payload, spec["sync_type_path"]) or "").strip().upper()
    lang_val = str(spec.get("language") or "")
    if not lang_val and isinstance(spec.get("language_path"), list):
        lang_val = str(_walk_json_path(payload, spec["language_path"]) or "").strip()

    parsed_lines: list[dict[str, Any]] = []
    for row in raw_lines:
        if not isinstance(row, Mapping):
            continue
        text = str(row.get(text_key) or "").strip()
        if not text:
            continue
        start_ms: int | None = None
        end_ms: int | None = None
        if sync_val != "UNSYNCED":
            raw_start = _walk_json_path(row, start_path) if start_path else row.get(start_key)
            if raw_start not in (None, ""):
                try:
                    start_ms = max(0, int(float(raw_start)))
                except (TypeError, ValueError):
                    start_ms = None
            raw_end = _walk_json_path(row, end_path) if end_path else row.get(end_key)
            if raw_end not in (None, ""):
                try:
                    val = int(float(raw_end))
                    if val > (start_ms or 0):
                        end_ms = val
                except (TypeError, ValueError):
                    end_ms = None
        parsed_lines.append({"text": text, "start_ms": start_ms, "end_ms": end_ms})
    if not parsed_lines:
        return None
    if infer_end_ms:
        parsed_lines.sort(key=lambda line: (line["start_ms"] is None, line["start_ms"] or 0))
        next_start = later = None
        for line in reversed(parsed_lines):
            start = line["start_ms"]
            if start is not None and start != next_start:
                later, next_start = next_start, start
            if start is not None and line["end_ms"] is None:
                line["end_ms"] = later
    has_timing = any(item["start_ms"] is not None for item in parsed_lines)
    return Lyrics.from_document(
        {
            "id": str(spec.get("id") or ""),
            "source_type": str(spec.get("source_type") or "lyrics"),
            "language": lang_val,
            "timing": "line" if has_timing else "static",
            "lines": parsed_lines,
        }
    )


def _parse_hls_attr_list(raw: str) -> dict[str, str]:
    """Minimal RFC 8216 attribute-list parser for local HLS probe metadata."""
    out: dict[str, str] = {}
    i = 0
    n = len(raw)
    while i < n:
        while i < n and raw[i] in " ,\t":
            i += 1
        eq = raw.find("=", i)
        if eq < 0:
            break
        key = raw[i:eq].strip().upper()
        i = eq + 1
        if i < n and raw[i] == '"':
            i += 1
            start = i
            while i < n and raw[i] != '"':
                i += 1
            val = raw[start:i]
            i += 1
        else:
            start = i
            while i < n and raw[i] != ",":
                i += 1
            val = raw[start:i].strip()
        if key:
            out[key] = val
    return out


def _parse_hls_media_probe(text: str, base_url: str) -> dict[str, Any]:
    """Extract standard RFC 8216 #EXT-X-KEY / #EXT-X-MAP metadata locally."""
    key_uris: list[str] = []
    hls_keys: list[dict[str, str]] = []
    seen_keys: set[tuple[str, str, str, str]] = set()
    methods: list[str] = []
    init_url = ""
    init_byte_range: list[int] | None = None
    is_legacy_sample_aes = False
    session_data: list[dict[str, str]] = []
    truncated = metadata_truncated = False
    seen_uris: set[str] = set()
    remaining = 512 * 1024

    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
            attrs = _parse_hls_attr_list(line.split(":", 1)[1])
            method = str(attrs.get("METHOD") or "").strip().upper()
            uri = str(attrs.get("URI") or "").strip()
            keyformat = str(attrs.get("KEYFORMAT") or "").strip()
            key_id = str(attrs.get("KEYID") or "").strip()
            if method and method != "NONE":
                if method not in methods:
                    methods.append(method)
                if method in {"SAMPLE-AES", "SAMPLE_AES"}:
                    is_legacy_sample_aes = True
            if uri:
                uri = urljoin(base_url, uri)
                sig = (uri, method, keyformat.lower(), key_id.lower())
                if sig not in seen_keys:
                    size = len(json.dumps(sig))
                    if len(hls_keys) >= 256 or size > remaining:
                        truncated = True
                        continue
                    remaining -= size
                    if uri not in seen_uris:
                        seen_uris.add(uri)
                        key_uris.append(uri)
                    seen_keys.add(sig)
                    hls_keys.append(
                        {
                            "uri": uri,
                            "method": method,
                            "keyformat": keyformat,
                            "key_id": key_id,
                        }
                    )
        elif line.startswith("#EXT-X-SESSION-DATA:"):
            if len(session_data) >= 128:
                metadata_truncated = True
                continue
            attrs = _parse_hls_attr_list(line.split(":", 1)[1])
            if attrs.get("URI"):
                attrs["URI"] = urljoin(base_url, attrs["URI"])
            if len(json.dumps(attrs)) <= 16384:
                session_data.append(attrs)
            else:
                metadata_truncated = True
        elif line.startswith("#EXT-X-MAP:") and not init_url:
            attrs = _parse_hls_attr_list(line.split(":", 1)[1])
            map_uri = str(attrs.get("URI") or "").strip()
            if map_uri:
                init_url = urljoin(base_url, map_uri)
                br = str(attrs.get("BYTERANGE") or "").strip()
                if br:
                    if "@" in br:
                        length_s, offset_s = br.split("@", 1)
                    else:
                        length_s, offset_s = br, "0"
                    try:
                        length_i = int(length_s)
                        offset_i = int(offset_s)
                        if length_i > 0 and offset_i >= 0:
                            init_byte_range = [offset_i, offset_i + length_i - 1]
                    except ValueError:
                        pass

    return {
        "key_uris": key_uris,
        "hls_keys": hls_keys,
        "encryption": methods[0] if methods else "",
        "init_url": init_url,
        "init_byte_range": init_byte_range,
        "is_legacy_sample_aes": is_legacy_sample_aes,
        "session_data": session_data,
        "truncated": truncated,
        "metadata_truncated": metadata_truncated,
    }


class LocalProbes:
    """Profile-scoped probes using the client's bounded provider transport."""

    def resolve_local_lyrics(
        self,
        source_doc: Mapping[str, Any],
        playback_headers: Mapping[str, str],
        *,
        origin: str | None = None,
        log: Callable[[str], None] | None = None,
    ) -> Lyrics | None:
        url = str(source_doc.get("url") or "").strip()
        if not url:
            return None
        fmt = str(source_doc.get("format") or "ttml").strip().lower()
        merged_headers = _resource_headers(origin, url, playback_headers)
        if isinstance(source_doc.get("headers"), Mapping):
            merged_headers.update(
                {str(k): str(v) for k, v in source_doc["headers"].items() if str(k).strip()}
            )
        try:
            status, _final_url, raw = self.fetch_local_bytes(
                url,
                method=str(source_doc.get("method") or "GET"),
                headers=merged_headers,
                params=source_doc.get("params") if isinstance(source_doc.get("params"), Mapping) else None,
                json_body=source_doc.get("json"),
                use_cookies=_setting_bool(source_doc.get("use_cookies"), False),
                cookie_profile=str(source_doc.get("cookie_profile") or ""),
                timeout=float(source_doc.get("timeout") or 15.0),
                max_bytes=2 * 1024 * 1024,
            )
            if status >= 400 or not raw:
                return None
            text = raw.decode("utf-8-sig", errors="replace").strip()
            if not text:
                return None
            if fmt == "ttml":
                return parse_ttml(
                    text,
                    lyrics_id=str(source_doc.get("id") or ""),
                    source_type=str(source_doc.get("source_type") or "lyrics"),
                )
            if fmt == "lrc":
                return _parse_lrc_text(
                    text,
                    language=str(source_doc.get("language") or ""),
                    lyrics_id=str(source_doc.get("id") or ""),
                )
            if fmt == "json_ttml":
                payload = json.loads(text)
                ttml_text = ""
                paths = source_doc.get("ttml_paths")
                if isinstance(paths, list):
                    for path in paths:
                        cand = _walk_json_path(payload, path)
                        if isinstance(cand, str) and cand.strip():
                            ttml_text = cand.strip()
                            break
                if not ttml_text:
                    return None
                return parse_ttml(
                    ttml_text,
                    lyrics_id=str(source_doc.get("id") or ""),
                    source_type=str(source_doc.get("source_type") or "lyrics"),
                )
            if fmt == "json_lines":
                payload = json.loads(text)
                return _parse_json_lines_lyrics(payload, source_doc)
        except Exception as exc:
            LOG.debug("Local lyrics fetch skipped: %s", exc)
            if log:
                log(f"Optional local lyrics fetch skipped ({type(exc).__name__})")
        return None

    def _clear_probe_cache(self) -> None:
        self._service_cert_cache.clear()
        self._playlist_probe_cache.clear()
        self._init_probe_cache.clear()

    def _probe_key(self, url: str, headers: Mapping[str, str], *options: Any) -> str:
        context = (
            self.session_id, self._probe_scope, self.service.ctx.cookie_profile(), url,
            sorted((k.lower(), v) for k, v in headers.items()), options,
        )
        return hashlib.sha256(json.dumps(context, separators=(",", ":")).encode()).hexdigest()

    @staticmethod
    def _cache_probe(cache: dict, key: str, value: Any) -> None:
        if len(cache) >= 64:
            cache.pop(next(iter(cache)), None)
        cache[key] = value

    def resolve_local_service_certificate(
        self,
        drm_doc: Mapping[str, Any],
        playback_headers: Mapping[str, str],
        *,
        origin: str | None = None,
        log: Callable[[str], None] | None = None,
    ) -> bytes | None:
        url = str(drm_doc.get("service_certificate_url") or "").strip()
        if not url:
            return None
        merged_headers = _resource_headers(origin, url, playback_headers)
        if isinstance(drm_doc.get("service_certificate_headers"), Mapping):
            merged_headers.update(
                {
                    str(k): str(v)
                    for k, v in drm_doc["service_certificate_headers"].items()
                    if str(k).strip()
                }
            )
        method = str(drm_doc.get("service_certificate_method") or "GET")
        cookies = _setting_bool(drm_doc.get("service_certificate_use_cookies"), False)
        profile = str(drm_doc.get("service_certificate_cookie_profile") or "")
        b64_path = drm_doc.get("service_certificate_b64_path")
        key = self._probe_key(url, merged_headers, method, cookies, profile, b64_path, dict(playback_headers))
        if not cookies and key in self._service_cert_cache:
            return self._service_cert_cache[key]
        try:
            status, _final_url, raw = self.fetch_local_bytes(
                url,
                method=method,
                headers=merged_headers,
                use_cookies=cookies, cookie_profile=profile,
                timeout=15.0,
                max_bytes=64 * 1024,
            )
            if status >= 400 or not raw:
                return None
            if isinstance(b64_path, list) and b64_path:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                b64_val = _walk_json_path(parsed, b64_path)
                if not isinstance(b64_val, str) or not b64_val.strip():
                    return None
                raw = base64.b64decode(b64_val.strip(), validate=False)
            if raw:
                if not cookies:
                    self._cache_probe(self._service_cert_cache, key, raw)
                return raw
        except Exception as exc:
            LOG.debug("Local service certificate fetch skipped: %s", exc)
            if log:
                log(f"Local DRM certificate fetch skipped ({type(exc).__name__})")
        return None

    def probe_local_hls_playlist(
        self, playlist_url: str, headers: Mapping[str, str]
    ) -> dict[str, Any]:
        url = str(playlist_url or "").strip()
        if not url:
            return {}
        key = self._probe_key(url, headers)
        if key in self._playlist_probe_cache:
            return dict(self._playlist_probe_cache[key])
        try:
            status, final_url, raw = self.fetch_local_bytes(
                url, headers=headers, timeout=15.0, max_bytes=2 * 1024 * 1024
            )
            if status >= 400 or not raw:
                return {}
            text = raw.decode("utf-8-sig", errors="replace").lstrip()
            if not text.startswith("#EXTM3U"):
                return {}
            probe = _parse_hls_media_probe(text, final_url or url)
            self._cache_probe(self._playlist_probe_cache, key, probe)
            return dict(probe)
        except Exception:
            LOG.debug("Local HLS playlist probe failed")
            return {}

    def probe_local_init_segment(
        self,
        init_url: str,
        byte_range: tuple[int, int] | None,
        headers: Mapping[str, str],
    ) -> dict[str, Any]:
        url = str(init_url or "").strip()
        if not url:
            return {}
        cache_key = self._probe_key(url, headers, byte_range)
        if cache_key in self._init_probe_cache:
            return dict(self._init_probe_cache[cache_key])
        fetch_range = byte_range if byte_range is not None else (0, 32767)
        try:
            status, _final_url, raw = self.fetch_local_bytes(
                url, headers=headers, byte_range=fetch_range, timeout=15.0, max_bytes=64 * 1024,
                allow_short=byte_range is None,
            )
            if status >= 400 or len(raw) < 8 or raw[4:8] not in {
                b"ftyp", b"moov", b"free", b"wide", b"styp", b"pssh", b"uuid",
            } or not 8 <= int.from_bytes(raw[:4], "big") <= len(raw):
                return {}
            scheme = ""
            kid = ""
            try:
                from ...downloader.cbcs_media.bmff import parse_init as bmff_parse_init

                parsed = bmff_parse_init(raw)
                for trk in parsed.tracks:
                    for entry in trk.sample_entries:
                        if entry.scheme and not scheme:
                            scheme = str(entry.scheme).strip().lower()
                        if entry.tenc is not None and entry.tenc.is_protected and entry.tenc.kid:
                            kid = entry.tenc.kid.hex().lower()
                            break
                    if kid:
                        break
            except Exception:
                pass
            if not kid:
                try:
                    from .. import pssh as pssh_tools

                    kids = pssh_tools.key_ids_from_init_segment(raw)
                    if kids:
                        kid = str(kids[0]).replace("-", "").strip().lower()
                except Exception:
                    pass
            result = {
                "has_init_map": True,
                "init_scheme": scheme,
                "init_kid": kid,
            }
            self._cache_probe(self._init_probe_cache, cache_key, result)
            return dict(result)
        except Exception:
            LOG.debug("Local init segment probe failed")
            return {}
