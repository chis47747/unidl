"""URSP v1 client executor, dynamic ``RemoteServiceProxy(Service)`` builder, and catalog manager.

Implements the **Cloud Brain, Client Network** contract from
``docs/remote-service-protocol.md``:
- All provider HTTP requests (login, catalog, manifest, license) run on the user's
  own network/proxy/cookie jar inside the mandatory client security sandbox.
- DRM license cryptographic operations run through whichever CDM the user selected
  for that service (local ``.wvd``/``.prd``, official Remote UniDL CDM, or custom Remote CDM).
- Official Remote UniDL services and user-defined custom URSP v1 servers stay strictly
  isolated in configuration, caching, and token/cookie boundaries.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import logging
import math
import re
import ssl
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter

from ..downloader.http_client import HttpClientError, redirect_headers, same_origin
from ..downloader.models import SegmentInfo, StreamInfo
from . import remotecdm as remote_cdm_mod
from .attachments import Attachment
from .cache import TokenStore, secure_token_tree
from .cdm import CdmError, system_of
from .chapters import Chapter
from .cloud_connect import CloudConnectError, normalize_cloud_server_url
from .config import Config
from .custom_remote_drm import (
    CustomRemoteDrmClient,
    build_decryptor_from_materials,
    normalize_custom_drm_materials,
    resolve_custom_drm_server,
)
from .delivery import DeliverySource, LiveSourceExpired, PlaybackSourceRenewal, VodSourceExpired
from .drm import register_custom_remote
from .flow import (
    SCOPE_FLOW,
    Ask,
    Back,
    Choice,
    Field,
    FlowContext,
)
from .i18n import get_translator, phrase, tr
from .lyrics import LyricLine, Lyrics, parse_ttml
from .network import NetworkSession, _build_base_ssl_context, _wrap_adapter_with_ssl_context
from .playback import DrmInfo, ExternalTrack, Playback, SubtitleReference
from .qr import QrPresentation
from .remote_service_protocol import (
    CLIENT_VERSION_HEADER,
    DEFAULT_MAX_RESPONSE_BYTES,
    REF_HEADER,
    URSP_PROTOCOL,
    URSP_VERSION_HEADER,
    RemoteServiceCache,
    RemoteServiceDescriptor,
    RemoteServiceServerSpec,
    SyncDiff,
    UrspProtocolError,
    UrspSandboxError,
    check_host_public_ips,
    current_client_version,
    encode_http_body,
    format_message_with_ref,
    format_min_client_version_error,
    is_client_version_supported,
    make_safe_remote_service_id,
    normalize_version_string,
    strip_sensitive_response_headers,
    validate_ca_bundle_pem,
    validate_fetch_url,
    validate_sidecar_filename,
    validate_ws_url,
    validated_setting_specs,
)
from .remote_unidl import _bool, active_key_profile, build_runtime_service_server, sync_active_fields
from .secureio import atomic_write_bytes, private_directory
from .service import AuthStatus, Service, ServiceContext
from .settings import Option, Setting, cookie_profile_setting
from .titles import Title, TitleKind

LOG = logging.getLogger(__name__)
# Suppress wire-level logging on client WebSocket connections so auth frames never leak.
_WS_SILENT_LOGGER = logging.getLogger("unidl.core.remote_service.ws_silent")
_WS_SILENT_LOGGER.addHandler(logging.NullHandler())
_WS_SILENT_LOGGER.setLevel(logging.WARNING)
_WS_SILENT_LOGGER.propagate = False
_MAX_WS_HANDLES = 4
_MAX_WS_OUTGOING_BYTES = 256 * 1024
_MAX_WS_RECV_BYTES = 2 * 1024 * 1024

_EXTRA_CA_LOCK = threading.Lock()
_TOKEN_LOCK = threading.RLock()
_EXTRA_CA_CACHE: dict[str, ssl.SSLContext] = {}
_REVOCATION_ERROR_CODES = frozenset(
    {"tier_not_allowed", "missing_scope", "service_disabled", "unknown_service"}
)


def _extract_server_ref(data: Any = None, response: Any = None) -> str:
    """Read Reference No. from JSON ``error.ref`` / ``ref`` or HTTP ``X-UniDL-Ref``."""
    if isinstance(data, Mapping):
        err = data.get("error")
        if isinstance(err, Mapping) and err.get("ref"):
            return str(err.get("ref") or "").strip()
        if data.get("ref"):
            return str(data.get("ref") or "").strip()
    headers = getattr(response, "headers", None)
    if headers is not None:
        hdr = headers.get(REF_HEADER) or headers.get(REF_HEADER.lower())
        if hdr:
            return str(hdr).strip()
    return ""


def format_access_revoked_error(service_name: str, *, fallback: str = "") -> str:
    """Return a localized notice when a remote service is no longer authorized."""
    return tr(
        "remote_service.access_revoked",
        default=fallback
        or f"Your account tier or permissions no longer allow access to {service_name}. It has been removed from your list.",
        service=service_name,
    )


def _supported_transport_ciphers() -> list[str]:
    """Advertise local stream transport ciphers only when the active downloader supports them."""
    import sys

    try:
        from ..downloader.transport_cipher import SUPPORTED_TRANSPORT_CIPHERS
    except Exception:
        return []
    for mod_name in ("unidl.downloader.downloader", "unidl.downloader.cli"):
        loaded = sys.modules.get(mod_name)
        if loaded is not None and not hasattr(loaded, "transport_cipher_context"):
            return []
    return list(SUPPORTED_TRANSPORT_CIPHERS)


def verify_remote_service_access(
    server: RemoteServiceServerSpec,
    descriptor: RemoteServiceDescriptor,
    *,
    session: requests.Session | None = None,
    timeout: float = 6.0,
) -> UrspProtocolError | None:
    """Perform a quota-free access probe (``action=auth_status``) for a remote service.

    Returns ``None`` when access is allowed or the server cannot be reached (offline/timeout),
    and returns ``UrspProtocolError`` only on explicit protocol-level revocation
    or client version rejection (426).
    """
    try:
        base = _check_server_url(server.endpoint, allow_http=server.allow_http)
    except UrspProtocolError:
        return None
    http = session or NetworkSession()
    owns = session is None
    if owns:
        http.trust_env = False
    client_ver = current_client_version()
    client_caps: dict[str, Any] = {"transport_ciphers": _supported_transport_ciphers()}
    if client_ver:
        client_caps["client_version"] = client_ver
    deadline = max(3.0, min(float(timeout), float(server.timeout)))
    try:
        resp = http.post(
            f"{base}/v1/services/{descriptor.id}/sessions",
            headers=_ursp_headers(server.token),
            json={
                "action": "auth_status",
                "input": "",
                "settings": {},
                "locale": get_translator().locale or "en",
                "profile": "",
                "client_capabilities": client_caps,
            },
            timeout=deadline,
            allow_redirects=False,
        )
        if 300 <= resp.status_code < 400:
            return None
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if isinstance(data, dict):
            sid = str(data.get("session_id") or "").strip()
            state = str(data.get("state") or "").strip().lower()
            terminal = state in {"auth_status", "error"} or (
                state == "done" and not data.get("playback")
            )
            if sid and sid not in {".", ".."} and not terminal:
                try:
                    http.delete(
                        f"{base}/v1/sessions/{quote(sid, safe='')}",
                        headers=_ursp_headers(server.token),
                        timeout=deadline,
                        allow_redirects=False,
                    )
                except requests.RequestException:
                    LOG.debug("Could not release remote access probe")
    except requests.RequestException:
        return None
    finally:
        if owns:
            try:
                http.close()
            except Exception:
                pass

    err = data.get("error") if isinstance(data, dict) else None
    code = str(err.get("code") or "").strip().lower() if isinstance(err, dict) else ""
    raw_msg = str(err.get("message") or "").strip() if isinstance(err, dict) else ""
    ref = _extract_server_ref(data, resp)
    if resp.status_code == 426 or code == "client_version_too_old":
        min_ver = (
            normalize_version_string(err.get("min_client_version"))
            if isinstance(err, dict)
            else ""
        ) or descriptor.min_client_version
        msg = format_min_client_version_error(min_ver) if min_ver else (raw_msg or "Upgrade UniDL")
        return UrspProtocolError(
            msg, code="client_version_too_old", status_code=426, min_client_version=min_ver, ref=ref
        )
    if code in _REVOCATION_ERROR_CODES:
        return UrspProtocolError(
            format_access_revoked_error(descriptor.name, fallback=raw_msg),
            code=code,
            status_code=resp.status_code,
            ref=ref,
        )
    return None


def _ssl_context_with_extra_ca(ca_bundle_pem: str) -> ssl.SSLContext:
    """Build (and cache) a strict TLS SSLContext combining default/certifi roots and extra CA PEMs."""
    digest = hashlib.sha256(ca_bundle_pem.encode("utf-8")).hexdigest()
    with _EXTRA_CA_LOCK:
        cached = _EXTRA_CA_CACHE.get(digest)
        if cached is not None:
            return cached
    context = _build_base_ssl_context(True)
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    try:
        context.load_verify_locations(cadata=ca_bundle_pem)
    except (ssl.SSLError, ValueError) as exc:
        raise UrspSandboxError(
            f"Invalid ca_bundle_pem in http_fetch: {exc}",
            code="invalid_ca_bundle",
        ) from exc
    with _EXTRA_CA_LOCK:
        if len(_EXTRA_CA_CACHE) >= 16:
            _EXTRA_CA_CACHE.clear()
        _EXTRA_CA_CACHE[digest] = context
    return context


def _apply_extra_ca_context(session: requests.Session, context: ssl.SSLContext) -> None:
    """Mount a scoped SSLContext adapter on ``session`` for ``https://`` requests only."""
    previous = session.adapters.get("https://")
    base_adapter = previous if isinstance(previous, HTTPAdapter) else HTTPAdapter()
    replacement = _wrap_adapter_with_ssl_context(base_adapter, context)
    session.mount("https://", replacement)
    if isinstance(previous, HTTPAdapter):
        try:
            previous.close()
        except Exception:
            pass


def _token_digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:24]


def _ursp_token_filename(key: str) -> str:
    """Keep readable legacy names; never lose information by truncation or substitution."""
    key = str(key or "").strip()
    stem = re.sub(r"[^a-zA-Z0-9._-]", "_", key)[:64].strip(".")
    if not stem:
        raise UrspSandboxError("storage_op token key is invalid")
    if stem != key or stem.lower().endswith(".json.json"):
        return f"{stem[:32]}~{_token_digest(key)}.json"
    return stem if stem.lower().endswith(".json") else f"{stem}.json"


def _read_token(store: TokenStore, name: str) -> dict[str, Any] | None:
    try:
        record = store.read(name)
    except (UnicodeError, RecursionError):
        return None
    if record is not None and "value" not in record:
        # Older writers stored the object directly. Never send TokenStore's
        # local path or save timestamp back to a remote workflow.
        payload = {k: v for k, v in record.items() if k not in {"saved_at", "_cache_file"}}
        if not payload:
            return None
        return {"value": payload}
    return record


def _usable_token(record: object) -> bool:
    if not isinstance(record, dict) or record.get("value") in (None, "", {}, []):
        return False
    if "expires_at" not in record:
        return True
    try:
        expiry = float(record["expires_at"])
        return math.isfinite(expiry) and expiry > time.time()
    except (TypeError, ValueError, OverflowError):
        return False


def _token_slot(store: TokenStore, key: str) -> tuple[str, dict[str, Any] | None]:
    # Distinguish e.g. "state" from "state.json" and case-only variants on
    # case-insensitive volumes. Always check an existing disambiguated slot first.
    digest = _token_digest(key)
    name = _ursp_token_filename(key)
    alternate = f"~{digest}.json"
    if store.resolve(alternate):
        return alternate, _read_token(store, alternate)
    record = _read_token(store, name)
    if record and record.get("ursp_key_id", digest) != digest:
        return alternate, None
    return name, record


def _migrate_ursp_token_dir(legacy_dir: Path, target_dir: Path) -> None:
    """Adopt old filenames once. Keep conflicts outside the active token namespace."""
    if legacy_dir.is_symlink() or target_dir.is_symlink():
        return

    def read(raw: bytes) -> dict:
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            return {}
        return data if isinstance(data, dict) else {}

    def adopt(src: Path, dest: Path) -> None:
        if src.is_symlink() or not src.is_file() or dest.is_symlink():
            return
        try:
            incoming = src.read_bytes()
            if dest.exists():
                current = dest.read_bytes()
                if incoming != current:
                    existing = read(current)
                    # A missing payload is recoverable. Never revive a signed-out
                    # or expired session, or guess between two different sessions.
                    recover = (
                        _usable_token(read(incoming))
                        and not (existing.keys() - {"saved_at"})
                    )
                    backup = current if recover else incoming
                    suffix = hashlib.sha256(backup).hexdigest()[:24]
                    atomic_write_bytes(dest.with_name(f"{dest.name}.{suffix}.bak"), backup)
                    if recover:
                        atomic_write_bytes(dest, incoming)
            else:
                atomic_write_bytes(dest, incoming)
            src.unlink()
        except OSError:
            LOG.warning("Remote login cache migration incomplete; retained original file")

    if not legacy_dir.is_dir() and not target_dir.is_dir():
        return
    secure_token_tree(target_dir)
    # Normalize the current directory first, then import the previous scope.
    for directory in dict.fromkeys((target_dir, legacy_dir)):
        if not directory.is_dir():
            continue
        for src in sorted(directory.iterdir()):
            if not src.name.lower().endswith(".json"):
                continue
            name = src.name
            while name.lower().endswith(".json.json"):
                name = name[:-5]
            dest = target_dir / name
            if src != dest:
                adopt(src, dest)
    if legacy_dir != target_dir:
        try:
            legacy_dir.rmdir()
        except OSError:
            pass


def _setting_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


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
                if uri not in key_uris and len(key_uris) < 16:
                    key_uris.append(uri)
                sig = (uri, method, keyformat.lower(), key_id.lower())
                if sig not in seen_keys and len(hls_keys) < 16:
                    seen_keys.add(sig)
                    hls_keys.append(
                        {
                            "uri": uri,
                            "method": method,
                            "keyformat": keyformat,
                            "key_id": key_id,
                        }
                    )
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
    }


def _ursp_headers(token: str) -> dict[str, str]:
    client_ver = current_client_version()
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
        "Content-Type": "application/json",
        "User-Agent": f"unidl/{client_ver}" if client_ver else "unidl",
        URSP_VERSION_HEADER: "1",
    }
    if client_ver:
        headers[CLIENT_VERSION_HEADER] = client_ver
    clean = str(token or "").strip()
    if clean:
        headers["Authorization"] = f"Bearer {clean}"
    return headers


def _check_server_url(endpoint: str, *, allow_http: bool) -> str:
    try:
        return normalize_cloud_server_url(endpoint, require_https=not allow_http)
    except CloudConnectError as exc:
        raise UrspSandboxError(str(exc), code="invalid_endpoint") from exc


def fetch_server_services(
    server: RemoteServiceServerSpec,
    *,
    session: requests.Session | None = None,
) -> tuple[str, list[RemoteServiceDescriptor]]:
    """Fetch ``GET {endpoint}/v1/services`` from any URSP v1 server."""
    base = _check_server_url(server.endpoint, allow_http=server.allow_http)
    http = session or NetworkSession()
    if session is None:
        http.trust_env = False
    try:
        resp = http.get(
            f"{base}/v1/services",
            headers=_ursp_headers(server.token),
            timeout=max(5.0, float(server.timeout)),
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise UrspProtocolError(
            f"Could not reach remote service server {server.name}: {exc}",
            code="offline",
        ) from exc

    if 300 <= resp.status_code < 400:
        raise UrspProtocolError(
            f"Server returned redirect ({resp.status_code}); refused to protect credentials",
            code="redirect_refused",
            status_code=resp.status_code,
        )
    hdr_ref = _extract_server_ref(None, resp)
    if resp.status_code == 401:
        raise UrspProtocolError(
            "API key rejected (401)", code="unauthorized", status_code=401, ref=hdr_ref
        )
    if resp.status_code == 403:
        raise UrspProtocolError(
            "Access denied (403)", code="forbidden", status_code=403, ref=hdr_ref
        )
    if resp.status_code == 429:
        raise UrspProtocolError(
            "Rate limit reached (429)", code="rate_limited", status_code=429, ref=hdr_ref
        )
    if resp.status_code >= 400:
        raise UrspProtocolError(
            f"Server returned HTTP {resp.status_code}",
            code="http_error",
            status_code=resp.status_code,
            ref=hdr_ref,
        )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise UrspProtocolError(
            "Server did not return valid JSON", code="invalid_json", ref=hdr_ref
        ) from exc

    if not isinstance(payload, Mapping) or str(payload.get("protocol") or "") != URSP_PROTOCOL:
        raise UrspProtocolError(
            "Unsupported or missing URSP v1 protocol header", code="unsupported_protocol"
        )
    server_name = str(payload.get("server_name") or server.name).strip() or server.name
    descriptors: list[RemoteServiceDescriptor] = []
    rows = payload.get("services")
    if not isinstance(rows, list):
        raise UrspProtocolError("Expected a service catalog list", code="invalid_envelope")
    for item in rows:
        if isinstance(item, Mapping):
            desc = RemoteServiceDescriptor.from_dict(item)
            if desc is not None:
                descriptors.append(desc)
    if rows and not descriptors:
        raise UrspProtocolError("No valid service descriptors", code="invalid_envelope")
    return server_name, descriptors


# ------------------------------------------------------- client effect exec


@dataclass
class _LocalCdmHandle:
    system: str
    remote_cdm: Any | None = None
    local_cdm: Any | None = None
    session_id: Any = None


@dataclass
class _WsHandle:
    conn: Any
    close_frames: list[str | bytes] = field(default_factory=list)
    auto_replies: list[dict[str, Any]] = field(default_factory=list)
    subprotocol: str = ""


def _ws_library_available() -> bool:
    try:
        import websockets.sync.client  # noqa: F401

        return True
    except Exception:
        return False


def _decode_ws_outgoing_frame(spec: Any) -> str | bytes:
    if isinstance(spec, Mapping):
        ftype = str(spec.get("type") or "text").strip().lower()
        if ftype == "binary":
            raw = base64.b64decode(str(spec.get("data_b64") or ""), validate=False)
            if len(raw) > _MAX_WS_OUTGOING_BYTES:
                raise UrspSandboxError("WebSocket outgoing binary frame exceeds 256 KiB limit")
            return raw
        txt = str(spec.get("text") or "")
        if len(txt.encode("utf-8")) > _MAX_WS_OUTGOING_BYTES:
            raise UrspSandboxError("WebSocket outgoing text frame exceeds 256 KiB limit")
        return txt
    txt = str(spec)
    if len(txt.encode("utf-8")) > _MAX_WS_OUTGOING_BYTES:
        raise UrspSandboxError("WebSocket outgoing text frame exceeds 256 KiB limit")
    return txt


def _encode_ws_incoming_frame(raw: str | bytes | bytearray) -> tuple[dict[str, Any], int]:
    if isinstance(raw, (bytes, bytearray)):
        buf = bytes(raw)
        return {"type": "binary", "data_b64": base64.b64encode(buf).decode("ascii")}, len(buf)
    txt = str(raw)
    return {"type": "text", "text": txt}, len(txt.encode("utf-8"))


def _parse_ws_auto_replies(raw_rules: Any) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    if not isinstance(raw_rules, list):
        return rules
    for item in raw_rules[:16]:
        if not isinstance(item, Mapping) or not item.get("match") or "reply" not in item:
            continue
        rules.append(
            {
                "match": str(item["match"]),
                "exact": _setting_bool(item.get("exact"), False),
                "suppress": _setting_bool(item.get("suppress"), True),
                "reply": _decode_ws_outgoing_frame(item["reply"]),
            }
        )
    return rules


def _ws_close_code(exc_or_conn: Any) -> int | None:
    rcvd = getattr(exc_or_conn, "rcvd", None)
    if rcvd is not None and getattr(rcvd, "code", None) is not None:
        return int(rcvd.code)
    code = getattr(exc_or_conn, "close_code", None)
    if code is not None:
        return int(code)
    code = getattr(exc_or_conn, "code", None)
    if isinstance(code, int):
        return code
    return None


class _ProviderSession(NetworkSession):
    def resolve_redirects(self, *args, **kwargs):
        # Requests otherwise drains even a streamed redirect to prepare Response.next.
        # Only _provider_response may follow a redirect after validating each hop.
        return iter(())


def _resource_headers(origin: str | None, target: str, headers: Mapping[str, str]) -> dict[str, str]:
    try:
        return redirect_headers(origin or "", target, dict(headers))
    except (HttpClientError, ValueError, AttributeError):
        # No trusted base (e.g. inline JSON). Target validation still runs
        # inside the optional fetch, where malformed resources can be skipped.
        return redirect_headers("", target, dict(headers), crossed_origin=True)


def _gzip_unsupported(response: requests.Response) -> bool:
    if response.status_code == 415:
        return True
    if response.status_code != 400:
        return False
    try:
        data = response.json()
    except ValueError:
        return False
    error = data.get("error") if isinstance(data, Mapping) else None
    return isinstance(error, Mapping) and error.get("code") in (
        "unsupported_content_encoding", "unsupported_gzip", "gzip_not_supported",
    )


def _read_provider_body(
    response: requests.Response, limit: int, byte_range: tuple[int, int] | None = None,
    *, allow_short: bool = False,
) -> bytes:
    """Bound decoded data, including when a server ignores Range."""
    start = 0
    expected = None
    if byte_range and response.status_code < 400:
        first, last = byte_range
        expected = last - first + 1
        if response.status_code == 206:
            match = re.fullmatch(
                r"bytes\s+(\d+)-(\d+)/(\d+|\*)", (response.headers.get("Content-Range") or "").strip(), re.I
            )
            if not match or int(match[1]) != first:
                raise UrspSandboxError("Incorrect Content-Range start")
            end = int(match[2])
            size = None if match[3] == "*" else int(match[3])
            if end < first or (size is not None and end >= size) or (
                end != last and not (allow_short and end < last and size == end + 1)
            ):
                raise UrspSandboxError("Incorrect Content-Range end")
            expected = end - first + 1
        elif response.status_code == 200 and last < limit:
            start = first
        else:
            raise UrspSandboxError("Provider did not honor requested byte range")
    chunks = response.iter_content(chunk_size=16384) if hasattr(response, "iter_content") else (response.content,)
    data = bytearray()
    for chunk in chunks:
        if expected is not None and response.status_code == 200:
            data.extend(chunk[:start + expected - len(data)])
            if len(data) == start + expected:
                break
        else:
            if len(data) + len(chunk) > limit:
                raise UrspSandboxError("HTTP response exceeds max limit", code="body_too_large")
            data.extend(chunk)
    if expected is not None and len(data) - start != expected and not (
        allow_short and response.status_code == 200 and len(data) > start
    ):
        raise UrspSandboxError("Incorrect byte range length")
    return bytes(data[start:])


class RemoteServiceSessionClient:
    """Drives one URSP v1 session and executes client-side effects inside the sandbox."""

    def __init__(
        self,
        *,
        server: RemoteServiceServerSpec,
        descriptor: RemoteServiceDescriptor,
        service: RemoteServiceProxy,
        control_session: requests.Session | None = None,
        provider_session_factory: Callable[[], requests.Session] | None = None,
        skip_dns_check: bool = False,
    ):
        self.server = server
        self.descriptor = descriptor
        self.service = service
        self.base_url = _check_server_url(server.endpoint, allow_http=server.allow_http)
        self.session_id: str = ""
        self._owns_control = control_session is None
        self._control = control_session or NetworkSession()
        if control_session is None:
            self._control.trust_env = False
        self._provider_factory = provider_session_factory
        self._ws_factory: Callable[..., Any] | None = None
        self._skip_dns_check = skip_dns_check
        self._cdm_handles: dict[str, _LocalCdmHandle] = {}
        self._ws_handles: dict[str, _WsHandle] = {}
        self._drm_clients: dict[str, CustomRemoteDrmClient] = {}
        self._sidecars: dict[str, ExternalTrack] = {}
        self._pending_cleanups: dict[str, dict[str, Any]] = {}
        self._probe_scope = ""
        self._gzip_requests: bool = True
        self._service_cert_cache: dict[str, bytes] = {}
        self._init_probe_cache: dict[str, dict[str, Any]] = {}
        self._playlist_probe_cache: dict[str, dict[str, Any]] = {}
        self.playback_handles: dict[int, str] = {}

    def _call_control(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        headers = _ursp_headers(self.server.token)
        req_kwargs: dict[str, Any] = {
            "timeout": max(5.0, float(self.server.timeout)),
            "allow_redirects": False,
        }
        sent_gzip = False
        if body is not None:
            raw_json = json.dumps(body, separators=(",", ":")).encode("utf-8")
            if self._gzip_requests and len(raw_json) >= 1024:
                compressed = gzip.compress(raw_json, compresslevel=6)
                if len(compressed) + 32 < len(raw_json):
                    headers["Content-Encoding"] = "gzip"
                    req_kwargs["data"] = compressed
                    sent_gzip = True
            if not sent_gzip:
                req_kwargs["json"] = body

        try:
            resp = self._control.request(
                method,
                f"{self.base_url}{path}",
                headers=headers,
                **req_kwargs,
            )
            if sent_gzip and _gzip_unsupported(resp):
                # Graceful fallback for third-party URSP servers without gzip request decoding
                self._gzip_requests = False
                retry_headers = _ursp_headers(self.server.token)
                resp = self._control.request(
                    method,
                    f"{self.base_url}{path}",
                    headers=retry_headers,
                    json=body,
                    timeout=max(5.0, float(self.server.timeout)),
                    allow_redirects=False,
                )
        except requests.RequestException as exc:
            raise UrspProtocolError(
                f"Remote service server unreachable: {exc}", code="offline"
            ) from exc

        if 300 <= resp.status_code < 400:
            raise UrspProtocolError(
                f"Remote service server returned redirect ({resp.status_code})",
                code="redirect_refused",
                status_code=resp.status_code,
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise UrspProtocolError(
                f"Invalid JSON from remote service server (HTTP {resp.status_code})",
                code="invalid_json",
                status_code=resp.status_code,
                ref=_extract_server_ref(None, resp),
            ) from exc
        if resp.status_code >= 400 or (isinstance(data, dict) and data.get("state") == "error"):
            err = data.get("error") if isinstance(data, dict) else None
            ref = _extract_server_ref(data, resp)
            if isinstance(err, dict) and ref and not err.get("ref"):
                err["ref"] = ref
            msg = (
                str(err.get("message") or "") if isinstance(err, dict) else str(data)
            ) or f"HTTP {resp.status_code}"
            code = str(err.get("code") or "http_error").strip().lower() if isinstance(err, dict) else "http_error"
            min_ver = (
                normalize_version_string(err.get("min_client_version"))
                if isinstance(err, dict)
                else ""
            )
            if code == "client_version_too_old" or resp.status_code == 426:
                code = "client_version_too_old"
                effective_min = min_ver or self.descriptor.min_client_version
                if effective_min:
                    msg = format_min_client_version_error(effective_min)
                raise UrspProtocolError(
                    msg,
                    code=code,
                    status_code=resp.status_code,
                    min_client_version=effective_min,
                    ref=ref,
                )
            if code in _REVOCATION_ERROR_CODES and method != "DELETE":
                localized = format_access_revoked_error(self.descriptor.name, fallback=msg)
                self.service._notify_access_revoked(code, localized)
                raise UrspProtocolError(
                    localized, code=code, status_code=resp.status_code, ref=ref
                )
            if resp.status_code < 400:
                return data
            raise UrspProtocolError(msg, code=code, status_code=resp.status_code, ref=ref)
        if not isinstance(data, dict):
            raise UrspProtocolError("Expected JSON object envelope", code="invalid_envelope")
        return data

    def start_action(
        self,
        *,
        action: str,
        user_input: str = "",
        settings: dict[str, Any] | None = None,
        locale: str = "",
        profile: str = "",
    ) -> dict[str, Any]:
        resolved_locale = str(locale or "").strip() or get_translator().locale or "en"
        custom_drm_overrides: list[str] = []
        if self.server.is_official:
            chosen_backend = str(self.service.settings.get("custom_drm_backend", "") or "").strip()
            if chosen_backend and chosen_backend.lower() not in {
                "auto",
                "default",
                "remote_unidl",
                "remote unidl cloud",
            }:
                for sys_id in self.descriptor.drm_systems:
                    low = str(sys_id or "").strip().lower()
                    if low and low not in {"widevine", "playready", "monalisa"}:
                        custom_drm_overrides.append(low)
        client_caps: dict[str, Any] = {
            "http_batch": True,
            "http_body_mode": True,
            "request_gzip": True,
            "cdm_op": True,
            "drm_op": True,
            "cleanup_op": True,
            "ws_op": _ws_library_available() or self._ws_factory is not None,
            "manifest_variants": True,
            "track_annotations": True,
            "prepare_drm_probe": True,
            "json_source_renewal": True,
            "local_lyrics_source": True,
            "local_service_cert": True,
            "output_preferences": {
                "fetch_chapters": self.service.fetch_chapters_enabled(),
                "fetch_attachments": self.service.fetch_attachments_enabled(),
                "embed_lyrics": _setting_bool(self.service.settings.get("embed_lyrics"), True),
                "download_attachments": _setting_bool(
                    self.service.settings.get("download_attachments"), True
                ),
                "embed_chapters": _setting_bool(
                    self.service.settings.get("embed_chapters"), True
                ),
            },
            "custom_drm_override": custom_drm_overrides,
            "transport_ciphers": _supported_transport_ciphers(),
            "gzip_body": True,
            "max_response_bytes": DEFAULT_MAX_RESPONSE_BYTES,
        }
        client_ver = current_client_version()
        if client_ver:
            client_caps["client_version"] = client_ver
        env = self._call_control(
            "POST",
            f"/v1/services/{self.descriptor.id}/sessions",
            {
                "action": action,
                "input": user_input,
                "settings": dict(settings or {}),
                "locale": resolved_locale,
                "profile": profile,
                "client_capabilities": client_caps,
            },
        )
        sid = str(env.get("session_id") or "").strip()
        if sid:
            self.session_id = sid
        return env

    def step(
        self, *, step_id: str, event: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if not self.session_id:
            raise UrspProtocolError("No active remote service session", code="no_session")
        return self._call_control(
            "POST",
            f"/v1/sessions/{self.session_id}/step",
            {"step_id": step_id, "event": event, "data": dict(data or {})},
        )

    def start_hook(self, *, hook: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.session_id:
            raise UrspProtocolError("No active remote service session", code="no_session")
        return self._call_control(
            "POST",
            f"/v1/sessions/{self.session_id}/hook",
            {"hook": hook, "payload": payload},
        )

    def close(self) -> None:
        self._clear_probe_cache()
        self._run_pending_cleanups()
        self._close_all_ws()
        self._close_all_cdms()
        self._close_all_drm_clients()
        sid = self.session_id
        self.session_id = ""
        try:
            if sid:
                self._call_control("DELETE", f"/v1/sessions/{sid}")
        except Exception:
            LOG.debug("Could not close remote session")
        finally:
            if self._owns_control:
                self._control.close()

    def run_hook_to_completion(
        self,
        *,
        hook: str,
        payload: dict[str, Any],
        log: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Run a URSP ``/hook`` call, transparently executing any nested client effects."""
        env = self.start_hook(hook=hook, payload=payload)
        while True:
            for line in env.get("notices") or ():
                if log:
                    log(str(line))
            state = str(env.get("state") or "")
            if state == "hook_result":
                res = env.get("hook_result")
                return res if isinstance(res, dict) else {}
            if state == "effect":
                eff = env.get("effect") or {}
                step_id = str(env.get("step_id") or "")
                try:
                    ev_name, ev_data = self.execute_effect(eff, log=log)
                except Exception as exc:
                    env = self.step(
                        step_id=step_id,
                        event="effect_error",
                        data={"message": str(exc)},
                    )
                else:
                    env = self.step(step_id=step_id, event=ev_name, data=ev_data)
                continue
            if state == "error":
                err = env.get("error") or {}
                raise UrspProtocolError(
                    str(err.get("message") or "Remote service hook failed"),
                    code=str(err.get("code") or "hook_error"),
                    ref=str(err.get("ref") or ""),
                )
            return {}

    # --------------------------------------------------------- effect runner

    def execute_effect(
        self,
        effect: Mapping[str, Any],
        *,
        log: Callable[[str], None] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        eff_type = str(effect.get("type") or "").strip().lower()
        if eff_type == "http_fetch":
            return "http_result", self._exec_http_fetch(effect)
        if eff_type == "http_batch":
            return "http_batch_result", self._exec_http_batch(effect)
        if eff_type == "cdm_op":
            return "cdm_result", self._exec_cdm_op(effect, log=log)
        if eff_type == "drm_op":
            return self._exec_drm_op(effect, log=log)
        if eff_type == "storage_op":
            return "storage_result", self._exec_storage_op(effect)
        if eff_type == "cleanup_op":
            return "cleanup_result", self._exec_cleanup_op(effect)
        if eff_type == "ws_op":
            return "ws_result", self._exec_ws_op(effect)
        raise UrspSandboxError(f"Unsupported effect type '{eff_type}'", code="unknown_effect")

    def _exec_cleanup_op(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        op = str(effect.get("op") or "").strip().lower()
        cid = str(effect.get("id") or "").strip()
        if len(cid) > 64:
            raise UrspProtocolError("cleanup_op id exceeds 64 characters")
        if not cid:
            raise UrspProtocolError("cleanup_op missing id")
        if op == "clear":
            self._pending_cleanups.pop(cid, None)
            return {"ok": True}
        if op == "register":
            if "http" not in self.descriptor.permissions:
                raise UrspSandboxError("Service did not declare 'http' permission")
            if self.server.needs_permission_review(self.descriptor):
                raise UrspSandboxError("Custom remote service requires permission approval")
            req = effect.get("request")
            if not isinstance(req, Mapping):
                raise UrspProtocolError("cleanup_op register missing request")
            url, host, port = validate_fetch_url(
                str(req.get("url") or ""), self.descriptor.allowed_hosts
            )
            if not self._skip_dns_check:
                check_host_public_ips(host, port, via_proxy=bool(self.service.ctx.proxy))
            if len(self._pending_cleanups) >= 16 and cid not in self._pending_cleanups:
                raise UrspProtocolError("Too many pending cleanups (maximum 16)")
            self._pending_cleanups[cid] = {
                "method": str(req.get("method") or "POST").upper(),
                "url": url,
                "params": dict(req.get("params") or {}) if isinstance(req.get("params"), Mapping) else {},
                "headers": dict(req.get("headers") or {}) if isinstance(req.get("headers"), Mapping) else {},
                "body_b64": str(req.get("body_b64") or ""),
                "use_cookies": _setting_bool(req.get("use_cookies"), False),
                "cookie_profile": str(req.get("cookie_profile") or ""),
                "timeout": max(1.0, min(10.0, float(req.get("timeout") or 5.0))),
            }
            return {"ok": True}
        raise UrspSandboxError(f"Unsupported cleanup_op '{op}'")

    def _run_pending_cleanups(self) -> None:
        if not self._pending_cleanups:
            return
        items = list(self._pending_cleanups.values())
        self._pending_cleanups.clear()

        def release(spec):
            try:
                self._exec_http_fetch({
                    **spec, "follow_redirects": False, "body_mode": "none",
                    "timeout": min(5.0, spec["timeout"]),
                })
            except Exception:
                LOG.debug("Deferred remote cleanup request failed")

        # Retain the caller's cancellation and cleanup deadline on worker threads.
        if len(items) == 1:
            release(items[0])
        else:
            with ThreadPoolExecutor(max_workers=4) as pool:
                for spec in items:
                    pool.submit(copy_context().run, release, spec)

    def _can_use_cookies(self) -> bool:
        return self.server.permits_cookie_use(self.descriptor)

    def _can_read_cookies(self) -> bool:
        return self.server.permits_cookie_read(self.descriptor)

    def _build_provider_session(self, *, use_cookies: bool, cookie_profile: str) -> requests.Session:
        if self._provider_factory is not None:
            return self._provider_factory()
        # Use user's service-level proxy and (only if allowed) local cookie jar.
        cookie_svc_id = self.service._cookie_service_id()
        sess = _ProviderSession()
        sess.trust_env = False
        if self.service.ctx.proxy:
            sess.proxies = {"http": self.service.ctx.proxy, "https": self.service.ctx.proxy}
        if use_cookies and self._can_use_cookies() and cookie_svc_id:
            jar = self.service.ctx.cookie_store.jar_for(
                cookie_svc_id,
                cookie_profile or self.service.ctx.cookie_profile(),
            )
            if jar is not None:
                sess.cookies.update(jar)
        return sess

    def _provider_url(self, url: str) -> str:
        safe, host, port = validate_fetch_url(url.strip(), self.descriptor.allowed_hosts, allow_http=False)
        if not self._skip_dns_check:
            check_host_public_ips(host, port, via_proxy=bool(self.service.ctx.proxy))
        return safe

    @contextmanager
    def _provider_response(
        self, method, url, *, headers, params, timeout, use_cookies, cookie_profile,
        body=None, json_body=None, max_hops=3, extra_ssl_ctx=None,
    ) -> Iterator[requests.Response]:
        """One transport boundary for workflow effects, cleanups and local probes."""
        if "http" not in self.descriptor.permissions:
            raise UrspSandboxError("Service did not declare 'http' permission")
        if self.server.needs_permission_review(self.descriptor):
            raise UrspSandboxError(
                "Custom remote service requires permission approval before network access",
                code="permission_review_required",
            )
        current = self._provider_url(url)
        session = self._build_provider_session(use_cookies=use_cookies, cookie_profile=cookie_profile)
        try:
            if extra_ssl_ctx is not None and isinstance(session, requests.Session):
                _apply_extra_ca_context(session, extra_ssl_ctx)
            for hop in range(max_hops + 1):
                options = {"json": json_body} if json_body is not None else {"data": body}
                if isinstance(session, requests.Session):
                    options["stream"] = True
                response = session.request(
                    method, current, headers=headers, params=params, timeout=timeout,
                    allow_redirects=False, **options,
                )
                try:
                    code = response.status_code
                    if not max_hops or code not in {301, 302, 303, 307, 308}:
                        yield response
                        return
                    location = response.headers.get("Location")
                    if not location or hop >= max_hops:
                        raise UrspSandboxError("Unable to follow provider redirect")
                    target = self._provider_url(urljoin(current, location))
                finally:
                    if hasattr(response, "close"):
                        response.close()
                params = None
                if (code == 303 and method != "HEAD") or (code in {301, 302} and method == "POST"):
                    method, body, json_body = "GET", None, None
                    headers = {k: v for k, v in headers.items() if k.lower() not in {
                        "content-length", "content-type", "transfer-encoding", "content-encoding",
                    }}
                if not same_origin(current, target):
                    if method not in {"GET", "HEAD"} or body or json_body is not None:
                        raise UrspSandboxError("Cannot forward a provider request body across origins")
                    headers = redirect_headers(current, target, headers)
                    # Never carry a cookie jar, session auth or extra trust roots across origins.
                    if self._provider_factory is None:
                        session.close()
                    session = self._build_provider_session(use_cookies=False, cookie_profile="")
                current = target
        finally:
            if self._provider_factory is None:
                session.close()

    def _exec_http_fetch(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        raw_url = str(effect.get("url") or "").strip()
        method = str(effect.get("method") or "GET").strip().upper()
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
            raise UrspSandboxError(f"Unsupported HTTP method '{method}'")

        req_headers = {
            str(k): str(v)
            for k, v in (effect.get("headers") or {}).items()
            if str(k).strip()
        }
        req_params = effect.get("params") if isinstance(effect.get("params"), Mapping) else None
        raw_body = b""
        if effect.get("body_b64"):
            raw_body = base64.b64decode(str(effect["body_b64"]), validate=False)

        use_cookies = _setting_bool(effect.get("use_cookies"), False)
        cookie_profile = str(effect.get("cookie_profile") or "").strip()
        follow_redirects = _setting_bool(effect.get("follow_redirects"), True)
        timeout = max(1.0, min(60.0, float(effect.get("timeout") or 30.0)))
        ca_bundle_pem = validate_ca_bundle_pem(effect.get("ca_bundle_pem"))
        if ca_bundle_pem:
            if not self.server.is_official and "tls_ca" not in self.descriptor.permissions:
                raise UrspSandboxError(
                    "Custom remote service must declare 'tls_ca' permission to supply extra CA certificates",
                    code="tls_ca_not_allowed",
                )
            extra_ssl_ctx = _ssl_context_with_extra_ca(ca_bundle_pem)
        else:
            extra_ssl_ctx = None

        try:
            with self._provider_response(
                method, raw_url, headers=req_headers, params=req_params, body=raw_body or None,
                timeout=timeout, use_cookies=use_cookies, cookie_profile=cookie_profile,
                max_hops=5 if follow_redirects else 0, extra_ssl_ctx=extra_ssl_ctx,
            ) as resp:
                skip = str(effect.get("body_mode") or "auto").strip().lower() == "none"
                if skip:
                    body_b64, body_enc = "", "none"
                else:
                    body_b64, body_enc = encode_http_body(_read_provider_body(resp, DEFAULT_MAX_RESPONSE_BYTES))
        except requests.RequestException as exc:
            return {"status_code": 0, "url": raw_url, "headers": {}, "body_b64": "", "error": str(exc)}
        expose_resp_cookies = self._can_read_cookies() or not use_cookies
        safe_headers = strip_sensitive_response_headers(
            resp.headers, allow_cookies=expose_resp_cookies
        )
        resp_cookies: dict[str, str] = {}
        resp_set_cookies: list[str] = []
        if expose_resp_cookies:
            try:
                resp_cookies = {str(k): str(v) for k, v in resp.cookies.items()}
            except Exception:
                resp_cookies = {}
            raw_obj = getattr(resp, "raw", None)
            raw_hdrs = getattr(raw_obj, "headers", None)
            if raw_hdrs is not None and hasattr(raw_hdrs, "getlist"):
                resp_set_cookies = [str(v) for v in raw_hdrs.getlist("Set-Cookie") if v]
            elif safe_headers.get("Set-Cookie"):
                resp_set_cookies = [str(safe_headers["Set-Cookie"])]
        return {
            "status_code": int(resp.status_code),
            "url": str(resp.url or raw_url),
            "headers": safe_headers,
            "cookies": resp_cookies,
            "set_cookies": resp_set_cookies,
            "body_b64": body_b64,
            "body_encoding": body_enc,
            "error": "",
        }

    def _exec_http_batch(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        items = effect.get("requests", [])
        if not isinstance(items, list):
            raise UrspSandboxError("http_batch requires a requests list")
        if len(items) > 100 or any(not isinstance(item, Mapping) for item in items):
            raise UrspSandboxError("http_batch requires at most 100 request objects")
        ids = [str(item.get("id", f"r{idx}")) for idx, item in enumerate(items)]
        if len(set(ids)) != len(ids) or not all(ids):
            raise UrspSandboxError("http_batch requires unique nonempty IDs")
        max_workers = max(1, min(6, int(effect.get("max_concurrency") or 4)))
        results = [{} for _ in items]
        remaining = 4 * DEFAULT_MAX_RESPONSE_BYTES
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for offset in range(0, len(items), 20):
                futs = {
                    pool.submit(copy_context().run, self._exec_http_fetch, item): idx
                    for idx, item in enumerate(items[offset:offset + 20], offset)
                }
                for fut in as_completed(futs):
                    idx = futs.pop(fut)
                    try:
                        res = fut.result()
                    except Exception as exc:
                        res = {"status_code": 0, "url": "", "headers": {}, "body_b64": "", "error": str(exc)}
                    size = len(res.get("body_b64", ""))
                    if size > remaining:
                        res = {"status_code": 0, "url": "", "headers": {}, "body_b64": "",
                               "error": "Batch response exceeds the aggregate body limit"}
                    else:
                        remaining -= size
                    results[idx] = {**res, "id": ids[idx]}
        return {"results": results}

    def fetch_local_bytes(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        byte_range: tuple[int, int] | None = None,
        use_cookies: bool = False,
        cookie_profile: str = "",
        timeout: float = 15.0,
        max_bytes: int = 2 * 1024 * 1024,
        allow_short: bool = False,
    ) -> tuple[int, str, bytes]:
        """Fetch a bounded local resource, never forwarding its body to the control plane."""
        req_headers = {str(k): str(v) for k, v in (headers or {}).items() if str(k).strip()}
        if byte_range is not None:
            req_headers["Range"] = f"bytes={int(byte_range[0])}-{int(byte_range[1])}"
        req_method = str(method or "GET").strip().upper()
        if req_method not in {"GET", "POST"}:
            raise UrspSandboxError(f"Unsupported local fetch method '{req_method}'")
        cap = max(1, min(DEFAULT_MAX_RESPONSE_BYTES, int(max_bytes)))
        if byte_range is not None:
            first, last = byte_range
            if first < 0 or first > last or last - first + 1 > cap:
                raise UrspSandboxError("Invalid or oversized byte range")
            req_headers["Accept-Encoding"] = "identity"
        with self._provider_response(
            req_method, url, headers=req_headers, params=params, json_body=json_body,
            timeout=max(1.0, min(30.0, float(timeout))),
            use_cookies=_setting_bool(use_cookies, False), cookie_profile=cookie_profile,
        ) as resp:
            body = _read_provider_body(resp, cap, byte_range, allow_short=allow_short)
            return int(resp.status_code), str(resp.url or url), body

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
            LOG.debug("Local HLS playlist probe failed for %s", url, exc_info=True)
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
                from ..downloader.cbcs_media.bmff import parse_init as bmff_parse_init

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
                    from . import pssh as pssh_tools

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
            LOG.debug("Local init segment probe failed for %s", url, exc_info=True)
            return {}

    def _exec_storage_op(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        op = str(effect.get("op") or "").strip().lower()
        if op in {"token_get", "token_set", "token_delete"}:
            if "tokens" not in self.descriptor.permissions:
                raise UrspSandboxError("Service did not declare 'tokens' permission")
            key = str(effect.get("key") or "").strip()
            if not key:
                raise UrspSandboxError("storage_op token key is required")
            with _TOKEN_LOCK:
                store = self.service._token_store_for_ursp()
                filename, stored = _token_slot(store, key)
                if op == "token_get":
                    return {"value": stored["value"] if _usable_token(stored) else None}
                if op == "token_set":
                    record = {"value": effect.get("value"), "ursp_key_id": _token_digest(key)}
                    if effect.get("ttl_seconds") is not None:
                        try:
                            ttl = float(effect["ttl_seconds"])
                            if not math.isfinite(ttl) or ttl < 0:
                                raise ValueError
                        except (ValueError, TypeError, OverflowError) as exc:
                            raise UrspSandboxError("Invalid token ttl_seconds") from exc
                        record["expires_at"] = time.time() + ttl
                    store.write(filename, record)
                else:
                    store.delete(filename)
                self.service._live_auth_status = None
                return {"ok": True}

        if op == "cookie_read":
            if not self._can_read_cookies():
                raise UrspSandboxError(
                    "Service lacks approved 'read_cookies' permission", code="cookie_read_denied"
                )
            domain = str(effect.get("domain") or "").strip().lower().lstrip(".")
            if not domain or not any(
                domain == h.lstrip("*.") or domain.endswith("." + h.lstrip("*."))
                for h in self.descriptor.allowed_hosts
            ):
                raise UrspSandboxError("cookie_read domain outside allowed_hosts")
            names = {str(n) for n in (effect.get("names") or ()) if str(n)}
            jar = self.service.ctx.cookie_store.jar_for(
                self.service._cookie_service_id(), self.service.ctx.cookie_profile()
            )
            found: dict[str, str] = {}
            if jar is not None:
                for cookie in jar:
                    cdom = str(cookie.domain or "").lower().lstrip(".")
                    if cdom == domain or domain.endswith("." + cdom) or cdom.endswith("." + domain):
                        if not names or cookie.name in names:
                            found[cookie.name] = str(cookie.value or "")
            return {"cookies": found}

        if op == "save_sidecar":
            if "sidecars" not in self.descriptor.permissions:
                raise UrspSandboxError("Service did not declare 'sidecars' permission")
            safe_name = validate_sidecar_filename(str(effect.get("filename") or ""))
            raw = base64.b64decode(str(effect.get("content_b64") or ""), validate=False)
            if len(raw) > DEFAULT_MAX_RESPONSE_BYTES:
                raise UrspSandboxError("Sidecar file exceeds max size limit")
            out_dir = private_directory(self.service.ctx.subtitle_dir())
            dest = out_dir / safe_name
            atomic_write_bytes(dest, raw)
            sc_id = f"sc_{uuid.uuid4().hex[:8]}"
            self._sidecars[sc_id] = ExternalTrack(
                path=str(dest),
                language=str(effect.get("language") or "und"),
                name=str(effect.get("name") or ""),
                kind=str(effect.get("kind") or "normal"),
                original=bool(effect.get("original", False)),
                default=effect.get("default"),
                forced=effect.get("forced"),
            )
            return {"sidecar_id": sc_id}

        raise UrspSandboxError(f"Unsupported storage_op '{op}'")

    def _exec_cdm_op(
        self, effect: Mapping[str, Any], *, log: Callable[[str], None] | None = None
    ) -> dict[str, Any]:
        if "cdm" not in self.descriptor.permissions:
            raise UrspSandboxError("Service did not declare 'cdm' permission")
        if self.server.needs_permission_review(self.descriptor):
            raise UrspSandboxError("Custom remote service requires permission approval for cdm_op")

        op = str(effect.get("op") or "").strip().lower()
        if op == "close":
            ref = str(effect.get("session_ref") or "")
            self._close_cdm_ref(ref)
            return {"closed": True}

        if op == "challenge":
            system_id = str(effect.get("system") or "widevine").strip().lower()
            requested = self.service.cdm_choice(system_id) or None
            remote = self.service.ctx.config.remote_cdm_for(
                self.service.ID, requested, system=system_id, legacy_ids=self.service.LEGACY_IDS
            )
            ref = f"c_{uuid.uuid4().hex[:8]}"
            if remote is not None:
                if log:
                    log(f"Remote service CDM op via remote CDM {remote.name}")
                client = remote_cdm_mod.RemoteCdm(remote, log=log, service=self.service.tag())
                sid = client.open()
                remote_meta: dict[str, Any] = {}
                if getattr(remote, "system_id", None) is not None:
                    remote_meta["system_id"] = remote.system_id
                if getattr(remote, "security_level", None) is not None:
                    remote_meta["security_level"] = remote.security_level
                if system_id == "playready":
                    wrm = str(effect.get("wrm_header") or effect.get("pssh") or "")
                    ch = client.challenge(wrm)
                    soap = ch.decode("utf-8", "replace") if isinstance(ch, (bytes, bytearray)) else str(ch)
                    self._cdm_handles[ref] = _LocalCdmHandle(
                        system=system_id, remote_cdm=client, session_id=sid
                    )
                    return {
                        "session_ref": ref,
                        "challenge_soap": soap,
                        "challenge_b64": "",
                        **remote_meta,
                    }
                cert_b64 = str(effect.get("service_certificate_b64") or "")
                if cert_b64:
                    client.set_service_certificate(base64.b64decode(cert_b64))
                ch = client.challenge(
                    str(effect.get("pssh") or ""),
                    privacy_mode=bool(effect.get("privacy_mode", False)),
                )
                ch_bytes = ch if isinstance(ch, (bytes, bytearray)) else str(ch).encode("utf-8")
                self._cdm_handles[ref] = _LocalCdmHandle(
                    system=system_id, remote_cdm=client, session_id=sid
                )
                return {
                    "session_ref": ref,
                    "challenge_b64": base64.b64encode(ch_bytes).decode("ascii"),
                    "challenge_soap": "",
                    **remote_meta,
                }

            # Local CDM device (strictly respects service's own CDM choice!)
            device_path = self.service._device_for_drm(system_id, requested)
            if device_path is None:
                raise CdmError(f"No {system_id} CDM device configured for {self.service.NAME}")
            found_sys = system_of(device_path)
            if found_sys and found_sys != system_id:
                raise CdmError(f"Configured CDM {device_path.name} does not match {system_id}")
            if log:
                log(f"Remote service CDM op via local CDM {device_path.name}")
            if system_id == "playready":
                from pyplayready.cdm import Cdm as PrCdm
                from pyplayready.device import Device as PrDevice

                pr_dev = PrDevice.load(device_path)
                cdm = PrCdm.from_device(pr_dev)
                sid = cdm.open()
                soap = cdm.get_license_challenge(
                    sid, str(effect.get("wrm_header") or effect.get("pssh") or "")
                )
                self._cdm_handles[ref] = _LocalCdmHandle(
                    system=system_id, local_cdm=cdm, session_id=sid
                )
                pr_meta = (
                    {"security_level": pr_dev.security_level}
                    if getattr(pr_dev, "security_level", None) is not None
                    else {}
                )
                return {
                    "session_ref": ref,
                    "challenge_soap": str(soap),
                    "challenge_b64": "",
                    **pr_meta,
                }

            from pywidevine.cdm import Cdm as WvCdm
            from pywidevine.device import Device as WvDevice
            from pywidevine.pssh import PSSH

            wv_dev = WvDevice.load(device_path)
            cdm = WvCdm.from_device(wv_dev)
            sid = cdm.open()
            cert_b64 = str(effect.get("service_certificate_b64") or "")
            if cert_b64:
                cdm.set_service_certificate(sid, base64.b64decode(cert_b64))
            ch_bytes = cdm.get_license_challenge(
                sid,
                PSSH(str(effect.get("pssh") or "")),
                privacy_mode=bool(effect.get("privacy_mode", False)),
            )
            self._cdm_handles[ref] = _LocalCdmHandle(
                system=system_id, local_cdm=cdm, session_id=sid
            )
            wv_meta: dict[str, Any] = {}
            if getattr(wv_dev, "system_id", None) is not None:
                wv_meta["system_id"] = wv_dev.system_id
            if getattr(wv_dev, "security_level", None) is not None:
                wv_meta["security_level"] = wv_dev.security_level
            return {
                "session_ref": ref,
                "challenge_b64": base64.b64encode(ch_bytes).decode("ascii"),
                "challenge_soap": "",
                **wv_meta,
            }

        if op == "parse":
            ref = str(effect.get("session_ref") or "")
            handle = self._cdm_handles.get(ref)
            if handle is None:
                raise UrspProtocolError("Unknown CDM session_ref", code="cdm_session_not_found")
            if handle.remote_cdm is not None:
                if handle.system == "playready":
                    handle.remote_cdm.parse_license(str(effect.get("license_soap") or ""))
                else:
                    lic = base64.b64decode(str(effect.get("license_b64") or ""))
                    handle.remote_cdm.parse_license(lic)
                return {"keys": list(handle.remote_cdm.keys())}

            assert handle.local_cdm is not None
            if handle.system == "playready":
                handle.local_cdm.parse_license(
                    handle.session_id, str(effect.get("license_soap") or "")
                )
                keys = [
                    f"{k.key_id.hex}:{k.key.hex()}"
                    for k in handle.local_cdm.get_keys(handle.session_id)
                ]
            else:
                lic = base64.b64decode(str(effect.get("license_b64") or ""))
                handle.local_cdm.parse_license(handle.session_id, lic)
                keys = [
                    f"{k.kid.hex}:{k.key.hex()}"
                    for k in handle.local_cdm.get_keys(handle.session_id)
                    if str(getattr(k, "type", "CONTENT")).upper() == "CONTENT"
                ]
            return {"keys": keys}

        raise UrspSandboxError(f"Unsupported cdm_op '{op}'")

    def _close_cdm_ref(self, ref: str) -> None:
        handle = self._cdm_handles.pop(ref, None)
        if handle is None:
            return
        try:
            if handle.remote_cdm is not None:
                handle.remote_cdm.close()
            elif handle.local_cdm is not None:
                handle.local_cdm.close(handle.session_id)
        except Exception:
            pass

    def _close_all_cdms(self) -> None:
        for ref in list(self._cdm_handles):
            self._close_cdm_ref(ref)

    def _exec_drm_op(
        self,
        effect: Mapping[str, Any],
        *,
        log: Callable[[str], None] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        if "drm" not in self.descriptor.permissions:
            raise UrspSandboxError("Service did not declare 'drm' permission")
        if self.server.needs_permission_review(self.descriptor):
            raise UrspSandboxError("Custom remote service requires permission approval for drm_op")
        sys_id = str(effect.get("system") or "").strip().lower()
        preferred = str(self.service.settings.get("custom_drm_backend", "") or "").strip()
        client = self._drm_clients.get(sys_id)
        if client is None:
            spec = resolve_custom_drm_server(self.service.ctx.config, sys_id, preferred=preferred)
            if spec is None:
                raise CdmError(
                    f"No Custom Remote DRM server configured for {sys_id or 'custom DRM'}. "
                    "Activate Remote UniDL or add one under Remote Resources -> Custom DRMs."
                )
            if log:
                log(f"Custom Remote DRM ({sys_id}) via {spec.name}")
            client = CustomRemoteDrmClient(spec)
            self._drm_clients[sys_id] = client
        return client.execute_drm_op(effect)

    def _close_all_drm_clients(self) -> None:
        for client in list(self._drm_clients.values()):
            try:
                client.close()
            except Exception:
                pass
        self._drm_clients.clear()

    # ------------------------------------------------------- client ws_op

    def _require_ws_permission(self) -> None:
        if "ws" not in self.descriptor.permissions:
            raise UrspSandboxError("Service did not declare 'ws' permission")
        if self.server.needs_permission_review(self.descriptor):
            raise UrspSandboxError(
                "Custom remote service requires permission approval before WebSocket access",
                code="permission_review_required",
            )

    def _open_ws_connection(
        self,
        effect: Mapping[str, Any],
        *,
        open_timeout: float,
        ping_interval: float | None,
        ping_timeout: float | None,
    ) -> Any:
        self._require_ws_permission()
        raw_url = str(effect.get("url") or "").strip()
        safe_url, host, port = validate_ws_url(raw_url, self.descriptor.allowed_hosts)
        if not self._skip_dns_check:
            check_host_public_ips(host, port, via_proxy=bool(self.service.ctx.proxy))

        raw_headers = effect.get("headers") if isinstance(effect.get("headers"), Mapping) else {}
        extra_headers: dict[str, str] = {}
        origin_val: str | None = None
        ua_val: str | None = None
        for k, v in raw_headers.items():
            key = str(k).strip()
            if not key:
                continue
            low = key.lower()
            if low == "origin":
                origin_val = str(v)
            elif low == "user-agent":
                ua_val = str(v)
            elif low not in {"cookie", "sec-websocket-protocol"}:
                extra_headers[key] = str(v)
        if "origin" in effect:
            origin_val = str(effect.get("origin") or "")
        if "user_agent" in effect:
            ua_val = str(effect.get("user_agent") or "")

        use_cookies = _setting_bool(effect.get("use_cookies"), False)
        cookie_profile = str(effect.get("cookie_profile") or "").strip()
        if use_cookies and self._can_use_cookies():
            cookie_svc_id = self.service._cookie_service_id()
            if cookie_svc_id:
                jar = self.service.ctx.cookie_store.jar_for(
                    cookie_svc_id,
                    cookie_profile or self.service.ctx.cookie_profile(),
                )
                if jar is not None:
                    req_stub = requests.Request("GET", safe_url.replace("wss://", "https://", 1))
                    prepared = req_stub.prepare()
                    prepared.prepare_cookies(jar)
                    cookie_hdr = prepared.headers.get("Cookie")
                    if cookie_hdr:
                        extra_headers["Cookie"] = str(cookie_hdr)

        ca_bundle_pem = validate_ca_bundle_pem(effect.get("ca_bundle_pem"))
        ssl_ctx = None
        if ca_bundle_pem:
            if not self.server.is_official and "tls_ca" not in self.descriptor.permissions:
                raise UrspSandboxError(
                    "Custom remote service must declare 'tls_ca' permission to supply extra CA certificates",
                    code="tls_ca_not_allowed",
                )
            ssl_ctx = _ssl_context_with_extra_ca(ca_bundle_pem)

        raw_subprotos = effect.get("subprotocols")
        subprotocols = (
            [str(p).strip() for p in raw_subprotos if str(p).strip()]
            if isinstance(raw_subprotos, (list, tuple))
            else None
        )
        kwargs: dict[str, Any] = {
            "proxy": self.service.ctx.proxy or None,
            "open_timeout": open_timeout,
            "close_timeout": 2.0,
            "ping_interval": ping_interval,
            "ping_timeout": ping_timeout,
            "max_size": _MAX_WS_RECV_BYTES,
            "logger": _WS_SILENT_LOGGER,
        }
        if origin_val:
            kwargs["origin"] = origin_val
        if ua_val is not None:
            kwargs["user_agent_header"] = ua_val or None
        if extra_headers:
            kwargs["additional_headers"] = extra_headers
        if subprotocols:
            kwargs["subprotocols"] = subprotocols
        if ssl_ctx is not None:
            kwargs["ssl"] = ssl_ctx

        if self._ws_factory is not None:
            return self._ws_factory(safe_url, **kwargs)
        try:
            from websockets.exceptions import InvalidStatus
            from websockets.sync.client import ClientConnection, connect
        except ImportError as exc:
            raise UrspProtocolError(
                "WebSocket support requires the 'websockets' package", code="ws_unavailable"
            ) from exc
        class SandboxConnection(ClientConnection):
            def handshake(self, *args, **handshake_kwargs):
                try:
                    return super().handshake(*args, **handshake_kwargs)
                except InvalidStatus as exc:
                    # Some versions of websockets automatically follow redirects.
                    # A new destination must never bypass the URSP host sandbox.
                    if 300 <= exc.response.status_code < 400:
                        raise UrspSandboxError(
                            "WebSocket redirects are not allowed", code="redirect_refused",
                        ) from exc
                    raise

        return connect(safe_url, create_connection=SandboxConnection, **kwargs)

    @staticmethod
    def _send_ws_frames(conn: Any, frames: list[str | bytes]) -> int:
        sent = 0
        for frame in frames:
            conn.send(frame)
            sent += 1
        return sent

    @staticmethod
    def _apply_ws_auto_replies(conn: Any, raw: Any, rules: list[dict[str, Any]]) -> bool:
        if not rules or not isinstance(raw, str):
            return False
        for rule in rules:
            matched = raw == rule["match"] if rule["exact"] else (rule["match"] in raw)
            if matched:
                conn.send(rule["reply"])
                return bool(rule.get("suppress", True))
        return False

    @staticmethod
    def _is_ws_closed_exc(exc: BaseException) -> bool:
        try:
            from websockets.exceptions import ConnectionClosed

            if isinstance(exc, ConnectionClosed):
                return True
        except ImportError:
            pass
        return type(exc).__name__ in {"ConnectionClosed", "ConnectionClosedOK", "ConnectionClosedError"}

    def _exec_ws_op(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        op = str(effect.get("op") or "").strip().lower()
        if op == "snapshot":
            return self._exec_ws_snapshot(effect)
        if op == "open":
            return self._exec_ws_open(effect)
        if op == "send":
            return self._exec_ws_send(effect)
        if op == "recv":
            return self._exec_ws_recv(effect)
        if op == "close":
            return self._exec_ws_close(effect)
        raise UrspSandboxError(f"Unsupported ws_op '{op}'")

    def _exec_ws_snapshot(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        timeout = max(0.5, min(15.0, float(effect.get("timeout") or 5.0)))
        quiet_raw = effect.get("quiet_timeout")
        quiet_timeout = (
            max(0.05, min(5.0, float(quiet_raw))) if quiet_raw is not None else None
        )
        max_frames = max(1, min(2000, int(effect.get("max_frames") or 500)))
        max_bytes = max(1024, min(_MAX_WS_RECV_BYTES, int(effect.get("max_bytes") or 1_048_576)))
        quiet_after = [
            str(s) for s in (effect.get("quiet_after_substrings") or ()) if str(s)
        ][:16]
        stop_after = [
            str(s) for s in (effect.get("stop_after_substrings") or ()) if str(s)
        ][:16]
        initial_frames = [
            _decode_ws_outgoing_frame(f) for f in (effect.get("initial_frames") or ())
        ]
        close_frames = [
            _decode_ws_outgoing_frame(f) for f in (effect.get("close_frames") or ())
        ]
        auto_replies = _parse_ws_auto_replies(effect.get("auto_replies"))

        frames: list[dict[str, Any]] = []
        total_bytes = 0
        truncated = False
        timed_out = False
        close_code: int | None = None
        subprotocol = ""
        seen_quiet: set[str] = set()
        seen_stop: set[str] = set()
        try:
            conn = self._open_ws_connection(
                effect, open_timeout=timeout, ping_interval=None, ping_timeout=None
            )
            subprotocol = str(getattr(conn, "subprotocol", None) or "")
            try:
                if initial_frames:
                    self._send_ws_frames(conn, initial_frames)
                deadline = time.monotonic() + timeout
                while len(frames) < max_frames:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    use_quiet = quiet_timeout is not None and (
                        not quiet_after or len(seen_quiet) >= len(quiet_after)
                    )
                    wait_sec = min(remaining, quiet_timeout) if use_quiet and quiet_timeout else remaining
                    try:
                        raw = conn.recv(timeout=wait_sec)
                    except TimeoutError:
                        timed_out = True
                        break
                    except Exception as exc:
                        if self._is_ws_closed_exc(exc):
                            close_code = _ws_close_code(exc)
                            break
                        raise
                    if self._apply_ws_auto_replies(conn, raw, auto_replies):
                        continue
                    encoded, size = _encode_ws_incoming_frame(raw)
                    if total_bytes + size > max_bytes:
                        truncated = True
                        break
                    total_bytes += size
                    frames.append(encoded)
                    if isinstance(raw, str):
                        for needle in quiet_after:
                            if needle in raw:
                                seen_quiet.add(needle)
                        if stop_after:
                            for needle in stop_after:
                                if needle in raw:
                                    seen_stop.add(needle)
                            if len(seen_stop) >= len(stop_after):
                                break
                else:
                    truncated = True
            finally:
                for cf in close_frames:
                    try:
                        conn.send(cf)
                    except Exception:
                        break
                try:
                    conn.close()
                except Exception:
                    pass
                if close_code is None:
                    close_code = _ws_close_code(conn)
        except UrspSandboxError:
            raise
        except Exception as exc:
            raise UrspProtocolError(
                f"WebSocket snapshot failed ({type(exc).__name__})", code="ws_error"
            ) from exc
        return {
            "ok": True,
            "frames": frames,
            "closed": True,
            "close_code": close_code,
            "subprotocol": subprotocol,
            "truncated": truncated,
            "timed_out": timed_out,
        }

    def _exec_ws_open(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        self._require_ws_permission()
        if len(self._ws_handles) >= _MAX_WS_HANDLES:
            raise UrspSandboxError(f"Too many open WebSocket connections (maximum {_MAX_WS_HANDLES})")
        open_timeout = max(1.0, min(20.0, float(effect.get("open_timeout") or 10.0)))
        raw_pi = effect.get("ping_interval", 20.0)
        ping_interval = None if raw_pi is None else max(5.0, min(60.0, float(raw_pi)))
        raw_pt = effect.get("ping_timeout", 10.0)
        ping_timeout = None if raw_pt is None else max(2.0, min(30.0, float(raw_pt)))
        initial_frames = [
            _decode_ws_outgoing_frame(f) for f in (effect.get("initial_frames") or ())
        ]
        close_frames = [
            _decode_ws_outgoing_frame(f) for f in (effect.get("close_frames") or ())
        ]
        auto_replies = _parse_ws_auto_replies(effect.get("auto_replies"))
        try:
            conn = self._open_ws_connection(
                effect,
                open_timeout=open_timeout,
                ping_interval=ping_interval,
                ping_timeout=ping_timeout,
            )
            if initial_frames:
                self._send_ws_frames(conn, initial_frames)
        except UrspSandboxError:
            raise
        except Exception as exc:
            raise UrspProtocolError(
                f"WebSocket open failed ({type(exc).__name__})", code="ws_error"
            ) from exc
        ws_ref = f"ws_{uuid.uuid4().hex[:12]}"
        subprotocol = str(getattr(conn, "subprotocol", None) or "")
        self._ws_handles[ws_ref] = _WsHandle(
            conn=conn,
            close_frames=close_frames,
            auto_replies=auto_replies,
            subprotocol=subprotocol,
        )
        return {"ok": True, "ws_ref": ws_ref, "subprotocol": subprotocol}

    def _exec_ws_send(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        self._require_ws_permission()
        ws_ref = str(effect.get("ws_ref") or "").strip()
        handle = self._ws_handles.get(ws_ref)
        if handle is None:
            raise UrspProtocolError("Unknown or closed WebSocket handle", code="unknown_ws")
        raw_frames = effect.get("frames")
        if raw_frames is None and "frame" in effect:
            raw_frames = [effect["frame"]]
        if not isinstance(raw_frames, list) or not raw_frames:
            raise UrspProtocolError("ws_op send requires non-empty frames")
        frames = [_decode_ws_outgoing_frame(f) for f in raw_frames[:32]]
        try:
            sent = self._send_ws_frames(handle.conn, frames)
        except Exception as exc:
            if self._is_ws_closed_exc(exc):
                self._ws_handles.pop(ws_ref, None)
            raise UrspProtocolError(
                f"WebSocket send failed ({type(exc).__name__})", code="ws_error"
            ) from exc
        return {"ok": True, "sent": sent}

    def _exec_ws_recv(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        self._require_ws_permission()
        ws_ref = str(effect.get("ws_ref") or "").strip()
        handle = self._ws_handles.get(ws_ref)
        if handle is None:
            return {"ok": True, "frames": [], "timed_out": False, "closed": True, "close_code": None}
        timeout = max(0.05, min(15.0, float(effect.get("timeout") or 5.0)))
        max_frames = max(1, min(200, int(effect.get("max_frames") or 1)))
        quiet_raw = effect.get("quiet_timeout")
        quiet_timeout = (
            max(0.05, min(5.0, float(quiet_raw))) if quiet_raw is not None else None
        )
        max_bytes = max(1024, min(_MAX_WS_RECV_BYTES, int(effect.get("max_bytes") or 1_048_576)))

        frames: list[dict[str, Any]] = []
        total_bytes = 0
        truncated = False
        timed_out = False
        closed = False
        close_code: int | None = None
        deadline = time.monotonic() + timeout
        try:
            while len(frames) < max_frames:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                wait_sec = (
                    min(remaining, quiet_timeout)
                    if frames and quiet_timeout is not None
                    else remaining
                )
                try:
                    raw = handle.conn.recv(timeout=wait_sec)
                except TimeoutError:
                    timed_out = True
                    break
                except Exception as exc:
                    if self._is_ws_closed_exc(exc):
                        closed = True
                        close_code = _ws_close_code(exc)
                        self._ws_handles.pop(ws_ref, None)
                        break
                    raise
                if self._apply_ws_auto_replies(handle.conn, raw, handle.auto_replies):
                    continue
                encoded, size = _encode_ws_incoming_frame(raw)
                if total_bytes + size > max_bytes:
                    truncated = True
                    break
                total_bytes += size
                frames.append(encoded)
        except Exception as exc:
            self._ws_handles.pop(ws_ref, None)
            try:
                handle.conn.close()
            except Exception:
                pass
            raise UrspProtocolError(
                f"WebSocket recv failed ({type(exc).__name__})", code="ws_error"
            ) from exc
        return {
            "ok": True,
            "frames": frames,
            "timed_out": timed_out,
            "closed": closed,
            "close_code": close_code,
            "subprotocol": handle.subprotocol,
            "truncated": truncated,
        }

    def _exec_ws_close(self, effect: Mapping[str, Any]) -> dict[str, Any]:
        ws_ref = str(effect.get("ws_ref") or "").strip()
        handle = self._ws_handles.pop(ws_ref, None)
        if handle is None:
            return {"ok": True, "closed": True}
        extra_close = [
            _decode_ws_outgoing_frame(f) for f in (effect.get("close_frames") or ())
        ]
        code = int(effect.get("code") or 1000)
        reason = str(effect.get("reason") or "")[:120]
        for cf in (extra_close or handle.close_frames):
            try:
                handle.conn.send(cf)
            except Exception:
                break
        try:
            handle.conn.close(code=code, reason=reason)
        except TypeError:
            try:
                handle.conn.close()
            except Exception:
                pass
        except Exception:
            pass
        return {"ok": True, "closed": True}

    def _close_all_ws(self) -> None:
        handles = list(self._ws_handles.values())
        self._ws_handles.clear()
        for handle in handles:
            for cf in handle.close_frames:
                try:
                    handle.conn.send(cf)
                except Exception:
                    break
            try:
                handle.conn.close()
            except Exception:
                pass


# ------------------------------------------------------- playback/ask codecs


def _parse_iso_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _apply_remote_drm_context_fields(context: dict[str, Any], raw_drm: Mapping[str, Any]) -> None:
    """Copy standard multi-header/KID DRM hints supplied by a URSP service."""
    media_types = raw_drm.get("license_media_types")
    if isinstance(media_types, (list, tuple)):
        cleaned_media = [str(value).lower() for value in media_types]
        if not cleaned_media or set(cleaned_media) - {"audio", "video"}:
            raise UrspProtocolError("Invalid license media types")
        context["license_media_types"] = list(dict.fromkeys(cleaned_media))
    for list_key in ("pssh_values", "wrm_headers", "playready_psshs", "license_track_kids", "mpd_kids"):
        raw_list = raw_drm.get(list_key)
        if isinstance(raw_list, (list, tuple)):
            cleaned = [str(item).strip() for item in raw_list if str(item or "").strip()]
            if cleaned:
                context[list_key] = cleaned
    raw_aliases = raw_drm.get("kid_aliases")
    if isinstance(raw_aliases, Mapping):
        aliases: dict[str, list[str]] = {}
        for src_raw, targets_raw in raw_aliases.items():
            src = str(src_raw or "").strip().lower().replace("-", "")
            if len(src) != 32:
                continue
            target_items = (
                targets_raw
                if isinstance(targets_raw, (list, tuple, set))
                else [targets_raw]
            )
            cleaned_targets = list(
                dict.fromkeys(
                    t
                    for raw_t in target_items
                    if (t := str(raw_t or "").strip().lower().replace("-", ""))
                    and len(t) == 32
                )
            )
            if cleaned_targets:
                aliases[src] = cleaned_targets
        if aliases:
            context["kid_aliases"] = aliases
    raw_local_auths = raw_drm.get("local_drm_authorizations")
    if isinstance(raw_local_auths, (list, tuple)):
        cleaned_auths: list[dict[str, Any]] = []
        for item in raw_local_auths:
            if not isinstance(item, Mapping):
                continue
            entry: dict[str, Any] = {
                "system": str(item.get("system") or "").strip().lower(),
                "init_data": item.get("init_data"),
                "pssh": item.get("pssh"),
                "wrm_header": item.get("wrm_header"),
                "kind": str(item.get("kind") or "").strip().lower(),
            }
            item_kids = item.get("mpd_kids")
            if isinstance(item_kids, (list, tuple)):
                entry["mpd_kids"] = [str(k).strip() for k in item_kids if str(k or "").strip()]
            cleaned_auths.append(entry)
        if cleaned_auths:
            context["local_drm_authorizations"] = cleaned_auths
    if raw_drm.get("selected_license_pssh"):
        context["selected_license_pssh"] = True


def _map_single_key_to_kids(pairs: list[str], mpd_kids: Any) -> list[str]:
    """Map a single-key local ticket pair onto manifest default KIDs when they differ."""
    kids = [
        str(kid).strip().lower().replace("-", "")
        for kid in (mpd_kids or ())
        if str(kid or "").strip()
    ]
    if not kids or len(pairs) != 1 or ":" not in pairs[0]:
        return pairs
    ticket_kid, key_hex = pairs[0].split(":", 1)
    norm_ticket = ticket_kid.strip().lower().replace("-", "")
    mapped = [f"{kid}:{key_hex}" for kid in kids if kid != norm_ticket]
    return [*mapped, *pairs]


def _deserialize_playback(doc: Mapping[str, Any], default_service_id: str) -> tuple[Playback, str]:
    raw_title = doc.get("title") if isinstance(doc.get("title"), Mapping) else {}
    kind_raw = str(raw_title.get("kind") or "movie").strip().lower()
    try:
        kind = TitleKind(kind_raw)
    except ValueError:
        kind = TitleKind.MOVIE

    title = Title(
        id=str(raw_title.get("id") or "remote-title"),
        kind=kind,
        name=str(raw_title.get("name") or doc.get("save_name") or "Untitled"),
        year=str(raw_title["year"]) if raw_title.get("year") not in (None, "") else None,
        series_year=(
            str(raw_title["series_year"])
            if raw_title.get("series_year") not in (None, "")
            else None
        ),
        season=int(raw_title["season"]) if raw_title.get("season") is not None else None,
        episode=int(raw_title["episode"]) if raw_title.get("episode") is not None else None,
        episode_name=raw_title.get("episode_name"),
        league=raw_title.get("league"),
        air_date=raw_title.get("air_date"),
        edition=raw_title.get("edition"),
        language=raw_title.get("language"),
        duration=float(raw_title["duration"]) if raw_title.get("duration") is not None else None,
        channel=raw_title.get("channel"),
        starts_at=_parse_iso_dt(raw_title.get("starts_at")),
        ends_at=_parse_iso_dt(raw_title.get("ends_at")),
        artist=raw_title.get("artist"),
        album=raw_title.get("album"),
        track_number=(
            int(raw_title["track_number"]) if raw_title.get("track_number") is not None else None
        ),
        genre=raw_title.get("genre"),
        publisher=raw_title.get("publisher"),
        synopsis=raw_title.get("synopsis"),
        cover_url=raw_title.get("cover_url"),
        service=str(raw_title.get("service") or default_service_id),
    )

    drm: DrmInfo | None = None
    raw_drm = doc.get("drm")
    if isinstance(raw_drm, Mapping):
        cert_b64 = raw_drm.get("service_certificate_b64")
        cert_bytes = base64.b64decode(str(cert_b64)) if cert_b64 else None
        ctx_dict: dict[str, Any] = {}
        if raw_drm.get("license_handle"):
            ctx_dict["ursp_license_handle"] = str(raw_drm["license_handle"])
        if doc.get("playback_handle"):
            ctx_dict["ursp_playback_handle"] = str(doc["playback_handle"])
        _apply_remote_drm_context_fields(ctx_dict, raw_drm)
        drm = DrmInfo(
            system=str(raw_drm["system"]).lower() if raw_drm.get("system") else None,
            pssh=raw_drm.get("pssh"),
            wrm_header=raw_drm.get("wrm_header"),
            init_data=raw_drm.get("init_data"),
            headers=dict(raw_drm.get("headers") or {}),
            context=ctx_dict,
            service_certificate=cert_bytes,
            playready_custom_data=raw_drm.get("playready_custom_data"),
            hls_key=raw_drm.get("hls_key"),
            hls_iv=raw_drm.get("hls_iv"),
            hls_method=raw_drm.get("hls_method"),
            clear=bool(raw_drm.get("clear", False)),
        )

    sub_refs = [
        SubtitleReference.from_document(dict(s))
        for s in (doc.get("subtitle_references") or ())
        if isinstance(s, Mapping) and s.get("url")
    ]
    chapters = [Chapter.from_document(row) for row in doc.get("chapters") or () if isinstance(row, Mapping)]
    attachments = [
        Attachment.from_document(row)
        for row in doc.get("attachments") or ()
        if isinstance(row, Mapping) and (row.get("url") or row.get("source"))
    ]
    raw_lyrics = doc.get("lyrics")
    lyrics = Lyrics.from_document(dict(raw_lyrics)) if isinstance(raw_lyrics, Mapping) and raw_lyrics else None

    pb = Playback(
        title=title,
        save_name=str(doc.get("save_name") or title.name or "output"),
        manifest_url=doc.get("manifest_url"),
        vod_asset_id=str(doc.get("vod_asset_id") or doc.get("asset_id") or ""),
        manifest_base_url=doc.get("manifest_base_url"),
        inline_manifest=doc.get("inline_manifest"),
        alternate_manifest_urls=tuple(str(u) for u in (doc.get("alternate_manifest_urls") or ())),
        json_manifest=doc.get("json_manifest") if isinstance(doc.get("json_manifest"), dict) else None,
        headers={str(k): str(v) for k, v in (doc.get("headers") or {}).items()},
        is_live=_setting_bool(doc.get("is_live"), False),
        drm=drm,
        keys=[str(k) for k in (doc.get("keys") or ())],
        display_keys=[str(k) for k in (doc.get("display_keys") or ())],
        subtitle_references=sub_refs,
        chapters=chapters,
        attachments=attachments,
        lyrics=lyrics,
        strict_track_selection=bool(doc.get("strict_track_selection", False)),
        video_range_hint=str(doc.get("video_range_hint") or ""),
        video_quality_hint=str(doc.get("video_quality_hint") or ""),
        requested=str(doc.get("requested") or ""),
        returned=str(doc.get("returned") or ""),
        note=str(doc.get("note") or ""),
        audio_only=bool(doc.get("audio_only", False)),
        audio_codec_hint=str(doc.get("audio_codec_hint") or ""),
        audio_tags=dict(doc.get("audio_tags") or {}) if isinstance(doc.get("audio_tags"), Mapping) else {},
        merge_manifests=bool(doc.get("merge_manifests", False)),
        split_muxed_audio=bool(doc.get("split_muxed_audio", False)),
    )
    return pb, str(doc.get("playback_handle") or "")


def _variant_conflict(main: Playback, variant: Playback) -> str:
    """Only merge compatible editions. Missing optional labels do not contradict a title."""
    if main.vod_asset_id and variant.vod_asset_id and main.vod_asset_id != variant.vod_asset_id:
        return "different asset"
    a, b = main.title, variant.title
    if a and b:
        if a.id != "remote-title" and b.id != "remote-title" and a.id != b.id:
            return "different title"
        if not (main.vod_asset_id and variant.vod_asset_id) and "remote-title" in (a.id, b.id):
            if "Untitled" not in (a.name, b.name) and a.name.casefold() != b.name.casefold():
                return "different title"
        for field_name in ("season", "episode", "edition", "track_number", "year"):
            left, right = getattr(a, field_name), getattr(b, field_name)
            if left not in (None, "") and right not in (None, "") and left != right:
                return f"different {field_name}"
        if a.duration and b.duration and abs(a.duration - b.duration) > max(1, min(a.duration, b.duration) * 0.002):
            return "different duration"
    if main.is_live != variant.is_live:
        return "incompatible playback type"
    # Delivery currently has one shared request policy: never borrow the
    # primary's credentials for a variant requiring its own transport.
    if (main.headers, main.proxy or "", main.manifest_base_url or "") != (
        variant.headers, variant.proxy or "", variant.manifest_base_url or "",
    ):
        return "independent request policy"
    return ""


_PROTECTED_REMOTE_SETTING_KEYS = frozenset(
    {
        "drm_system",
        "custom_drm_backend",
        "proxy",
        "cookie_profile",
        "fairplay_cert_mode",
        "local_vault",
        "remote_vault",
        "remote_vault_auto_lookup",
        "remote_vault_auto_store",
        "vault_read_targets",
        "vault_write_targets",
        "license_action",
        "verify_content_keys",
        "license_after_tracks",
    }
)


def _is_protected_remote_setting_key(key: str) -> bool:
    return key in _PROTECTED_REMOTE_SETTING_KEYS or key.startswith("cdm_")


def _setting_specs_from_descriptor(desc: RemoteServiceDescriptor) -> list[Setting]:
    out: list[Setting] = []
    seen: set[str] = set()
    for raw in validated_setting_specs(desc.setting_specs):
        key = str(raw.get("key") or "").strip()
        if (
            not key
            or key in seen
            or _is_protected_remote_setting_key(key)
            or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", key)
        ):
            continue
        seen.add(key)
        label = str(raw.get("label") or key).strip()
        kind = str(raw.get("kind") or "text").strip().lower()
        default = raw.get("default", "")
        help_text = str(raw.get("help") or "").strip()
        resets_session = _bool(raw.get("resets_session"), False)
        if kind == "bool":
            out.append(
                Setting(
                    key,
                    label,
                    "bool",
                    default=_bool(default, False),
                    help=help_text,
                    resets_session=resets_session,
                )
            )
        elif kind in {"choice", "multi"}:
            raw_choices = raw.get("choices") or ()
            opts = [
                Option(
                    str(c["value"]), str(c.get("label") or c["value"]),
                    exclusive=_bool(c.get("exclusive"), False),
                )
                if isinstance(c, Mapping)
                else Option(str(c), str(c))
                for c in raw_choices
            ]
            if opts and kind == "choice":
                out.append(
                    Setting(
                        key,
                        label,
                        "choice",
                        options=opts,
                        default=str(default) if str(default) in {o.value for o in opts} else opts[0].value,
                        help=help_text,
                        resets_session=resets_session,
                    )
                )
            elif opts:
                allowed_vals = {o.value for o in opts}
                if isinstance(default, (list, tuple, set, frozenset)):
                    raw_defaults = [str(v) for v in default]
                elif isinstance(default, str) and default.strip():
                    raw_defaults = [p.strip() for p in default.replace("\n", ",").split(",")]
                else:
                    raw_defaults = []
                valid_defaults = tuple(dict.fromkeys(v for v in raw_defaults if v in allowed_vals))
                exclusive = {o.value for o in opts if o.exclusive}
                if len(valid_defaults) > 1 and exclusive.intersection(valid_defaults):
                    valid_defaults = tuple(v for v in valid_defaults if v not in exclusive) or valid_defaults[:1]
                out.append(
                    Setting(
                        key,
                        label,
                        "multi",
                        options=opts,
                        default=valid_defaults,
                        help=help_text,
                        resets_session=resets_session,
                    )
                )
        elif kind == "int":
            out.append(
                Setting(
                    key,
                    label,
                    "int",
                    default=int(default or 0),
                    help=help_text,
                    resets_session=resets_session,
                )
            )
        else:
            out.append(
                Setting(
                    key,
                    label,
                    "text",
                    default=str(default or ""),
                    help=help_text,
                    resets_session=resets_session,
                )
            )
    return out


# ------------------------------------------------------- RemoteServiceProxy


class RemoteServiceProxy(Service):
    """Base ``Service`` implementation proxying logic to any URSP v1 server."""

    IS_REMOTE: bool = True
    REMOTE_SERVICE_ID: str = ""
    REMOTE_SERVER_ID: str = ""
    REMOTE_SOURCE_NAME: str = "Remote UniDL"
    REMOTE_IS_OFFICIAL: bool = True
    REMOTE_VERSION: str = "1.0.0"
    REMOTE_MIN_CLIENT_VERSION: str = ""
    REMOTE_ENDPOINT: str = ""
    REMOTE_ALLOWED_HOSTS: tuple[str, ...] = ()
    REMOTE_PERMISSIONS: tuple[str, ...] = ()
    REMOTE_AUTH_MODE: str = "none"
    REMOTE_DESCRIPTOR: RemoteServiceDescriptor | None = None
    REMOTE_SERVER_SPEC: RemoteServiceServerSpec | None = None
    _COMPILED_URL_PATTERNS: tuple[re.Pattern[str], ...] = ()

    def __init__(self, ctx: ServiceContext):
        super().__init__(ctx)
        self._active_client: RemoteServiceSessionClient | None = None
        # Include the generic cookie picker and context helpers in the same
        # scope as URSP effects, including manually constructed contexts.
        self.ctx.cookie_service_id = self._cookie_service_id()
        self._flow_running = False
        self._live_auth_status: AuthStatus | None = None
        self._live_auth_profile: str | None = None
        self._token_store_override: TokenStore | None = None
        self._token_scope: str | None = None
        # Attach user's service-level proxy onto every Playback emitted by this proxy.
        self._playback_handles: dict[int, str] = {}
        self._playback_variants: dict[int, list[Playback]] = {}
        self._discarded_handles: dict[int, list[str]] = {}
        self._track_handles: dict[int, dict[str, str]] = {}

    @classmethod
    def tag(cls) -> str:
        """Share the canonical service tag so local & remote vaults interoperate."""
        if cls.TAG:
            return cls.TAG
        return cls.REMOTE_SERVICE_ID or cls.ID

    @classmethod
    def display_remote_label(cls) -> str:
        """Return ``'Remote'`` for official Remote UniDL or ``'Remote · Server'`` for custom."""
        if cls.REMOTE_IS_OFFICIAL:
            return "Remote"
        return f"Remote · {cls.REMOTE_SOURCE_NAME}"

    @classmethod
    def min_client_version_error(cls, client_version: str | None = None) -> str | None:
        """Return a localized upgrade message if the running UniDL client is below the service minimum."""
        desc = cls.REMOTE_DESCRIPTOR
        if desc is not None and desc.min_client_version:
            return desc.min_client_version_error(client_version)
        min_ver = normalize_version_string(cls.REMOTE_MIN_CLIENT_VERSION)
        if not min_ver:
            return None
        ver = client_version if client_version is not None else current_client_version()
        if is_client_version_supported(ver, min_ver):
            return None
        return format_min_client_version_error(min_ver, current_version=ver)

    @classmethod
    def matches_url(cls, text: str) -> bool:
        raw = str(text or "").strip()
        if not raw:
            return False
        return any(pat.search(raw) for pat in cls._COMPILED_URL_PATTERNS)

    @classmethod
    def supports_login(cls) -> bool:
        return cls.REMOTE_AUTH_MODE not in {"none", ""}

    @classmethod
    def setting_specs(cls, config: Config | None = None) -> list[Setting]:
        base = super().setting_specs(config)
        desc = cls.REMOTE_DESCRIPTOR
        extra: list[Setting] = []
        if desc is not None and desc.setting_specs and not cls.SETTINGS:
            # Fallback when a subclass attaches REMOTE_DESCRIPTOR without build_remote_service_class.
            extra = _setting_specs_from_descriptor(desc)
            override_keys = {s.key for s in extra}
            base = [s for s in base if s.key not in override_keys]
        specs = [*extra, *base]
        existing_keys = {s.key for s in specs}

        # Token-based services with optional cookies expose a cookie_profile
        # picker after their own settings without forcing USES_COOKIES.
        if (
            desc is not None
            and not cls.USES_COOKIES
            and "cookie_profile" not in existing_keys
            and any(p in desc.permissions for p in ("cookies", "read_cookies"))
        ):
            cookie_owner = (
                cls.COOKIE_SERVICE_ID
                or (cls.REMOTE_SERVICE_ID if cls.REMOTE_IS_OFFICIAL else cls.ID)
                or cls.ID
            )
            cookie_spec = cookie_profile_setting(cookie_owner, config)
            cookie_spec.resets_session = False
            insert_at = len(extra) + len(cls.SETTINGS)
            specs.insert(insert_at, cookie_spec)
            existing_keys.add("cookie_profile")

        if desc is not None and desc.drm_systems and "custom_drm_backend" not in existing_keys:
            from .drm import get as get_drm
            from .settings import custom_drm_backend_setting

            custom_ids = [
                sid
                for sid in desc.drm_systems
                if (sys_obj := get_drm(sid)) is not None and sys_obj.is_custom_remote
            ]
            if custom_ids:
                specs.append(custom_drm_backend_setting(custom_ids, config))
        return specs

    def _cookie_service_id(self) -> str:
        """Official services share local service cookies; custom servers stay isolated."""
        if self.REMOTE_IS_OFFICIAL and self.REMOTE_SERVICE_ID:
            return self.REMOTE_SERVICE_ID
        return self.COOKIE_SERVICE_ID or self.SETTINGS_ID or self.ID

    def _token_store_for_ursp(self) -> TokenStore:
        """Never mix remote sessions with native credentials, even for official services."""
        server = self.REMOTE_SERVER_SPEC
        assert server is not None
        source = server.effective_cache_key if server.is_official else server.state_id(self.REMOTE_SERVICE_ID)
        identity = (source, self.REMOTE_SERVICE_ID, self.ctx.cookie_profile() or "")
        legacy_scope = hashlib.sha256("\0".join(identity).encode()).hexdigest()[:32]
        svc_slug = (
            re.sub(r"[^a-z0-9_-]+", "_", (self.REMOTE_SERVICE_ID or self.ID).lower()).strip("_")[:32]
            or "service"
        )
        readable_scope = f"{svc_slug}_{legacy_scope[:8]}"
        if self._token_store_override is None or self._token_scope != readable_scope:
            ursp_root = self.ctx.config.paths.tokens / "_ursp"
            target_dir = ursp_root / readable_scope
            legacy_dir = ursp_root / legacy_scope
            with _TOKEN_LOCK:
                _migrate_ursp_token_dir(legacy_dir, target_dir)
                self._token_store_override = TokenStore(target_dir)
                self._token_scope = readable_scope
        return self._token_store_override

    def auth_status(self) -> AuthStatus:
        """Zero-network auth summary safe for main-screen listing."""
        mode = self.REMOTE_AUTH_MODE
        live = self._live_auth_status if self._live_auth_profile == self.ctx.cookie_profile() else None
        if live is not None and (not live.logged_in or mode in {"", "none", "cookies", "optional"}):
            return live
        if mode in {"none", ""}:
            return AuthStatus(logged_in=False, label="Ready (no login)", anonymous_ok=True)
        server, desc = self.REMOTE_SERVER_SPEC, self.REMOTE_DESCRIPTOR
        can_use_cookie = bool(server and desc and (server.permits_cookie_use(desc) or server.permits_cookie_read(desc)))
        if mode == "optional":
            info = self.ctx.cookie_info() if can_use_cookie else None
            if info is not None and info.count > 0:
                return AuthStatus(logged_in=True, label="Cookies ready", anonymous_ok=True)
            return AuthStatus(logged_in=False, label="Anonymous", anonymous_ok=True)
        if mode == "cookies":
            info = self.ctx.cookie_info() if can_use_cookie else None
            if info is not None and info.count > 0:
                return AuthStatus(logged_in=True, label="Cookies ready")
            return AuthStatus(logged_in=False, label="Cookies needed")
        store = self._token_store_for_ursp()
        has_files = False
        if store.cache_dir.is_dir() and (mode != "hybrid" or (desc and "tokens" in desc.permissions)):
            for path in store.cache_dir.iterdir():
                if not path.name.lower().endswith(".json") or path.is_symlink():
                    continue
                has_files = True
                if _usable_token(_read_token(store, path.name)):
                    return live or AuthStatus(logged_in=True, label="Signed in (local token)", logout_available=True)
        # Some workflows authenticate entirely on the server. Only defer to
        # that status when there is no expired or invalid local session.
        if mode == "hybrid" and can_use_cookie:
            info = self.ctx.cookie_info()
            if info is not None and info.count > 0:
                return AuthStatus(logged_in=True, label="Cookies ready", logout_available=False)
        if not has_files and live is not None:
            return live
        return AuthStatus(logged_in=False, label="Not signed in")

    def _notify_access_revoked(self, code: str, message: str) -> None:
        cb = self.ctx.extras.get("on_remote_access_revoked")
        if callable(cb):
            try:
                cb(code, message)
            except Exception:
                LOG.debug("on_remote_access_revoked callback failed", exc_info=True)

    def _new_session_client(self) -> RemoteServiceSessionClient:
        assert self.REMOTE_SERVER_SPEC is not None and self.REMOTE_DESCRIPTOR is not None
        if self._active_client is not None:
            self._close_flow(self._active_client)
        client = RemoteServiceSessionClient(
            server=self.REMOTE_SERVER_SPEC,
            descriptor=self.REMOTE_DESCRIPTOR,
            service=self,
        )
        self._active_client = client
        return client

    def _service_settings_snapshot(self) -> dict[str, Any]:
        desc = self.REMOTE_DESCRIPTOR
        if desc is None:
            return {}
        out: dict[str, Any] = {}
        # Use only the service-defined settings accepted by the UI, never
        # client-owned settings appended by Service.setting_specs().
        for spec in self.SETTINGS or _setting_specs_from_descriptor(desc):
            if not _is_protected_remote_setting_key(spec.key):
                val = self.settings.get(spec.key, spec.default)
                out[spec.key] = list(val) if isinstance(val, tuple) else val
        out["drm_system"] = self.drm_system()
        return out

    def _run_ursp_action(
        self, ctx: FlowContext, action: str, user_input: str = ""
    ) -> Iterator[Ask]:
        version_err = self.min_client_version_error()
        if version_err:
            ctx.problem(f"{self.NAME} (Remote)", version_err)
            return
        client = self._new_session_client()
        self._playback_handles.clear()
        self._playback_variants.clear()
        self._flow_running = True
        finished = False
        ctx.log(
            f"Remote service ({self.REMOTE_SOURCE_NAME} · {self.REMOTE_VERSION}) — "
            "provider network runs locally"
        )
        try:
            env = client.start_action(
                action=action,
                user_input=user_input,
                settings=self._service_settings_snapshot(),
                locale=get_translator().locale,
                profile=self.ctx.profile,
            )
            while True:
                for line in env.get("notices") or ():
                    ctx.log(str(line))
                state = str(env.get("state") or "")
                step_id = str(env.get("step_id") or "")

                if state == "effect":
                    eff = env.get("effect") or {}
                    try:
                        ev_name, ev_data = client.execute_effect(eff, log=ctx.log)
                    except Exception as exc:
                        env = client.step(
                            step_id=step_id,
                            event="effect_error",
                            data={"message": str(exc)},
                        )
                    else:
                        env = client.step(step_id=step_id, event=ev_name, data=ev_data)
                    continue

                if state == "ask":
                    ask_doc = env.get("ask") or {}
                    try:
                        answer = yield from self._yield_ask(ctx, ask_doc)
                    except Back:
                        env = client.step(step_id=step_id, event="back", data={})
                        continue
                    env = client.step(
                        step_id=step_id, event="ask_answer", data={"value": answer}
                    )
                    continue

                if state == "playback":
                    pb_doc = env.get("playback") or {}
                    client._clear_probe_cache()
                    pb, pb_handle = _deserialize_playback(pb_doc, self.REMOTE_SERVICE_ID or self.ID)
                    client._probe_scope = pb_handle
                    if self.ctx.proxy and not pb.proxy:
                        pb.proxy = self.ctx.proxy
                    if (
                        pb.lyrics is None
                        and isinstance(pb_doc.get("lyrics_source"), Mapping)
                    ):
                        pb.lyrics = client.resolve_local_lyrics(
                            pb_doc["lyrics_source"], pb.headers, origin=pb.manifest_url or pb.manifest_base_url,
                            log=ctx.log,
                        )
                    if (
                        pb.drm is not None
                        and not pb.drm.service_certificate
                        and isinstance(pb_doc.get("drm"), Mapping)
                        and pb_doc["drm"].get("service_certificate_url")
                    ):
                        cert_bytes = client.resolve_local_service_certificate(
                            pb_doc["drm"], pb.headers, origin=pb.manifest_url or pb.manifest_base_url, log=ctx.log
                        )
                        if cert_bytes:
                            pb.drm.service_certificate = cert_bytes
                    self._playback_handles[id(pb)] = pb_handle
                    raw_variants = pb_doc.get("variants")
                    if isinstance(raw_variants, list) and raw_variants:
                        deserialized_variants: list[Playback] = []
                        for index, v_doc in enumerate(raw_variants, 1):
                            if not isinstance(v_doc, Mapping):
                                ctx.log(f"Skipping invalid optional manifest {index}")
                                continue
                            try:
                                v_pb, v_handle = _deserialize_playback(
                                    v_doc, self.REMOTE_SERVICE_ID or self.ID
                                )
                                if self.ctx.proxy and not v_pb.proxy:
                                    v_pb.proxy = self.ctx.proxy
                                conflict = _variant_conflict(pb, v_pb)
                            except (ValueError, TypeError, KeyError, AttributeError, OverflowError, UrspProtocolError):
                                conflict = "invalid metadata"
                            if conflict:
                                ctx.log(f"Skipping optional manifest {index}: {conflict}")
                                self._discarded_handles.setdefault(id(pb), []).append(str(v_doc.get("playback_handle") or ""))
                                continue
                            client._probe_scope = v_handle
                            if (
                                v_pb.drm is not None
                                and not v_pb.drm.service_certificate
                                and isinstance(v_doc.get("drm"), Mapping)
                                and v_doc["drm"].get("service_certificate_url")
                            ):
                                v_cert = client.resolve_local_service_certificate(
                                    v_doc["drm"], v_pb.headers, origin=v_pb.manifest_url or v_pb.manifest_base_url,
                                    log=ctx.log,
                                )
                                if v_cert:
                                    v_pb.drm.service_certificate = v_cert
                            self._playback_handles[id(v_pb)] = v_handle
                            deserialized_variants.append(v_pb)
                        if deserialized_variants:
                            pb.merge_manifests = True
                            self._playback_variants[id(pb)] = deserialized_variants
                    yield ctx.emit(pb)
                    env = client.step(step_id=step_id, event="playback_ack", data={})
                    continue

                if state == "auth_status":
                    raw_st = env.get("auth_status") or {}
                    self._live_auth_profile = self.ctx.cookie_profile()
                    self._live_auth_status = AuthStatus(
                        logged_in=bool(raw_st.get("logged_in", False)),
                        label=str(raw_st.get("label") or "Ready"),
                        detail=str(raw_st.get("detail") or ""),
                        anonymous_ok=bool(raw_st.get("anonymous_ok", False)),
                        logout_available=bool(raw_st.get("logout_available", False)),
                    )
                    return

                if state == "error":
                    err = env.get("error") or {}
                    err_code = str(err.get("code") or "")
                    err_min = normalize_version_string(err.get("min_client_version"))
                    err_ref = str(err.get("ref") or "").strip()
                    err_msg = str(err.get("message") or "Remote service returned an error")
                    if err_code == "client_version_too_old" and err_min:
                        err_msg = format_min_client_version_error(err_min)
                    ctx.problem(
                        f"{self.NAME} (Remote)",
                        format_message_with_ref(err_msg, err_ref),
                    )
                    return

                if state != "done":
                    raise UrspProtocolError(f"Unexpected flow state: {state}")
                finished = True
                return
        except (UrspProtocolError, ValueError, TypeError, KeyError) as exc:
            ctx.problem(f"{self.NAME} (Remote)", str(exc))
        finally:
            self._flow_running = False
            # Some non-interactive drivers drain the iterator before delivery.
            # In that case the last outstanding playback owns session cleanup.
            if not finished or not self._playback_handles:
                self._close_flow(client)

    def _close_flow(self, client: RemoteServiceSessionClient) -> None:
        if self._active_client is client:
            handles = [*self._playback_handles.values(), *(h for group in self._discarded_handles.values() for h in group)]
            self._active_client = None
            self._playback_handles.clear()
            self._playback_variants.clear()
            self._discarded_handles.clear()
            self._track_handles.clear()
            try:
                self._release_handles(client, handles, LOG.debug)
            finally:
                client.close()

    def _yield_ask(self, ctx: FlowContext, doc: Mapping[str, Any]) -> Iterator[Ask]:
        kind = str(doc.get("type") or "pick").strip().lower()
        title = str(doc.get("title") or self.NAME)
        scope = str(doc.get("scope") or SCOPE_FLOW)
        hint = str(doc.get("hint") or "")

        if kind == "pick":
            multi = bool(doc.get("multi", False))
            choices = [
                Choice(
                    label=str(c.get("label") or ""),
                    value=int(c.get("index", i)),
                    detail=str(c.get("detail") or ""),
                    tags=tuple(str(t) for t in (c.get("tags") or ())),
                    style=str(c.get("style") or ""),
                    disabled=bool(c.get("disabled", False)),
                    navigates=bool(c.get("navigates", False)),
                    highlights=tuple(
                        (str(h[0]), str(h[1]))
                        for h in (c.get("highlights") or ())
                        if isinstance(h, (list, tuple)) and len(h) == 2
                    ),
                )
                for i, c in enumerate(doc.get("choices") or ())
                if isinstance(c, Mapping)
            ]
            answer = yield ctx.pick(
                title,
                choices,
                multi=multi,
                hint=hint,
                cursor=int(doc.get("cursor") or 0),
                preselected=[int(i) for i in (doc.get("preselected") or ())],
                scope=scope,
            )
            return answer

        raw_lines = [
            (str(item[0]), str(item[1]))
            if isinstance(item, (list, tuple)) and len(item) == 2
            else str(item)
            for item in (doc.get("lines") or ())
        ]
        if kind in {"prompt", "manual", "poll"}:
            qr = None
            raw = doc.get("qr")
            if isinstance(raw, str) and raw.strip():
                qr = QrPresentation(image_data=raw) if raw.startswith("data:image/") else QrPresentation(payload=raw)
            elif isinstance(raw, Mapping) and (raw.get("payload") or raw.get("image_data")):
                qr = QrPresentation(
                    payload=str(raw.get("payload") or ""),
                    image_data=str(raw.get("image_data") or ""),
                    fallback_url=str(raw.get("fallback_url") or ""),
                )
            if kind == "poll":
                interval = max(0.5, min(float(doc.get("interval_seconds") or 3), 300))
                # Await polls once immediately; wait one interval before resuming /step.
                first = True

                def tick():
                    nonlocal first
                    if first:
                        first = False
                        return None
                    return "tick"

                yield ctx.wait_for(
                    title, raw_lines, poll=tick, interval=interval, timeout=interval + 10,
                    hint=hint, qr=qr, scope=scope,
                )
                return "tick"
            answer = yield ctx.text(
                title,
                placeholder=str(doc.get("placeholder") or doc.get("prompt_label") or ""),
                qr=qr,
                default=str(doc.get("default") or ""),
                password=bool(doc.get("secret", False)),
                lines=raw_lines,
                scope=scope,
            )
            return answer

        if kind == "confirm":
            answer = yield ctx.confirm(title, default=bool(doc.get("default", True)), scope=scope)
            return answer

        if kind == "form":
            fields = [
                Field(
                    key=str(f.get("name") or f"f{i}"),
                    label=str(f.get("label") or f.get("name") or ""),
                    default=str(f.get("default") or ""),
                    password=bool(f.get("secret", False)),
                    placeholder=str(f.get("placeholder") or ""),
                    required=bool(f.get("required", True)),
                )
                for i, f in enumerate(doc.get("fields") or ())
                if isinstance(f, Mapping)
            ]
            if not fields or len({f.key for f in fields}) != len(fields):
                raise UrspProtocolError("Invalid remote form fields")
            answer = yield ctx.form(title, fields, lines=raw_lines, hint=hint, scope=scope)
            return answer

        if kind in {"notice", "panel"}:
            text = "\n".join(": ".join(item) if isinstance(item, tuple) else item for item in raw_lines)
            yield ctx.pick(
                title, [Choice(label=phrase("Continue"), value=True, detail=text)],
                hint=hint, scope=scope,
            )
            return True

        raise UrspProtocolError(f"Unsupported remote prompt: {kind}")

    # Standard Service entrypoints delegated cleanly to URSP v1 actions
    def open_url(self, ctx: FlowContext, target: str) -> Iterator[Ask]:
        yield from self._run_ursp_action(ctx, "open_url", target)

    def search(self, ctx: FlowContext, query: str) -> Iterator[Ask]:
        yield from self._run_ursp_action(ctx, "search", query)

    def live(self, ctx: FlowContext) -> Iterator[Ask]:
        yield from self._run_ursp_action(ctx, "live")

    def library(self, ctx: FlowContext) -> Iterator[Ask]:
        yield from self._run_ursp_action(ctx, "library")

    def login(self, ctx: FlowContext) -> Iterator[Ask]:
        self._live_auth_status = None
        yield from self._run_ursp_action(ctx, "login")

    def logout(self) -> None:
        self._live_auth_status = None
        store = self._token_store_for_ursp()
        if not store.cache_dir.is_dir():
            return
        with _TOKEN_LOCK:
            for path in store.cache_dir.iterdir():
                if path.name.lower().endswith((".json", ".bak")):
                    store.delete(path.name)

    # Delivery & License hooks
    def _playback_handle_for(self, playback: Playback | None, drm: DrmInfo | None = None) -> str:
        if drm is not None and drm.context.get("ursp_playback_handle"):
            return str(drm.context["ursp_playback_handle"])
        if playback is not None:
            if id(playback) in self._playback_handles:
                return self._playback_handles[id(playback)]
            if playback.drm and playback.drm.context.get("ursp_playback_handle"):
                return str(playback.drm.context["ursp_playback_handle"])
        return ""

    def _delivery_hook(self, hook, playback, payload, log):
        client = self._active_client
        if (not client or not client.session_id or not self.REMOTE_DESCRIPTOR
                or hook not in self.REMOTE_DESCRIPTOR.hooks or playback.from_export):
            return {}
        return client.run_hook_to_completion(
            hook=hook, payload={"playback_handle": self._playback_handle_for(playback), **payload}, log=log,
        )

    def _track_rows(self, streams, origins: Mapping[int, Playback] | None = None):
        # Only public metadata; signed URLs and headers stay local.
        rows = []
        used = set()
        for index, stream in enumerate(streams):
            source = str(stream.id or "")
            key = stream.remote_track_id or source or f"track-{index}"
            while key in used:
                key += f"-{index}"
            used.add(key)
            stream.remote_track_id = key
            extra = stream.extra if isinstance(stream.extra, Mapping) else {}
            row: dict[str, Any] = {
                "track_id": key,
                "id": source,
                "group_id": stream.group_id,
                "media_type": stream.media_type,
                "role": stream.role,
                "language": stream.language,
                "name": stream.name,
                "codecs": stream.codecs,
                "resolution": stream.resolution,
                "bandwidth": stream.bandwidth,
                "channels": stream.channels,
                "video_range": stream.video_range,
            }
            audio_track_id = extra.get("audioTrackId")
            if audio_track_id:
                row["audio_track_id"] = str(audio_track_id)
            if extra.get("subtitle_original"):
                row["subtitle_original"] = True
            if extra.get("allowed_cpc"):
                row["allowed_cpc"] = str(extra["allowed_cpc"])
            if origins is not None and id(stream) in origins:
                origin_handle = self._playback_handle_for(origins[id(stream)])
                if origin_handle:
                    row["playback_handle"] = origin_handle
            rows.append(row)
        return rows

    def _media_url(self, value, *, checked_hosts: set[tuple[str, int]] | None = None):
        client = self._active_client
        if not client or "http" not in client.descriptor.permissions or client.server.needs_permission_review(client.descriptor):
            raise UrspSandboxError("Review remote service hosts before delivery")
        url, host, port = validate_fetch_url(str(value or ""), self.REMOTE_ALLOWED_HOSTS)
        if not client._skip_dns_check and (checked_hosts is None or (host, port) not in checked_hosts):
            check_host_public_ips(host, port, via_proxy=bool(self.ctx.proxy))
            if checked_hosts is not None:
                checked_hosts.add((host, port))
        return url

    def augment_tracks(self, playback, tracks, log):
        result = self._delivery_hook(
            "augment_tracks", playback, {"tracks": self._track_rows(tracks.streams, tracks.origins)}, log,
        )
        additions = []
        # Only batch the DNS preflight for this hook response. Every URL still
        # goes through the permission and host checks above.
        checked_hosts: set[tuple[str, int]] = set()
        for row in result.get("tracks") or result.get("extra_tracks") or ():
            if not isinstance(row, Mapping):
                raise UrspProtocolError("Invalid additional track")
            media = str(row.get("media_type") or row.get("kind") or "subtitle")
            if media not in {"video", "audio", "subtitle"}:
                raise UrspProtocolError("Unknown additional track type")
            url = self._media_url(row.get("url"), checked_hosts=checked_hosts)
            metadata: dict[str, Any] = {}
            for key in (
                "id", "group_id", "name", "language", "role", "codecs",
                "extension", "channels", "resolution", "video_range",
            ):
                if key in row and row[key] is not None:
                    val = str(row[key]).strip()
                    if val or key == "name":
                        metadata[key] = val
            if row.get("bandwidth") is not None and not isinstance(row["bandwidth"], bool):
                try:
                    metadata["bandwidth"] = int(row["bandwidth"])
                except (TypeError, ValueError):
                    pass
            for key in ("duration", "frame_rate"):
                if row.get(key) is not None and not isinstance(row[key], bool):
                    try:
                        num = float(row[key])
                        if math.isfinite(num):
                            metadata[key] = num
                    except (TypeError, ValueError):
                        pass
            stream = StreamInfo(manifest_type="direct", media_type=media, url=url, original_url=url, **metadata)
            extra = row.get("extra") or {}
            if media == "subtitle" and extra.get("service_sidecar") == "subtitle":
                kind = extra.get("subtitle_kind") or stream.group_id or "normal"
                stream.extra.update(service_sidecar="subtitle", subtitle_reference_url=url, subtitle_kind=kind)
                if not any(ref.url == url for ref in playback.subtitle_references):
                    playback.subtitle_references.append(SubtitleReference(
                        url=url, kind=kind, language=stream.language or "und", name=stream.name or "",
                        format=stream.extension or "",
                    ))
            else:
                if media == "subtitle":
                    kind = extra.get("subtitle_kind") or stream.group_id or "normal"
                    stream.extra["subtitle_kind"] = str(kind)
                    if extra.get("subtitle_original"):
                        stream.extra["subtitle_original"] = True
                    raw_hdrs = row.get("headers")
                    if isinstance(raw_hdrs, Mapping) and raw_hdrs:
                        stream.extra["_unidl_subtitle_headers"] = {
                            str(k): str(v) for k, v in raw_hdrs.items() if str(k).strip()
                        }
                parsed_segments: list[SegmentInfo] = []
                for i, segment in enumerate(row.get("segments") or ()):
                    if not isinstance(segment, Mapping):
                        continue
                    try:
                        seg_idx = int(segment.get("index", i))
                    except (TypeError, ValueError):
                        seg_idx = i
                    seg_dur: float | None = None
                    if segment.get("duration") is not None and not isinstance(segment["duration"], bool):
                        try:
                            d = float(segment["duration"])
                            if math.isfinite(d):
                                seg_dur = d
                        except (TypeError, ValueError):
                            pass
                    parsed_segments.append(
                        SegmentInfo(
                            url=self._media_url(segment.get("url"), checked_hosts=checked_hosts),
                            index=seg_idx, duration=seg_dur,
                        )
                    )
                stream.segments = parsed_segments or [SegmentInfo(url=url, index=0, duration=stream.duration)]
            additions.append(stream)
        return additions

    def manifest_variants(self, playback: Playback, log: Callable[[str], None]) -> list[Playback]:
        """Return independently authorized URSP variant Playbacks for merged track picking."""
        del log
        return list(self._playback_variants.get(id(playback)) or ())

    def filter_tracks(self, playback, tracks, log):
        streams = list(tracks.selectable_streams)
        rows = self._track_rows(streams, origins=getattr(tracks, "origins", None))
        self._track_handles[id(playback)] = {
            row["track_id"]: row["playback_handle"] for row in rows if row.get("playback_handle")
        }
        result = self._delivery_hook("filter_tracks", playback, {"tracks": rows}, log)
        annotations = result.get("track_annotations")
        if isinstance(annotations, Mapping):
            by_id = {row["track_id"]: stream for stream, row in zip(streams, rows, strict=True)}
            for tid, patch in annotations.items():
                stream = by_id.get(str(tid))
                if stream is None or not isinstance(patch, Mapping):
                    continue
                labels = dict(patch)
                if patch.get("role"):
                    new_role = str(patch["role"]).strip()
                    existing_role = str(stream.role or "").strip()
                    labels["role"] = existing_role if new_role.casefold() in existing_role.casefold() else (
                        f"{existing_role} {new_role}".strip()
                    )
                stream.apply_labels(labels)
        keep = result.get("keep_track_ids", result.get("track_ids"))
        if keep is None:
            return None
        if not isinstance(keep, list):
            raise UrspProtocolError("Expected a list of track IDs")
        ids = {str(key) for key in keep}
        return [stream for stream, row in zip(streams, rows, strict=True) if row["track_id"] in ids]

    def reauthorize_playback(self, playback, request, log):
        if not isinstance(request, (VodSourceExpired, LiveSourceExpired)):
            return None
        payload = {"phase": request.phase, "status": request.status, "is_live": playback.is_live}
        if isinstance(request, VodSourceExpired):
            ids = [t.remote_track_id or t.source_id or t.track_id for t in request.tracks]
            payload.update(asset_id=request.asset_id, track_ids=ids)
            handles = getattr(self, "_track_handles", {}).get(id(playback), {})
            if ids and handles:
                rows = [{"track_id": key, "playback_handle": handles.get(key, "")} for key in ids]
                payload["tracks"] = rows
                origins = {row["playback_handle"] for row in rows}
                if len(origins) == 1 and (handle := origins.pop()):
                    payload["playback_handle"] = handle
        result = self._delivery_hook("reauthorize", playback, payload, log)
        raw_urls = result.get("manifest_urls") or [result.get("manifest_url")]
        if isinstance(raw_urls, str):
            raw_urls = [raw_urls]
        urls = tuple(self._media_url(url) for url in raw_urls if url)
        json_source = result.get("json_manifest")
        source = None
        base_url = None
        if json_source is not None:
            if not isinstance(json_source, Mapping):
                raise UrspProtocolError("Renewed JSON manifest must be an object")
            base_reference = (
                result.get("manifest_base_url") or playback.manifest_base_url
                or playback.manifest_url
            )
            if not base_reference:
                raise UrspProtocolError("Renewed JSON source needs a network base URL")
            base_url = self._media_url(base_reference)
            source = DeliverySource.from_json(json_source)
        if not urls and source is None:
            return None
        asset_id = str(result.get("asset_id") or result.get("vod_asset_id") or "")
        if isinstance(request, VodSourceExpired) and (not asset_id or asset_id != request.asset_id):
            raise UrspProtocolError("Renewal did not confirm the original asset")
        headers = result.get("headers")
        if client := getattr(self, "_active_client", None):
            client._clear_probe_cache()
        return PlaybackSourceRenewal(
            manifest_urls=urls, asset_id=asset_id,
            source=source, base_url=base_url,
            headers={str(k): str(v) for k, v in headers.items()} if isinstance(headers, Mapping) else None,
        )

    def reauthorize_live(self, playback, request, log):
        return self.reauthorize_playback(playback, request, log)

    def prepare_drm(self, playback: Playback, tracks, log: Callable[[str], None]) -> None:
        selected_streams = getattr(tracks, "selected", None) if tracks is not None else None
        if selected_streams is None and tracks is not None:
            selected_streams = getattr(tracks, "streams", None)
        if selected_streams is None and isinstance(tracks, (list, tuple)):
            selected_streams = tracks
        if playback.drm is not None and selected_streams:
            media_types = sorted(
                {
                    str(getattr(stream, "media_type", "") or "").strip().lower()
                    for stream in selected_streams
                    if str(getattr(stream, "media_type", "") or "").strip()
                }
            )
            if media_types:
                playback.drm.context["license_track_media_types"] = media_types

        desc = self.REMOTE_DESCRIPTOR
        client = self._active_client
        if desc is None or client is None or "prepare_drm" not in desc.hooks or not client.session_id:
            return
        selected_only = bool(
            playback.drm and playback.drm.context.get("license_inventory_mode") == "selected"
        )
        effective_system = (
            str(playback.drm.system).strip().lower()
            if playback.drm and playback.drm.system
            else str(self.drm_system() or "").strip().lower()
        )
        client._probe_scope = self._playback_handle_for(playback)
        probe_origin = playback.manifest_url or playback.manifest_base_url
        playlist_probes_left = 6
        init_probes_left = 4
        serialized_tracks: list[dict[str, Any]] = []
        session_fairplay_keys: list[list[str | None]] = []
        seen_session_fp: set[tuple[str, str | None]] = set()
        for stream in (selected_streams or ()):
            segments = getattr(stream, "segments", None) or ()
            seg_uris: list[str] = []
            hls_keys: list[dict[str, str]] = []
            seen_hls_keys: set[tuple[str, str]] = set()
            init_url = ""
            init_byte_range: list[int] | None = None
            for seg in segments:
                if getattr(seg, "index", None) == -1 and not init_url:
                    init_url = str(getattr(seg, "url", "") or "").strip()
                    br = getattr(seg, "byte_range", None)
                    if isinstance(br, tuple) and len(br) == 2:
                        init_byte_range = [int(br[0]), int(br[1])]
                ku = str(getattr(seg, "key_uri", None) or "").strip()
                if ku and ku not in seg_uris:
                    seg_uris.append(ku)
                if ku:
                    sm = str(getattr(seg, "encryption_scheme", None) or "").strip().upper()
                    sk = str(getattr(seg, "key_id", None) or "").strip()
                    if (ku, sm) not in seen_hls_keys and len(hls_keys) < 16:
                        seen_hls_keys.add((ku, sm))
                        hls_keys.append({"uri": ku, "method": sm, "key_id": sk})
                if len(seg_uris) >= 16 and init_url:
                    break
            extra = getattr(stream, "extra", None)
            extra_map = extra if isinstance(extra, Mapping) else {}
            for item in extra_map.get("hls_session_fairplay_keys") or ():
                if isinstance(item, (list, tuple)) and item:
                    fp_uri = str(item[0] or "").strip()
                    fp_kid = str(item[1]).strip() if len(item) > 1 and item[1] else None
                    if fp_uri and (fp_uri, fp_kid) not in seen_session_fp:
                        seen_session_fp.add((fp_uri, fp_kid))
                        session_fairplay_keys.append([fp_uri, fp_kid])
            kind_str = str(getattr(stream, "kind", "") or getattr(stream, "media_type", "") or "")
            media_type_str = str(getattr(stream, "media_type", "") or kind_str)
            encryption_str = str(
                getattr(stream, "encryption", "")
                or getattr(stream, "encryption_scheme", "")
                or ""
            )
            playlist_url = str(extra_map.get("playlist_url") or "")
            stream_url = str(
                getattr(stream, "url", "") or getattr(stream, "original_url", "") or ""
            )
            is_hls_media = (
                str(getattr(stream, "manifest_type", "") or "").strip().lower() == "hls"
                and media_type_str.lower() not in {"subtitle", "subtitles", "text"}
            )
            is_legacy_saes = encryption_str.strip().upper() in {"SAMPLE-AES", "SAMPLE_AES"}
            # Local zero-cloud-manifest probe for FairPlay/HLS playlists not yet expanded
            if (
                effective_system == "fairplay"
                and is_hls_media
                and not seg_uris
                and not init_url
                and playlist_probes_left > 0
            ):
                probe_target = playlist_url or stream_url
                if probe_target.startswith("https://"):
                    playlist_probes_left -= 1
                    pl_probe = client.probe_local_hls_playlist(
                        probe_target, _resource_headers(probe_origin, probe_target, playback.headers),
                    )
                    if pl_probe:
                        for ku in pl_probe.get("key_uris") or ():
                            if ku not in seg_uris:
                                seg_uris.append(ku)
                        for hk in pl_probe.get("hls_keys") or ():
                            if isinstance(hk, dict) and hk.get("uri"):
                                hls_keys.append(hk)
                        if pl_probe.get("encryption") and not encryption_str:
                            encryption_str = str(pl_probe["encryption"])
                        if pl_probe.get("is_legacy_sample_aes"):
                            is_legacy_saes = True
                        if pl_probe.get("init_url") and not init_url:
                            init_url = str(pl_probe["init_url"])
                            init_byte_range = pl_probe.get("init_byte_range")

            if effective_system == "fairplay" and not init_url and not is_hls_media:
                raw_track = extra_map.get("raw") or {}
                byte_range = raw_track.get("init_range") or raw_track.get("initRange") or {}
                if isinstance(byte_range, Mapping) and stream_url.startswith("https://"):
                    try:
                        start, end = int(byte_range["start"]), int(byte_range["end"])
                    except (KeyError, TypeError, ValueError):
                        pass
                    else:
                        if 0 <= start <= end:
                            init_url, init_byte_range = stream_url, [start, end]
            init_probe: dict[str, Any] = {}
            if (
                effective_system == "fairplay"
                and init_url.startswith("https://")
                and init_probes_left > 0
            ):
                init_probes_left -= 1
                br_tuple = (
                    (int(init_byte_range[0]), int(init_byte_range[1]))
                    if isinstance(init_byte_range, list) and len(init_byte_range) == 2
                    else None
                )
                init_probe = client.probe_local_init_segment(
                    init_url, br_tuple, _resource_headers(probe_origin, init_url, playback.headers),
                )

            track_kids: list[str] = []
            for raw_kid in (
                getattr(stream, "key_id", None),
                init_probe.get("init_kid"),
                *(extra_map.get("key_ids") or ()),
                extra_map.get("key_id"),
                *(getattr(seg, "key_id", None) for seg in segments),
            ):
                text_kid = str(raw_kid or "").strip()
                if text_kid and text_kid not in track_kids:
                    track_kids.append(text_kid)
            track_doc: dict[str, Any] = {
                "id": str(getattr(stream, "id", "") or ""),
                "kind": kind_str,
                "media_type": media_type_str,
                "url": stream_url,
                "codec": str(getattr(stream, "codec", "") or getattr(stream, "codecs", "") or ""),
                "language": str(getattr(stream, "language", "") or ""),
                "key_id": str(getattr(stream, "key_id", "") or init_probe.get("init_kid") or ""),
                "key_ids": track_kids,
                "bandwidth": int(getattr(stream, "bandwidth", 0) or 0),
                "video_range": str(getattr(stream, "video_range", "") or ""),
                "key_uris": seg_uris,
                "hls_keys": hls_keys,
                "has_segments": bool(segments) or bool(seg_uris) or bool(init_url),
                "encrypted": bool(getattr(stream, "encrypted", False) or seg_uris),
                "encryption": encryption_str,
                "is_legacy_sample_aes": is_legacy_saes,
                "has_init_map": bool(init_url or init_probe.get("has_init_map")),
                "init_scheme": str(init_probe.get("init_scheme") or ""),
                "init_kid": str(init_probe.get("init_kid") or ""),
                "playlist_url": playlist_url,
            }
            if init_url:
                track_doc["init_url"] = init_url
            if init_byte_range is not None:
                track_doc["init_byte_range"] = init_byte_range
            serialized_tracks.append(track_doc)
        res = client.run_hook_to_completion(
            hook="prepare_drm",
            payload={
                "playback_handle": self._playback_handle_for(playback),
                "system": playback.drm.system if playback.drm else self.drm_system(),
                "selected_only": selected_only,
                "license_track_kids": list(
                    (playback.drm.context.get("license_track_kids") or ()) if playback.drm else ()
                ),
                "hls_session_fairplay_keys": session_fairplay_keys,
                "tracks": serialized_tracks,
            },
            log=log,
        )
        drm_patch = res.get("drm")
        if not isinstance(drm_patch, Mapping) and any(
            k in res for k in ("materials", "material", "keys", "clear", "pssh", "wrm_header", "wrm_headers")
        ):
            drm_patch = res
        if isinstance(drm_patch, Mapping) and playback.drm is not None:
            if drm_patch.get("system"):
                playback.drm.system = str(drm_patch["system"]).lower()
            if drm_patch.get("clear"):
                playback.drm.clear = True
            if drm_patch.get("pssh"):
                playback.drm.pssh = str(drm_patch["pssh"])
            if drm_patch.get("wrm_header"):
                playback.drm.wrm_header = str(drm_patch["wrm_header"])
            if drm_patch.get("service_certificate_b64"):
                playback.drm.service_certificate = base64.b64decode(
                    str(drm_patch["service_certificate_b64"])
                )
            elif drm_patch.get("service_certificate_url") and not playback.drm.service_certificate:
                cert_bytes = client.resolve_local_service_certificate(
                    drm_patch, playback.headers, origin=probe_origin, log=log
                )
                if cert_bytes:
                    playback.drm.service_certificate = cert_bytes
            if drm_patch.get("playready_custom_data"):
                playback.drm.playready_custom_data = str(drm_patch["playready_custom_data"])
            if drm_patch.get("license_handle"):
                playback.drm.context["ursp_license_handle"] = str(drm_patch["license_handle"])
            if drm_patch.get("license_url"):
                playback.drm.license_url = str(drm_patch["license_url"])
            _apply_remote_drm_context_fields(playback.drm.context, drm_patch)
            if selected_only and (
                drm_patch.get("wrm_header")
                or drm_patch.get("wrm_headers")
                or drm_patch.get("pssh")
                or drm_patch.get("pssh_values")
            ):
                playback.drm.context.setdefault("selected_license_pssh", True)

            raw_mats: list[Mapping[str, Any]] = []
            if isinstance(drm_patch.get("materials"), list):
                raw_mats.extend(m for m in drm_patch["materials"] if isinstance(m, Mapping))
            if isinstance(drm_patch.get("material"), Mapping):
                raw_mats.append(drm_patch["material"])
            if raw_mats:
                norm_mats = normalize_custom_drm_materials(raw_mats)
                playback.drm.custom_drm_materials = norm_mats
                cbcs_keys, decryptor, disp_keys, allow_local = build_decryptor_from_materials(
                    norm_mats,
                    system_label=str(playback.drm.system or "Custom Remote DRM").upper(),
                )
                playback.drm.allow_local_vault = allow_local
                if cbcs_keys:
                    playback.keys = list(dict.fromkeys([*playback.keys, *cbcs_keys]))
                if decryptor is not None:
                    playback.drm.hls_decryptor = decryptor
                if disp_keys:
                    playback.display_keys = list(dict.fromkeys([*playback.display_keys, *disp_keys]))
                chosen_backend = str(self.settings.get("custom_drm_backend", "") or "").strip().lower()
                if drm_patch.get("server_vault_recorded") or (
                    self.REMOTE_IS_OFFICIAL
                    and chosen_backend
                    in {
                        "",
                        "auto",
                        "default",
                        "remote_unidl",
                        "remote unidl cloud",
                    }
                ):
                    playback.drm.context["remote_unidl_drm_recorded"] = True
            elif isinstance(drm_patch.get("keys"), list) and drm_patch["keys"]:
                playback.keys = list(
                    dict.fromkeys(str(k).strip() for k in drm_patch["keys"] if str(k).strip())
                )

    def format_keys(self, playback: Playback, keys: list[str]) -> list[str]:
        drm = playback.drm
        aliases = drm.context.get("kid_aliases") if drm is not None else None
        if not isinstance(aliases, Mapping) or not aliases:
            return list(keys)
        formatted: list[str] = []
        for entry in keys:
            text = str(entry or "").strip()
            kid_raw, sep, val = text.partition(":")
            if sep:
                norm_kid = kid_raw.strip().lower().replace("-", "")
                mapped = aliases.get(norm_kid)
                if isinstance(mapped, (list, tuple)) and mapped:
                    for alias in mapped:
                        pair = f"{alias}:{val}"
                        if pair not in formatted:
                            formatted.append(pair)
                    continue
                if isinstance(mapped, str) and mapped:
                    pair = f"{mapped}:{val}"
                    if pair not in formatted:
                        formatted.append(pair)
                    continue
            if text and text not in formatted:
                formatted.append(text)
        return formatted

    def resolve_keys(self, playback: Playback, log=None) -> list[str]:
        """Resolve local non-networked DRM tickets (single or per-track) with KID mapping."""
        drm = playback.drm
        if drm is None or not drm.needs_license:
            return []
        raw_records = drm.context.get("local_drm_authorizations")
        if not isinstance(raw_records, list) or not raw_records:
            resolved = list(super().resolve_keys(playback, log=log) or [])
            return _map_single_key_to_kids(resolved, drm.context.get("mpd_kids"))
        records = list(raw_records)
        if drm.context.get("license_inventory_mode") == "selected":
            media_types = set(drm.context.get("license_track_media_types") or ())
            if media_types:
                records = [
                    rec
                    for rec in records
                    if not str(rec.get("kind") or "") or str(rec.get("kind") or "") in media_types
                ]
        keys: list[str] = []
        for rec in records:
            auth_drm = DrmInfo(
                system=str(rec.get("system") or drm.system or "").lower() or None,
                init_data=rec.get("init_data"),
                pssh=rec.get("pssh"),
                wrm_header=rec.get("wrm_header"),
                headers=dict(drm.headers),
                context={**drm.context, "local_drm_authorizations": []},
                cdm=drm.cdm,
            )
            if not auth_drm.needs_license:
                continue
            scoped = replace(playback, drm=auth_drm, keys=[])
            resolved = list(super().resolve_keys(scoped, log=log) or [])
            keys.extend(_map_single_key_to_kids(resolved, rec.get("mpd_kids")))
        return list(dict.fromkeys(keys))

    def get_license(self, challenge: bytes, drm: DrmInfo) -> bytes:
        client = self._active_client
        if client is None or not client.session_id:
            raise CdmError("Remote service session is not active for license exchange")
        res = client.run_hook_to_completion(
            hook="license",
            payload={
                "playback_handle": self._playback_handle_for(None, drm),
                "license_handle": str(drm.context.get("ursp_license_handle") or ""),
                "system": drm.system or "widevine",
                "challenge_b64": base64.b64encode(challenge).decode("ascii"),
            },
        )
        lic_b64 = str(res.get("license_b64") or "")
        if not lic_b64:
            raise CdmError("Remote service license hook returned empty license")
        return base64.b64decode(lic_b64)

    def get_license_soap(self, challenge: str, drm: DrmInfo) -> str:
        client = self._active_client
        if client is None or not client.session_id:
            raise CdmError("Remote service session is not active for PlayReady license exchange")
        res = client.run_hook_to_completion(
            hook="license",
            payload={
                "playback_handle": self._playback_handle_for(None, drm),
                "license_handle": str(drm.context.get("ursp_license_handle") or ""),
                "system": "playready",
                "challenge_soap": challenge,
            },
        )
        soap = str(res.get("license_soap") or "")
        if not soap:
            raise CdmError("Remote service PlayReady license hook returned empty SOAP")
        return soap

    def prepare_download(self, playback: Playback, log: Callable[[str], None]) -> None:
        desc = self.REMOTE_DESCRIPTOR
        client = self._active_client
        if desc is None or client is None or "prepare_download" not in desc.hooks or not client.session_id:
            return
        selected_subs = [ref.as_document() for ref in playback.subtitle_references if ref.selected]
        res = client.run_hook_to_completion(
            hook="prepare_download",
            payload={
                "playback_handle": self._playback_handle_for(playback),
                "selected_subtitles": selected_subs,
            },
            log=log,
        )
        for sc_id in res.get("sidecar_ids") or ():
            track = client._sidecars.get(str(sc_id))
            if track is not None:
                playback.mux_imports.append(track)

    def _release_handles(self, client, handles, log) -> None:
        if not client.session_id or not self.REMOTE_DESCRIPTOR or "release" not in self.REMOTE_DESCRIPTOR.hooks:
            return
        for handle in dict.fromkeys(handles):
            if not handle:
                continue
            try:
                client.run_hook_to_completion(hook="release", payload={"playback_handle": handle}, log=log)
            except Exception:
                LOG.debug("Remote playback release failed")

    def release_playback(self, playback: Playback, log: Callable[[str], None]) -> None:
        client = self._active_client
        if client is None or id(playback) not in self._playback_handles:
            return
        targets = [playback, *self._playback_variants.pop(id(playback), [])]
        self._track_handles.pop(id(playback), None)
        handles = [self._playback_handles.pop(id(target), "") for target in targets]
        handles.extend(self._discarded_handles.pop(id(playback), ()))
        retained = set(self._playback_handles.values())
        retained.update(h for group in self._discarded_handles.values() for h in group)
        self._release_handles(client, [h for h in handles if h not in retained], log)
        if not self._flow_running and not self._playback_handles:
            self._close_flow(client)


def build_remote_service_class(
    descriptor: RemoteServiceDescriptor,
    server: RemoteServiceServerSpec,
) -> type[RemoteServiceProxy]:
    """Synthesize a unique, Registry-compatible ``RemoteServiceProxy`` subclass."""
    safe_id = make_safe_remote_service_id(server, descriptor.id)
    state_id = server.state_id(descriptor.id)
    compiled: list[re.Pattern[str]] = []
    for raw_pat in descriptor.url_patterns:
        try:
            compiled.append(re.compile(raw_pat, re.IGNORECASE))
        except re.error:
            continue

    media_map = {
        "movie": "video",
        "episode": "video",
        "event": "video",
        "channel": "video",
        "program": "video",
        "video": "video",
        "track": "audio",
        "station": "audio",
        "audio": "audio",
    }
    media_kinds = tuple(
        dict.fromkeys(media_map.get(m.lower(), "video") for m in descriptor.media_types)
    ) or ("video",)

    caps = set(descriptor.capabilities)
    cls_name = "Remote_" + re.sub(r"[^A-Za-z0-9_]", "_", safe_id)
    remote_settings = tuple(_setting_specs_from_descriptor(descriptor))
    uses_cookies = descriptor.auth_mode in {"cookies", "optional", "hybrid"}
    has_cookie_perm = uses_cookies or any(
        p in descriptor.permissions for p in ("cookies", "read_cookies")
    )
    attrs: dict[str, Any] = {
        "ID": safe_id,
        "SETTINGS_ID": state_id,
        "NAME": descriptor.name,
        "TAG": descriptor.tag or descriptor.id.upper()[:8],
        "GEOFENCE": tuple(descriptor.geofence),
        "MEDIA_TYPES": media_kinds,
        "SETTINGS": remote_settings,
        "USES_COOKIES": uses_cookies,
        "COOKIE_SERVICE_ID": (descriptor.id if server.is_official else state_id)
        if has_cookie_perm
        else "",
        "SUPPORTS_URL": "open_url" in caps or bool(compiled),
        "SUPPORTS_SEARCH": "search" in caps,
        "SUPPORTS_LIVE": "live" in caps,
        "SUPPORTS_LIBRARY": "library" in caps,
        "IS_REMOTE": True,
        "LIVE_REAUTHORIZATION": "reauthorize" in descriptor.hooks,
        "VOD_REAUTHORIZATION": "reauthorize" in descriptor.hooks,
        "REMOTE_SERVICE_ID": descriptor.id,
        "REMOTE_SERVER_ID": server.id,
        "REMOTE_SOURCE_NAME": server.name,
        "REMOTE_IS_OFFICIAL": server.is_official,
        "REMOTE_VERSION": descriptor.version,
        "REMOTE_MIN_CLIENT_VERSION": descriptor.min_client_version,
        "REMOTE_ENDPOINT": server.endpoint,
        "REMOTE_ALLOWED_HOSTS": tuple(descriptor.allowed_hosts),
        "REMOTE_PERMISSIONS": tuple(descriptor.permissions),
        "REMOTE_AUTH_MODE": descriptor.auth_mode,
        "REMOTE_DESCRIPTOR": descriptor,
        "REMOTE_SERVER_SPEC": server,
        "_COMPILED_URL_PATTERNS": tuple(compiled),
    }
    if descriptor.drm_systems:
        for sys_id in descriptor.drm_systems:
            low = str(sys_id or "").strip().lower()
            if low and low not in {"widevine", "playready", "monalisa"}:
                register_custom_remote(low)
        attrs["DRM_SYSTEMS"] = tuple(descriptor.drm_systems)
    return type(cls_name, (RemoteServiceProxy,), attrs)


# ------------------------------------------------------- catalog & manager


@dataclass
class RefreshSummary:
    total_services: int = 0
    added: int = 0
    updated: int = 0
    removed: int = 0
    permission_changed: int = 0
    errors: list[str] = field(default_factory=list)
    synced_at: int = 0
    official_snapshot: tuple[str, list[dict[str, Any]], int] | None = None
    official_base_time: int = 0

    def message(self) -> str:
        parts: list[str] = []
        if self.added:
            parts.append(f"+{self.added} added")
        if self.updated:
            parts.append(f"{self.updated} updated")
        if self.removed:
            parts.append(f"-{self.removed} removed")
        if self.permission_changed:
            parts.append(f"{self.permission_changed} need review")
        base = (
            f"{', '.join(parts)} ({self.total_services} total)"
            if parts
            else f"{self.total_services} remote service(s) up to date"
        )
        if self.errors:
            base += f" · {len(self.errors)} server(s) unreachable (using cache)"
        return base


def configured_remote_service_servers(config: Config) -> list[RemoteServiceServerSpec]:
    """Return all enabled URSP v1 servers: official Remote UniDL + custom YAML servers."""
    servers: list[RemoteServiceServerSpec] = []
    remote_cfg = config.remote_unidl_config()
    official = build_runtime_service_server(remote_cfg)
    if official is not None:
        servers.append(
            RemoteServiceServerSpec(
                id=str(official["id"]),
                name=str(official["name"]),
                endpoint=str(official["endpoint"]),
                token=str(official["token"]),
                enabled=True,
                allow_http=False,
                timeout=float(official["timeout"]),
                is_official=True,
                cache_key=str(official["cache_key"]),
                disabled_services=tuple(official["disabled_services"]),
                cookie_read_allowed=tuple(official["cookie_read_allowed"]),
            )
        )

    servers.extend(configured_custom_servers(config).values())
    return servers


def configured_custom_servers(config: Config) -> dict[int, RemoteServiceServerSpec]:
    """Map enabled custom sources to their original row, including legacy IDs."""
    servers: dict[int, RemoteServiceServerSpec] = {}
    used_ids: set[str] = set()
    for idx, raw in enumerate(config.remote_service_servers()):
        if not _bool(raw.get("enabled"), True):
            continue
        endpoint = str(raw.get("endpoint") or raw.get("url") or "").strip().rstrip("/")
        allow_http = _bool(raw.get("allow_http"), False)
        try:
            endpoint = _check_server_url(endpoint, allow_http=allow_http)
            raw_timeout = raw.get("timeout")
            if isinstance(raw_timeout, bool):
                raise ValueError
            timeout = 30.0 if raw_timeout is None else float(raw_timeout)
            if not math.isfinite(timeout):
                raise ValueError
        except (ValueError, TypeError, OverflowError, UrspProtocolError):
            LOG.warning("Skipping remote server #%s: invalid address or timeout", idx + 1)
            continue
        options = ("approved_hosts", "approved_permissions", "disabled_services", "cookie_read_allowed")
        if any(raw.get(key) is not None and not isinstance(raw.get(key), (list, tuple)) for key in options):
            LOG.warning("Skipping remote server #%s: invalid service options", idx + 1)
            continue
        sid = str(raw.get("id") or f"custom_{idx + 1}").strip().lower()
        slug = re.sub(r"[^a-z0-9]+", "_", sid).strip("_") or "custom"
        if slug in used_ids:
            # Older editors produced the same slug for distinct display names.
            suffix = hashlib.sha256(f"{endpoint}:{raw.get('name', '')}".encode()).hexdigest()[:12]
            sid = slug = f"{slug}_{suffix}"
            if slug in used_ids:
                continue
        used_ids.add(slug)
        scope = str(raw.get("service_instance") or "")
        cache_key = f"custom:{sid}:{endpoint}" + (f":{scope}" if scope else "")
        name = str(raw.get("name") or urlparse(endpoint).netloc or sid).strip()
        servers[idx] = RemoteServiceServerSpec(
            id=sid,
            name=name,
            endpoint=endpoint,
            token=str(raw.get("token") or raw.get("api_key") or "").strip(),
            enabled=True,
            allow_http=allow_http,
            timeout=max(5.0, min(120.0, timeout)),
            is_official=False,
            cache_key=cache_key,
            disabled_services=tuple(
                str(s).strip().lower() for s in (raw.get("disabled_services") or ()) if str(s).strip()
            ),
            cookie_read_allowed=tuple(
                str(s).strip().lower() for s in (raw.get("cookie_read_allowed") or ()) if str(s).strip()
            ),
            approved_hosts=tuple(
                str(h).strip().lower() for h in (raw.get("approved_hosts") or ()) if str(h).strip()
            ),
            approved_permissions=tuple(
                str(p).strip().lower() for p in (raw.get("approved_permissions") or ()) if str(p).strip()
            ),
            trust_declared_hosts=_bool(raw.get("trust_declared_hosts"), False),
        )
    return servers


class RemoteServiceManager:
    """Loads cached remote service proxies instantly and refreshes them on demand or schedule."""

    def __init__(self, config: Config):
        self.config = config
        self.cache = RemoteServiceCache(config.paths.cache)
        self._classes: list[type[RemoteServiceProxy]] = []
        self._lock = threading.RLock()
        self._sync_times: dict[str, int] = {}
        self._retry_after: dict[str, float] = {}
        self._last_synced_at: int = 0
        self.load_from_cache()

    @property
    def classes(self) -> list[type[RemoteServiceProxy]]:
        return list(self._classes)

    @property
    def last_synced_at(self) -> int:
        return self._last_synced_at

    def descriptors_for_official(self) -> list[RemoteServiceDescriptor]:
        """Return all discovered official descriptors (including disabled ones) for settings UI."""
        remote_cfg = self.config.remote_unidl_config()
        official = build_runtime_service_server(remote_cfg)
        if official is not None:
            descriptors, _synced, _name = self.cache.get_source(str(official["cache_key"]))
            if _synced >= remote_cfg.services_synced_at and _synced:
                return descriptors
        return [
            d
            for item in (remote_cfg.discovered_services or ())
            if (d := RemoteServiceDescriptor.from_dict(item)) is not None
        ]

    def descriptors_for_custom_server(self, server_id: str, endpoint: str) -> list[RemoteServiceDescriptor]:
        """Return cached descriptors for a specific custom URSP v1 server."""
        for server in configured_remote_service_servers(self.config):
            if not server.is_official and server.id == server_id.strip().lower() and server.endpoint == endpoint.rstrip("/"):
                return self.cache.get_source(server.effective_cache_key)[0]
        return []

    def sync_official_cache_from_config(self) -> bool:
        """Mirror a newer ``/v1/ping`` official service snapshot (including empty lists) into cache."""
        with self._lock:
            remote_cfg = self.config.remote_unidl_config()
            official = build_runtime_service_server(remote_cfg)
            if official is None or int(remote_cfg.services_synced_at or 0) <= 0:
                return False
            cache_key = str(official["cache_key"])
            _existing, cache_synced_at, existing_name = self.cache.get_source(cache_key)
            cfg_synced_at = int(remote_cfg.services_synced_at or 0)
            if cfg_synced_at <= cache_synced_at:
                return False
            descriptors = [
                d
                for item in (remote_cfg.discovered_services or ())
                if (d := RemoteServiceDescriptor.from_dict(item)) is not None
            ]
            self.cache.put_source(
                cache_key,
                endpoint=str(official["endpoint"]),
                server_name=existing_name or str(official["name"]),
                descriptors=descriptors,
                synced_at=cfg_synced_at,
            )
            return True

    def catalog_revision(self, key: str) -> tuple[int, int]:
        """Track both sources: a ping can supersede the file and vice versa."""
        with self._lock:
            cfg = self.config.remote_unidl_config()
            official = build_runtime_service_server(cfg)
            ping = cfg.services_synced_at if official and official["cache_key"] == key else 0
            return self.cache.get_source(key)[1], int(ping or 0)

    def persist_official_catalog(self, key: str, *, revision: tuple[int, int] | None = None) -> None:
        """UI thread only. Never publish a late result over a newer ping or eviction."""
        with self._lock:
            cfg = self.config.remote_unidl_config()
            official = build_runtime_service_server(cfg)
            profile = active_key_profile(cfg)
            if not official or official["cache_key"] != key or profile is None:
                return
            rows, stamp, _ = self.cache.get_source(key)
            if revision is not None and revision != (stamp, profile.services_synced_at):
                return
            if stamp <= profile.services_synced_at:
                return
            profile.discovered_services = [row.to_dict() for row in rows]
            profile.services_synced_at = stamp
            sync_active_fields(cfg)
            self.config.save_remote_unidl(cfg)

    def evict_service(self, server_cache_key: str, remote_service_id: str) -> bool:
        """Remove one revoked/disabled remote service from local disk cache and active classes."""
        target_id = str(remote_service_id or "").strip().lower()
        if not server_cache_key or not target_id:
            return False
        with self._lock:
            descriptors, synced_at, srv_name = self.cache.get_source(server_cache_key)
            remote_cfg = self.config.remote_unidl_config()
            official = build_runtime_service_server(remote_cfg)
            is_official = official is not None and str(official["cache_key"]) == server_cache_key
            if is_official and (not synced_at or remote_cfg.services_synced_at > synced_at):
                descriptors = self.descriptors_for_official()
            remaining = [d for d in descriptors if d.id != target_id]
            cfg_has = is_official and any(
                str(item.get("id") or "").strip().lower() == target_id
                for item in (remote_cfg.discovered_services or ())
            )
            if len(remaining) == len(descriptors) and not cfg_has:
                return False
            endpoint = str(official["endpoint"]) if is_official and official else ""
            if not endpoint:
                for srv in configured_remote_service_servers(self.config):
                    if srv.effective_cache_key == server_cache_key:
                        endpoint = srv.endpoint
                        srv_name = srv_name or srv.name
                        break
            if not endpoint:
                return False
            new_sync = max(
                int(time.time()),
                int(synced_at or 0) + 1,
                int(remote_cfg.services_synced_at or 0) + 1 if is_official else 0,
            )
            self.cache.put_source(
                server_cache_key,
                endpoint=endpoint,
                server_name=srv_name or "Remote UniDL",
                descriptors=remaining,
                synced_at=new_sync,
            )
            self._load_catalog()
            return True

    def load_from_cache(self) -> list[type[RemoteServiceProxy]]:
        """Instant zero-network load from local JSON cache + Remote UniDL /v1/ping cache."""
        with self._lock:
            return self._load_catalog()

    def _load_catalog(self) -> list[type[RemoteServiceProxy]]:
        servers = configured_remote_service_servers(self.config)
        remote_cfg = self.config.remote_unidl_config()
        times: dict[str, int] = {}
        built: list[type[RemoteServiceProxy]] = []
        newest_sync = 0
        for server in servers:
            if not server.enabled:
                continue
            descriptors, synced_at, _srv_name = self.cache.get_source(server.effective_cache_key)
            # An authoritative /v1/ping snapshot (including an empty list after tier revocation)
            # always supersedes an older or absent remote_services.json entry.
            if (
                server.is_official
                and int(remote_cfg.services_synced_at or 0) > 0
                and (not synced_at or int(remote_cfg.services_synced_at or 0) > synced_at)
            ):
                descriptors = [
                    d
                    for item in remote_cfg.discovered_services
                    if (d := RemoteServiceDescriptor.from_dict(item)) is not None
                ]
                synced_at = int(remote_cfg.services_synced_at or 0)
            times[server.effective_cache_key] = synced_at
            newest_sync = max(newest_sync, synced_at)
            for desc in descriptors:
                if not server.is_service_enabled(desc.id):
                    continue
                try:
                    built.append(build_remote_service_class(desc, server))
                except (TypeError, ValueError, KeyError, OverflowError, RecursionError):
                    LOG.warning("Skipping invalid remote service descriptor: %s", desc.id)
        built.sort(key=lambda cls: (cls.NAME.casefold(), cls.ID))
        self._sync_times = times
        self._classes = built
        self._last_synced_at = newest_sync
        return list(built)

    @property
    def official_synced_at(self) -> int:
        current = build_runtime_service_server(self.config.remote_unidl_config())
        return self._sync_times.get(current["cache_key"], 0) if current else 0

    def _due(self, key: str, interval: int) -> bool:
        return (
            interval > 0
            and time.time() - self._sync_times.get(key, 0) >= interval * 60
            and time.monotonic() >= self._retry_after.get(key, 0)
        )

    def needs_periodic_refresh(self) -> bool:
        interval = self.config.remote_unidl_config().services_refresh_minutes
        return any(self._due(s.effective_cache_key, interval) for s in configured_remote_service_servers(self.config))

    def refresh_all(
        self,
        *,
        session: requests.Session | None = None,
        periodic: bool = False,
        source_key: str | None = None,
    ) -> RefreshSummary:
        """Only publish results for the exact source that started the request.

        The catalog file is authoritative after a sync (including an empty result).
        Never rewrite account YAML from a network worker.
        """
        servers = configured_remote_service_servers(self.config)
        interval = self.config.remote_unidl_config().services_refresh_minutes
        summary = RefreshSummary()
        revisions = {
            s.effective_cache_key: self.catalog_revision(s.effective_cache_key)
            for s in servers if source_key is None or s.effective_cache_key == source_key
        }
        for server in servers:
            key = server.effective_cache_key
            if key not in revisions:
                continue
            if periodic and not self._due(key, interval):
                continue
            if server not in configured_remote_service_servers(self.config):
                continue
            try:
                srv_name, descriptors = fetch_server_services(server, session=session)
                with self._lock:
                    if server not in configured_remote_service_servers(self.config):
                        continue
                    if revisions[key] != self.catalog_revision(key):
                        continue
                    now = max(int(time.time()), max(revisions[key]) + 1)
                    diff: SyncDiff = self.cache.put_source(
                        key, endpoint=server.endpoint, server_name=srv_name,
                        descriptors=descriptors, synced_at=now,
                    )
                    self._retry_after.pop(key, None)
                    summary.synced_at = now
                    if server.is_official:
                        summary.official_base_time = revisions[key][1]
                        summary.official_snapshot = (
                            key,
                            [d.to_dict() for d in descriptors],
                            now,
                        )
            except (UrspProtocolError, requests.RequestException, OSError, ValueError, TypeError) as exc:
                self._retry_after[key] = time.monotonic() + max(120, min(interval * 60, 900))
                summary.errors.append(f"{server.name}: {exc}")
                continue
            summary.added += len(diff.added)
            summary.updated += len(diff.updated)
            summary.removed += len(diff.removed)
            summary.permission_changed += len(diff.permission_changed)

        self.load_from_cache()
        summary.total_services = len(self._classes)
        return summary
