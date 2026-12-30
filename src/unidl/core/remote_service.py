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
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import requests

from ..downloader.models import SegmentInfo, StreamInfo
from . import naming
from . import remotecdm as remote_cdm_mod
from .cache import TokenStore, secure_token_tree
from .cdm import CdmError, system_of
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
from .network import NetworkSession, current_cleanup_remaining, request_with_aia_fallback
from .playback import DrmInfo, ExternalTrack, Playback, SubtitleReference
from .qr import QrPresentation
from .remote.metadata import MetadataPolicy
from .remote.probe import LocalProbes
from .remote.probe import _parse_hls_media_probe as _parse_hls_media_probe
from .remote.tracks import apply_annotations, merge_filter_result
from .remote.transport import (
    ProviderTransport,
    _curl_cffi_available,
    _gzip_unsupported,
    _httpx_available,
    _httpx_http2_available,
    _resource_headers,
    _rnet_available,
    _setting_bool,
)
from .remote.transport import (
    _resolve_impersonate_target as _resolve_impersonate_target,
)
from .remote.websocket import WebSocketTransport, _ws_library_available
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
    format_message_with_ref,
    format_min_client_version_error,
    is_client_version_supported,
    make_safe_remote_service_id,
    normalize_version_string,
    validate_fetch_url,
    validate_sidecar_filename,
    validated_setting_specs,
)
from .remote_unidl import _bool, active_key_profile, build_runtime_service_server, sync_active_fields
from .secureio import atomic_write_bytes, private_directory
from .service import AuthStatus, Service, ServiceContext
from .settings import Option, Setting, cookie_profile_setting
from .titles import Title, TitleKind
from .vault import vault_service_id

LOG = logging.getLogger(__name__)
_TOKEN_LOCK = threading.RLock()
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


_WINDOWS_RESERVED_STEMS = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def _token_digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:24]


def _safe_remote_token_dirname(service_id: str, remote_service_id: str = "") -> str:
    """Return the canonical cross-platform folder name under ``paths.tokens`` (``remote_<service>``)."""
    raw = str(service_id or "").strip().lower()
    slug = re.sub(r"[^a-z0-9_-]+", "_", raw).strip("._-")
    if not slug:
        fallback = re.sub(
            r"[^a-z0-9_-]+", "_", str(remote_service_id or "").strip().lower()
        ).strip("._-")
        slug = f"remote_{fallback or 'service'}"
    elif not slug.startswith("remote_"):
        slug = f"remote_{slug}"
    if slug.split(".", 1)[0] in _WINDOWS_RESERVED_STEMS:
        slug = f"remote_{slug}"
    return slug[:96]


def _safe_token_profile_dirname(profile: str) -> str:
    """Return a cross-platform, case-collision-safe folder name for a non-default profile."""
    raw = str(profile or "").strip()
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw).strip("._ ")[:32]
    stem = cleaned.lower().split(".", 1)[0] if cleaned else ""
    needs_hash = (
        not cleaned
        or stem in _WINDOWS_RESERVED_STEMS
        or cleaned != raw
        or cleaned.lower() != raw
    )
    if not cleaned or stem in _WINDOWS_RESERVED_STEMS:
        cleaned = f"profile_{cleaned}" if cleaned else "profile"
    if needs_hash:
        return f"{cleaned[:24]}~{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:8]}"
    return cleaned


def _ursp_token_filename(key: str) -> str:
    """Keep readable legacy names; never lose information by truncation or substitution."""
    key = str(key or "").strip()
    stem = re.sub(r"[^a-zA-Z0-9._-]", "_", key)[:64].strip(". ")
    if not stem:
        raise UrspSandboxError("storage_op token key is invalid")
    base_stem = stem[:-5] if stem.lower().endswith(".json") else stem
    if (
        stem != key
        or stem.lower().endswith(".json.json")
        or base_stem.lower().split(".", 1)[0] in _WINDOWS_RESERVED_STEMS
    ):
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


def _migrate_orphaned_official_ursp_dirs(ursp_root: Path, svc_slug: str, target_dir: Path) -> None:
    """Adopt official service sessions stranded under older domain/key ``_ursp/<slug>_<hash>`` dirs.

    Newest JSON mtime is migrated first so the most recent session always keeps the canonical
    filename while any older conflicting copy is safely archived as ``.bak`` (and cleaned up on
    logout without resurrection).
    """
    pattern = re.compile(rf"^{re.escape(svc_slug)}_[0-9a-f]{{8}}$")
    candidates: list[tuple[float, Path]] = []
    try:
        entries = list(ursp_root.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir() or not pattern.fullmatch(entry.name):
            continue
        newest = 0.0
        try:
            for item in entry.iterdir():
                if item.is_symlink() or not item.is_file() or not item.name.lower().endswith(".json"):
                    continue
                newest = max(newest, item.stat().st_mtime)
        except OSError:
            continue
        candidates.append((newest, entry))
    candidates.sort(key=lambda pair: (-pair[0], pair[1].name))
    for _mtime, legacy_dir in candidates:
        _migrate_ursp_token_dir(legacy_dir, target_dir)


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
    http = NetworkSession() if session is None else session
    if session is None:
        http.trust_env = False
    try:
        resp = request_with_aia_fallback(
            http,
            "GET",
            f"{base}/v1/services",
            retry_delays=(0.2, 0.5),
            headers=_ursp_headers(server.token),
            timeout=max(5.0, float(server.timeout)),
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise UrspProtocolError(
            f"Could not reach remote service server {server.name}: {exc}",
            code="offline",
        ) from exc
    finally:
        # Non-streaming requests have already read the response body.
        if session is None:
            http.close()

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


_MAX_HELP_MARKDOWN_CHARS = 128 * 1024


def fetch_service_help(
    server: RemoteServiceServerSpec,
    service_id: str,
    *,
    session: requests.Session | None = None,
    timeout: float = 5.0,
) -> str:
    """Fetch optional service README Markdown from ``GET {endpoint}/v1/services/{id}/help``."""
    sid = str(service_id or "").strip().lower()
    if not sid or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", sid):
        return ""
    try:
        base = _check_server_url(server.endpoint, allow_http=server.allow_http)
    except UrspProtocolError:
        return ""
    http = NetworkSession() if session is None else session
    if session is None:
        http.trust_env = False
    try:
        resp = http.request(
            "GET",
            f"{base}/v1/services/{sid}/help",
            headers=_ursp_headers(server.token),
            timeout=max(2.0, min(15.0, float(timeout))),
            allow_redirects=False,
        )
    except requests.RequestException:
        return ""
    finally:
        if session is None:
            http.close()
    if resp.status_code != 200:
        return ""
    try:
        payload = resp.json()
    except ValueError:
        return ""
    if not isinstance(payload, Mapping) or str(payload.get("protocol") or "") != URSP_PROTOCOL:
        return ""
    markdown = payload.get("markdown")
    if not isinstance(markdown, str):
        return ""
    if len(markdown) > _MAX_HELP_MARKDOWN_CHARS:
        markdown = markdown[:_MAX_HELP_MARKDOWN_CHARS]
    return markdown.strip()


# ------------------------------------------------------- client effect exec


@dataclass
class _LocalCdmHandle:
    system: str
    remote_cdm: Any | None = None
    local_cdm: Any | None = None
    session_id: Any = None


class RemoteServiceSessionClient(ProviderTransport, WebSocketTransport, LocalProbes):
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
        self._init_ws()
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

        remaining = current_cleanup_remaining()
        retry_delays = () if (remaining is not None and remaining <= 1.5) else (0.2, 0.5)
        control_pre_response_only = method.upper() not in {"GET", "HEAD", "DELETE"}
        try:
            resp = request_with_aia_fallback(
                self._control,
                method,
                f"{self.base_url}{path}",
                retry_delays=retry_delays,
                pre_response_only=control_pre_response_only,
                headers=headers,
                **req_kwargs,
            )
            if sent_gzip and _gzip_unsupported(resp):
                # Graceful fallback for third-party URSP servers without gzip request decoding
                self._gzip_requests = False
                retry_headers = _ursp_headers(self.server.token)
                retry_remaining = current_cleanup_remaining()
                resp = request_with_aia_fallback(
                    self._control,
                    method,
                    f"{self.base_url}{path}",
                    retry_delays=() if (retry_remaining is not None and retry_remaining <= 1.5) else (0.2,),
                    pre_response_only=True,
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
            "http_impersonate": _curl_cffi_available(),
            "rnet_impersonate": _rnet_available(),
            "mp4_sample_ecb": True,
            "mp4_meta_probe_v2": True,
            "browser_callback": True,
            "http_client_httpx": _httpx_available(),
            "http2": _httpx_http2_available(),
            "http_client_cert": True,
            "request_gzip": True,
            "cdm_op": True,
            "cdm_parse_key_types": True,
            "drm_op": True,
            "cleanup_op": True,
            "ws_op": _ws_library_available() or self._ws_factory is not None,
            "manifest_variants": True,
            "track_annotations": True,
            "prepare_drm_probe": True,
            "hls_drm_probe_selection": True,
            "hls_metadata_probe": True,
            "license_init_data": True,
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
        self._close_rnet_sessions()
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
                client = remote_cdm_mod.RemoteCdm(remote, log=log, service=vault_service_id(self.service))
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
            raw_types = effect.get("key_types")
            allowed_types = (
                {str(t).strip().upper() for t in raw_types if str(t).strip()}
                if isinstance(raw_types, (list, tuple)) and raw_types
                else None
            )
            allow_all = bool(allowed_types and "ALL" in allowed_types)
            if handle.remote_cdm is not None:
                if handle.system == "playready":
                    handle.remote_cdm.parse_license(str(effect.get("license_soap") or ""))
                else:
                    lic = base64.b64decode(str(effect.get("license_b64") or ""))
                    handle.remote_cdm.parse_license(lic)
                if allowed_types:
                    typed = handle.remote_cdm.typed_keys(key_types=allowed_types)
                    return {
                        "keys": [f"{item['kid']}:{item['key']}" for item in typed],
                        "typed_keys": typed,
                    }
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
                if allowed_types:
                    typed = [
                        {"kid": k.key_id.hex, "key": k.key.hex(), "type": "CONTENT"}
                        for k in handle.local_cdm.get_keys(handle.session_id)
                    ]
                    return {"keys": keys, "typed_keys": typed}
                return {"keys": keys}
            else:
                lic = base64.b64decode(str(effect.get("license_b64") or ""))
                handle.local_cdm.parse_license(handle.session_id, lic)
                raw_keys = list(handle.local_cdm.get_keys(handle.session_id))
                if allowed_types:
                    typed = []
                    for k in raw_keys:
                        ktype = str(getattr(k, "type", "CONTENT")).upper()
                        if allow_all or ktype in allowed_types:
                            typed.append({"kid": k.kid.hex, "key": k.key.hex(), "type": ktype})
                    return {
                        "keys": [f"{item['kid']}:{item['key']}" for item in typed],
                        "typed_keys": typed,
                    }
                keys = [
                    f"{k.kid.hex}:{k.key.hex()}"
                    for k in raw_keys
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
    for list_key in (
        "pssh_values",
        "wrm_headers",
        "playready_psshs",
        "license_track_kids",
        "mpd_kids",
        "mp4_meta_keys",
    ):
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
    if raw_drm.get("release_after_license") is True:
        context["release_after_license"] = True
    if raw_drm.get("init_data_complete") is True:
        # A service completed an explicit local probe plan; do not scan the ladder again.
        context["selected_license_pssh"] = True
        for system in ("widevine", "playready"):
            context[f"init_data_scanned_{system}"] = True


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


_SAFE_REMOTE_STANDALONE_ARGS = frozenset({
    "--append-url-params",
    "--live-perform-as-vod",
    "--live-dvr-as-vod",
    "--allow-hls-multi-ext-map",
    "--vgc",
    "--vgc-keep-opaque",
    "--decode-audio-vivid",
    "--no-live-real-time-merge",
    "--no-live-keep-segments",
    "--no-live-pipe-mux",
})
_SAFE_REMOTE_BOOL_ARGS = frozenset({
    "--live-real-time-merge",
    "--live-keep-segments",
    "--live-pipe-mux",
})
_SAFE_REMOTE_VALUE_ARGS = frozenset({
    "--ad-keyword",
    "--custom-range",
})
_REMOTE_BOOL_TOKENS = frozenset({"0", "1", "true", "false", "yes", "no", "on", "off"})


def _deserialize_extra_args(raw: Any) -> list[str]:
    """Allow only safe, typed Core delivery flags from remote playback payloads."""
    if not isinstance(raw, (list, tuple)):
        return []
    tokens = [str(item).strip() for item in raw if item not in (None, "")]
    if len(tokens) > 64:
        tokens = tokens[:64]
    accepted: list[str] = []
    idx = 0
    while idx < len(tokens) and len(accepted) < 32:
        token = tokens[idx]
        if len(token) > 256 or any(ch in token for ch in ("\x00", "\r", "\n")):
            idx += 1
            continue
        flag, equals, inline = token.partition("=")
        if flag in _SAFE_REMOTE_STANDALONE_ARGS and not equals:
            accepted.append(flag)
        elif flag in _SAFE_REMOTE_BOOL_ARGS:
            if equals:
                if inline.strip().lower() in _REMOTE_BOOL_TOKENS:
                    accepted.append(f"{flag}={inline.strip().lower()}")
            else:
                accepted.append(flag)
                if idx + 1 < len(tokens) and tokens[idx + 1].strip().lower() in _REMOTE_BOOL_TOKENS:
                    idx += 1
                    accepted.append(tokens[idx].strip().lower())
        elif flag in _SAFE_REMOTE_VALUE_ARGS:
            if equals:
                val = inline.strip()
                if val and len(val) <= 200 and not any(ch in val for ch in ("\x00", "\r", "\n")):
                    accepted.append(f"{flag}={val}")
            elif idx + 1 < len(tokens):
                idx += 1
                val = tokens[idx].strip()
                if val and len(val) <= 200 and not any(ch in val for ch in ("\x00", "\r", "\n")):
                    accepted.extend((flag, val))
        else:
            LOG.debug("Ignoring unsupported remote extra_args flag: %s", flag)
        idx += 1
    return accepted


def _deserialize_playback(
    doc: Mapping[str, Any],
    default_service_id: str,
    *,
    metadata: MetadataPolicy | None = None,
    save_name_fn: Callable[[Title], str] | None = None,
) -> tuple[Playback, str]:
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
    chapters, attachments, lyrics = (metadata or MetadataPolicy()).read(doc, title)

    raw_save_name = str(doc.get("save_name") or "").strip()
    has_structured_title = bool(
        str(raw_title.get("name") or raw_title.get("channel") or "").strip()
    )
    use_raw_save_name = (
        bool(doc.get("custom_save_name"))
        or not has_structured_title
        or (
            bool(raw_save_name)
            and naming._find_release_marker(raw_save_name, allow_live_source=title.is_live) is not None
        )
    )
    if use_raw_save_name:
        resolved_save_name = raw_save_name or title.name or "output"
    else:
        formatted = (
            save_name_fn(title)
            if callable(save_name_fn)
            else naming.save_name_for(title)
        )
        resolved_save_name = str(formatted or raw_save_name or title.name or "output")

    pb = Playback(
        title=title,
        save_name=resolved_save_name,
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
        extra_args=_deserialize_extra_args(doc.get("extra_args")),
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
                if (sys_obj := get_drm(sid)) is not None
                and sys_obj.is_custom_remote
                and sid != "mp4_sample_ecb"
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
        """Store remote sessions under ``<paths.tokens>/remote_<service>/`` on all platforms.

        Default-profile sessions live directly in ``<paths.tokens>/<self.ID>/`` (for example,
        ``<paths.tokens>/remote_nowtv/``), beside native folders (``<paths.tokens>/nowtv/``)
        without ever mixing remote credentials with local sessions. Named profiles stay isolated
        under ``<paths.tokens>/<self.ID>/profiles/<profile>/``.

        Legacy ``<paths.tokens>/_ursp/<slug>_<hash>/`` and ``<paths.tokens>/_ursp/<hash>/``
        directories are migrated automatically once and pruned when empty.
        """
        server = self.REMOTE_SERVER_SPEC
        assert server is not None
        profile = str(self.ctx.cookie_profile() or "").strip()
        remote_dir_name = _safe_remote_token_dirname(self.ID, self.REMOTE_SERVICE_ID)
        profile_dir_name = _safe_token_profile_dirname(profile) if profile else ""
        scope_key = (
            f"{remote_dir_name}/profiles/{profile_dir_name}" if profile_dir_name else remote_dir_name
        )
        if self._token_store_override is None or self._token_scope != scope_key:
            tokens_root = self.ctx.config.paths.tokens
            target_dir = (
                tokens_root / remote_dir_name / "profiles" / profile_dir_name
                if profile_dir_name
                else tokens_root / remote_dir_name
            )
            ursp_root = tokens_root / "_ursp"
            source = (
                server.effective_cache_key
                if server.is_official
                else server.state_id(self.REMOTE_SERVICE_ID)
            )
            identity = (source, self.REMOTE_SERVICE_ID, profile)
            legacy_scope = hashlib.sha256("\0".join(identity).encode()).hexdigest()[:32]
            svc_slug = (
                re.sub(r"[^a-z0-9_-]+", "_", (self.REMOTE_SERVICE_ID or self.ID).lower()).strip("_")[:32]
                or "service"
            )
            legacy_dirs = (
                ursp_root / f"{svc_slug}_{legacy_scope[:8]}",
                ursp_root / legacy_scope,
            )
            with _TOKEN_LOCK:
                for legacy_dir in legacy_dirs:
                    _migrate_ursp_token_dir(legacy_dir, target_dir)
                if server.is_official and not profile and ursp_root.is_dir() and not ursp_root.is_symlink():
                    _migrate_orphaned_official_ursp_dirs(ursp_root, svc_slug, target_dir)
                if ursp_root.is_dir() and not ursp_root.is_symlink():
                    try:
                        ursp_root.rmdir()
                    except OSError:
                        pass
                self._token_store_override = TokenStore(target_dir)
                self._token_scope = scope_key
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
        requires_cookie_read = bool(desc and "read_cookies" in desc.permissions)
        can_read_cookie = bool(server and desc and server.permits_cookie_read(desc))
        can_use_cookie = bool(server and desc and (server.permits_cookie_use(desc) or can_read_cookie))
        if mode == "cookies":
            jar_usable = can_read_cookie if requires_cookie_read else can_use_cookie
            info = self.ctx.cookie_info() if (jar_usable or can_use_cookie) else None
            if jar_usable and info is not None and info.count > 0:
                return AuthStatus(logged_in=True, label="Cookies ready")
            if desc and "tokens" in desc.permissions:
                store = self._token_store_for_ursp()
                if store.cache_dir.is_dir():
                    for path in store.cache_dir.iterdir():
                        if not path.name.lower().endswith(".json") or path.is_symlink():
                            continue
                        if _usable_token(_read_token(store, path.name)):
                            return AuthStatus(
                                logged_in=True,
                                label="Signed in (local token)",
                                logout_available=True,
                            )
            if requires_cookie_read and not can_read_cookie and info is not None and info.count > 0:
                return AuthStatus(logged_in=False, label="Allow cookie read or Sign in")
            return AuthStatus(logged_in=False, label="Cookies needed")
        store = self._token_store_for_ursp()
        has_files = False
        if store.cache_dir.is_dir() and (
            mode not in {"hybrid", "optional"} or (desc and "tokens" in desc.permissions)
        ):
            for path in store.cache_dir.iterdir():
                if not path.name.lower().endswith(".json") or path.is_symlink():
                    continue
                has_files = True
                if _usable_token(_read_token(store, path.name)):
                    return live or AuthStatus(
                        logged_in=True,
                        label="Signed in (local token)",
                        anonymous_ok=(mode == "optional"),
                        logout_available=True,
                    )
        # Some workflows authenticate entirely on the server. Only defer to
        # that status when there is no expired or invalid local session.
        if mode in {"hybrid", "optional"} and can_use_cookie:
            info = self.ctx.cookie_info()
            if info is not None and info.count > 0:
                return AuthStatus(
                    logged_in=True,
                    label="Cookies ready",
                    anonymous_ok=(mode == "optional"),
                    logout_available=False,
                )
        if mode == "optional":
            return AuthStatus(logged_in=False, label="Anonymous", anonymous_ok=True)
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
        label = f"Remote {self.NAME} service" if self.NAME else "Remote service"
        ctx.log(f"{label} · {self.REMOTE_VERSION}")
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
                    ask_kind = str(ask_doc.get("type") or "pick").strip().lower()
                    if ask_kind == "poll":
                        env = yield from self._run_poll_ask(ctx, client, step_id, ask_doc)
                        continue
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
                    metadata = MetadataPolicy.for_service(self)
                    pb, pb_handle = _deserialize_playback(
                        pb_doc,
                        self.REMOTE_SERVICE_ID or self.ID,
                        metadata=metadata,
                        save_name_fn=self.save_name,
                    )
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
                                    v_doc,
                                    self.REMOTE_SERVICE_ID or self.ID,
                                    metadata=metadata,
                                    save_name_fn=self.save_name,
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

    @staticmethod
    def _parse_ask_lines(doc: Mapping[str, Any]) -> list[str | tuple[str, str]]:
        return [
            (str(item[0]), str(item[1]))
            if isinstance(item, (list, tuple)) and len(item) == 2
            else str(item)
            for item in (doc.get("lines") or ())
        ]

    @staticmethod
    def _parse_ask_qr(doc: Mapping[str, Any]) -> QrPresentation | None:
        raw = doc.get("qr")
        if isinstance(raw, str) and raw.strip():
            return (
                QrPresentation(image_data=raw)
                if raw.startswith("data:image/")
                else QrPresentation(payload=raw)
            )
        if isinstance(raw, Mapping) and (raw.get("payload") or raw.get("image_data")):
            return QrPresentation(
                payload=str(raw.get("payload") or ""),
                image_data=str(raw.get("image_data") or ""),
                fallback_url=str(raw.get("fallback_url") or ""),
            )
        return None

    @staticmethod
    def _bounded_poll_number(value: Any, default: float, low: float, high: float) -> float:
        """Parse untrusted URSP poll timing without aborting the flow."""
        if isinstance(value, bool):
            return default
        try:
            number = float(value) if value not in (None, "") else default
        except (TypeError, ValueError, OverflowError):
            return default
        if not math.isfinite(number):
            return default
        return max(low, min(number, high))

    def _poll_presentation_key(self, doc: Mapping[str, Any]) -> tuple[Any, ...]:
        qr = self._parse_ask_qr(doc)
        qr_key = (qr.payload, qr.image_data, qr.fallback_url) if qr is not None else None
        return (
            str(doc.get("title") or self.NAME),
            tuple(self._parse_ask_lines(doc)),
            str(doc.get("hint") or ""),
            str(doc.get("scope") or SCOPE_FLOW),
            qr_key,
        )

    def _run_poll_ask(
        self,
        ctx: FlowContext,
        client: RemoteServiceSessionClient,
        step_id: str,
        ask_doc: Mapping[str, Any],
    ) -> Iterator[Ask]:
        """Keep one Await card mounted across contiguous identical URSP poll ticks."""
        title = str(ask_doc.get("title") or self.NAME)
        scope = str(ask_doc.get("scope") or SCOPE_FLOW)
        hint = str(ask_doc.get("hint") or "")
        raw_lines = self._parse_ask_lines(ask_doc)
        qr = self._parse_ask_qr(ask_doc)
        base_interval = self._bounded_poll_number(ask_doc.get("interval_seconds"), 3.0, 0.5, 300.0)

        def _timeout(doc: Mapping[str, Any]) -> float:
            raw = doc.get("timeout_seconds")
            if raw is None:
                raw = doc.get("expires_in")
            return self._bounded_poll_number(raw, 900.0, 0.0, 1800.0)

        initial_key = self._poll_presentation_key(ask_doc)
        cur_step_id = step_id
        first = True

        def _poll_step() -> Any:
            nonlocal cur_step_id, first
            if first:
                first = False
                return None
            try:
                next_env = client.step(
                    step_id=cur_step_id, event="ask_answer", data={"value": "tick"}
                )
                while str(next_env.get("state") or "") == "effect":
                    for line in next_env.get("notices") or ():
                        ctx.log(str(line))
                    eff = next_env.get("effect") or {}
                    eff_step = str(next_env.get("step_id") or "")
                    try:
                        ev_name, ev_data = client.execute_effect(eff, log=ctx.log)
                    except Exception as exc:
                        next_env = client.step(
                            step_id=eff_step,
                            event="effect_error",
                            data={"message": str(exc)},
                        )
                    else:
                        next_env = client.step(step_id=eff_step, event=ev_name, data=ev_data)
            except Exception as exc:
                # Surface protocol/network errors out of Await rather than letting
                # run_await swallow them and keep polling a broken session.
                return ("error", exc)

            if str(next_env.get("state") or "") == "ask":
                next_ask = next_env.get("ask") or {}
                next_kind = str(next_ask.get("type") or "").strip().lower()
                if next_kind == "poll" and self._poll_presentation_key(next_ask) == initial_key:
                    for line in next_env.get("notices") or ():
                        ctx.log(str(line))
                    cur_step_id = str(next_env.get("step_id") or "")
                    # Keep the card mounted, but honor both faster and slower ticks.
                    card.interval = self._bounded_poll_number(
                        next_ask.get("interval_seconds"), card.interval, 0.5, 300.0
                    )
                    # Repeated offers for the same code must not extend its lifetime.
                    card.timeout = min(card.timeout, time.monotonic() - started + _timeout(next_ask))
                    return None
            return ("env", next_env)

        started = time.monotonic()
        card = ctx.wait_for(
            title,
            raw_lines,
            poll=_poll_step,
            interval=base_interval,
            timeout=_timeout(ask_doc),
            hint=hint,
            qr=qr,
            scope=scope,
        )
        try:
            outcome = yield card
        except Back:
            return client.step(step_id=cur_step_id, event="back", data={})

        if isinstance(outcome, tuple) and len(outcome) == 2:
            tag, payload = outcome
            if tag == "error":
                raise payload
            if tag == "env":
                return payload
        return client.step(step_id=cur_step_id, event="ask_answer", data={"value": outcome})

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

        raw_lines = self._parse_ask_lines(doc)
        if kind in {"prompt", "manual", "poll", "browser_callback"}:
            qr = self._parse_ask_qr(doc)
            if kind == "poll":
                interval = self._bounded_poll_number(doc.get("interval_seconds"), 3.0, 0.5, 300.0)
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
            from .browser_callback import BrowserCallbackSpec

            raw_cb = doc.get("callback_capture")
            if raw_cb is None and kind == "browser_callback":
                raw_cb = doc
            cb_spec = BrowserCallbackSpec.from_dict(raw_cb) if isinstance(raw_cb, Mapping) else None
            lines_out = list(raw_lines)
            if cb_spec is not None and cb_spec.authorize_url:
                has_link = any(
                    isinstance(item, tuple) and len(item) == 2 and str(item[1]) == cb_spec.authorize_url
                    for item in lines_out
                )
                if not has_link:
                    lines_out.insert(0, ("Open", cb_spec.authorize_url))
            answer = yield ctx.text(
                title,
                placeholder=str(doc.get("placeholder") or doc.get("prompt_label") or ""),
                qr=qr,
                default=str(doc.get("default") or ""),
                password=bool(doc.get("secret", cb_spec is not None)),
                lines=lines_out,
                scope=scope,
                browser_callback=cb_spec,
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
        policy = MetadataPolicy.for_service(self)
        if (policy.chapters and result.get("hls_metadata_probe") is True
                and playback.manifest_url and not playback.is_live
                and any(stream.manifest_type in {"hls", "m3u"} for stream in streams)):
            client = self._active_client
            if client:
                client._probe_scope = self._playback_handle_for(playback)
                probe = client.probe_local_hls_playlist(playback.manifest_url, playback.headers)
                if probe:
                    followup = self._delivery_hook(
                        "filter_tracks", playback,
                        {"tracks": rows, "hls_metadata_probed": True,
                         "hls_metadata_truncated": bool(probe.get("metadata_truncated")),
                         "hls_session_data": probe.get("session_data") or []}, log,
                    )
                    result = merge_filter_result(result, followup)
                else:
                    log("Optional HLS metadata unavailable; keeping the original track filter")
        policy.update(playback, result)
        apply_annotations(streams, rows, result.get("track_annotations"))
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
        inline_manifest = result.get("inline_manifest")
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
        elif isinstance(inline_manifest, str) and inline_manifest.strip():
            base_reference = (
                result.get("manifest_base_url")
                or (urls[0] if urls else None)
                or playback.manifest_base_url
                or playback.manifest_url
            )
            if not base_reference:
                raise UrspProtocolError("Renewed inline manifest needs a network base URL")
            base_url = self._media_url(base_reference)
            text = inline_manifest
            source = (
                DeliverySource.from_hls(text.rstrip() + "\n")
                if text.lstrip().startswith("#EXTM3U")
                else DeliverySource.from_dash(text)
            )
        if not urls and source is None:
            return None
        asset_id = str(result.get("asset_id") or result.get("vod_asset_id") or "")
        if isinstance(request, VodSourceExpired) and (not asset_id or asset_id != request.asset_id):
            raise UrspProtocolError("Renewal did not confirm the original asset")
        headers = result.get("headers")
        raw_keys = result.get("keys")
        keys = tuple(str(k) for k in raw_keys if k) if isinstance(raw_keys, (list, tuple)) else ()
        if client := getattr(self, "_active_client", None):
            client._clear_probe_cache()
        return PlaybackSourceRenewal(
            manifest_urls=urls, asset_id=asset_id,
            source=source, base_url=base_url,
            headers={str(k): str(v) for k, v in headers.items()} if isinstance(headers, Mapping) else None,
            keys=keys,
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
        hls_inputs: set[str] = set()
        for stream in (selected_streams or ()):
            segments = getattr(stream, "segments", None) or ()
            seg_uris: list[str] = []
            hls_keys: list[dict[str, str]] = []
            seen_hls_keys: set[tuple[str, str, str]] = set()
            truncated = False
            init_url = ""
            init_byte_range: list[int] | None = None
            for seg in segments:
                if getattr(seg, "index", None) == -1 and not init_url:
                    init_url = str(getattr(seg, "url", "") or "").strip()
                    br = getattr(seg, "byte_range", None)
                    if isinstance(br, tuple) and len(br) == 2:
                        init_byte_range = [int(br[0]), int(br[1])]
                ku = str(getattr(seg, "key_uri", None) or "").strip()
                if ku:
                    sm = str(getattr(seg, "encryption_scheme", None) or "").strip().upper()
                    sk = str(getattr(seg, "key_id", None) or "").strip()
                    if (ku, sm, sk) not in seen_hls_keys:
                        if len(hls_keys) >= 256:
                            truncated = True
                            break
                        if ku not in seg_uris:
                            seg_uris.append(ku)
                        seen_hls_keys.add((ku, sm, sk))
                        hls_keys.append({"uri": ku, "method": sm, "key_id": sk})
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
                str(getattr(stream, "manifest_type", "") or "").strip().lower() in {"hls", "m3u"}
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
                        truncated = bool(pl_probe.get("truncated"))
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
                "track_id": str(getattr(stream, "remote_track_id", "") or getattr(stream, "id", "") or f"track-{len(serialized_tracks)}"),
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
                "resolution": str(getattr(stream, "resolution", "") or ""),
                "allowed_cpc": str(extra_map.get("allowed_cpc") or ""),
                "hdcp_level": str(extra_map.get("hdcp_level") or ""),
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
            if is_hls_media:
                hls_inputs.add(track_doc["track_id"])
                if truncated:
                    track_doc["hls_probe_status"] = "truncated"
                    track_doc["truncated"] = True
            serialized_tracks.append(track_doc)
        mp4_meta_values: dict[str, dict[str, str]] = {}
        wanted_mp4_keys = list(
            (playback.drm.context.get("mp4_meta_keys") or ()) if playback.drm else ()
        )[:8]
        if wanted_mp4_keys:
            from ..downloader.mp4_sample_ecb import Mp4SampleEcbError, probe_remote_mp4_meta

            candidate_urls: list[tuple[str, dict[str, str]]] = []
            seen_mp4_urls: set[str] = set()
            for stream in (selected_streams or ()):
                extra_map = getattr(stream, "extra", None) or {}
                src_url = str(getattr(stream, "url", "") or "").strip()
                if not src_url.lower().startswith(("http://", "https://")):
                    continue
                if src_url in seen_mp4_urls:
                    continue
                seen_mp4_urls.add(src_url)
                merged_hdrs = _resource_headers(probe_origin, src_url, playback.headers)
                src_hdrs = extra_map.get("_unidl_source_headers")
                if isinstance(src_hdrs, Mapping):
                    merged_hdrs = {
                        **merged_hdrs,
                        **{str(k): str(v) for k, v in src_hdrs.items() if str(k).strip()},
                    }
                candidate_urls.append((src_url, merged_hdrs))
                if len(candidate_urls) >= 8:
                    break
            if not candidate_urls and playback.manifest_url.lower().startswith(("http://", "https://")):
                candidate_urls.append(
                    (
                        playback.manifest_url,
                        _resource_headers(probe_origin, playback.manifest_url, playback.headers),
                    )
                )
            for target_url, target_headers in candidate_urls:
                try:
                    safe_url = client._provider_url(target_url)
                    probed = probe_remote_mp4_meta(
                        safe_url,
                        target_headers,
                        wanted_mp4_keys,
                        proxy=self.ctx.proxy,
                    )
                    if probed:
                        mp4_meta_values[target_url] = probed
                except (Mp4SampleEcbError, UrspSandboxError) as exc:
                    log(f"MP4 metadata probe skipped for {target_url}: {exc}")

        prepare_payload = {
            "playback_handle": self._playback_handle_for(playback),
            "system": playback.drm.system if playback.drm else self.drm_system(),
            "selected_only": selected_only,
            "license_track_kids": list(
                (playback.drm.context.get("license_track_kids") or ()) if playback.drm else ()
            ),
            "hls_session_fairplay_keys": session_fairplay_keys,
            "mp4_meta_values": mp4_meta_values,
            "tracks": serialized_tracks,
        }
        res = client.run_hook_to_completion(hook="prepare_drm", payload=prepare_payload, log=log)
        probe_ids = res.get("hls_probe_track_ids")
        if probe_ids is not None:
            if not isinstance(probe_ids, list) or len(probe_ids) > 1024:
                raise UrspProtocolError("Invalid HLS DRM probe selection")
            by_id = {row["track_id"]: row for row in serialized_tracks}
            wanted = list(dict.fromkeys(str(tid) for tid in probe_ids))
            if len(by_id) != len(serialized_tracks):
                raise UrspProtocolError("Ambiguous HLS probe track ID")
            if any(tid not in by_id for tid in wanted):
                raise UrspProtocolError("HLS DRM probe requested an unknown track")
            if any(by_id[tid]["media_type"].lower() not in {"audio", "video"} for tid in wanted):
                raise UrspProtocolError("HLS DRM probe requires audio or video")
            # Only probe service-selected input tracks. The service never gets a manifest body.
            completed = []
            for tid in wanted:
                row = by_id[tid]
                row["hls_probed"] = False
                target = row["playlist_url"] or row["url"]
                if tid not in hls_inputs or not target:
                    row["hls_probe_status"] = "unsupported"
                    continue
                probe = client.probe_local_hls_playlist(
                    target, _resource_headers(probe_origin, target, playback.headers),
                )
                if not probe or probe.get("truncated"):
                    row["hls_probe_status"] = "truncated" if probe else "failed"
                    continue
                row.update({k: v for k, v in probe.items() if k not in {"session_data", "metadata_truncated"}})
                row["hls_probed"] = True
                row["hls_probe_status"] = "ok"
                completed.append(tid)
            prepare_payload["hls_probed_track_ids"] = completed
            res = client.run_hook_to_completion(hook="prepare_drm", payload=prepare_payload, log=log)
            if res.get("hls_probe_track_ids") is not None:
                raise UrspProtocolError("HLS DRM probe requested more than one round")
        drm_patch = res.get("drm")
        if not isinstance(drm_patch, Mapping) and any(
            k in res for k in ("materials", "material", "keys", "clear", "pssh", "wrm_header", "wrm_headers")
        ):
            drm_patch = res
        if isinstance(drm_patch, Mapping) and playback.drm is not None:
            if drm_patch.get("init_data_complete") is True and any(
                row.get("hls_probe_status") in {"unsupported", "failed", "truncated"} for row in serialized_tracks
            ):
                raise UrspProtocolError("Incomplete HLS probe cannot be marked complete")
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
                service_certificate=drm.service_certificate,
                playready_custom_data=drm.playready_custom_data,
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
        drm.context["_remote_license_requested"] = True
        res = client.run_hook_to_completion(
            hook="license",
            payload={
                "playback_handle": self._playback_handle_for(None, drm),
                "license_handle": str(drm.context.get("ursp_license_handle") or ""),
                "system": drm.system or "widevine",
                "challenge_b64": base64.b64encode(challenge).decode("ascii"),
                "pssh": drm.pssh or "",
                "wrm_header": drm.wrm_header or "",
            },
        )
        if res.get("fatal_error"):
            from .drm import FatalLicenseError

            raise FatalLicenseError(str(res["fatal_error"]))
        lic_b64 = str(res.get("license_b64") or "")
        if not lic_b64:
            raise CdmError("Remote service license hook returned empty license")
        return base64.b64decode(lic_b64)

    def get_license_soap(self, challenge: str, drm: DrmInfo) -> str:
        client = self._active_client
        if client is None or not client.session_id:
            raise CdmError("Remote service session is not active for PlayReady license exchange")
        drm.context["_remote_license_requested"] = True
        res = client.run_hook_to_completion(
            hook="license",
            payload={
                "playback_handle": self._playback_handle_for(None, drm),
                "license_handle": str(drm.context.get("ursp_license_handle") or ""),
                "system": "playready",
                "challenge_soap": challenge,
                "pssh": drm.pssh or "",
                "wrm_header": drm.wrm_header or "",
            },
        )
        if res.get("fatal_error"):
            from .drm import FatalLicenseError

            raise FatalLicenseError(str(res["fatal_error"]))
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

    def release_playback_after_license(self, playback: Playback, log: Callable[[str], None]) -> None:
        client = self._active_client
        desc = self.REMOTE_DESCRIPTOR
        if (
            client is None
            or not client.session_id
            or desc is None
            or "release" not in desc.hooks
            or playback.from_export
        ):
            return
        targets = [playback, *self._playback_variants.get(id(playback), ())]
        handles: list[str] = []
        for target in targets:
            drm = getattr(target, "drm", None)
            if (
                drm is not None
                and drm.context.pop("_remote_license_requested", False)
                and drm.context.get("release_after_license")
            ):
                handle = self._playback_handle_for(target)
                if handle:
                    handles.append(handle)
        if not handles:
            return
        for handle in dict.fromkeys(handles):
            try:
                client.run_hook_to_completion(
                    hook="release",
                    payload={"playback_handle": handle, "phase": "after_license"},
                    log=log,
                )
            except Exception:
                LOG.debug("Remote post-license playback release failed")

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
    has_cookie_perm = any(
        p in descriptor.permissions for p in ("cookies", "read_cookies")
    )
    uses_cookies = descriptor.auth_mode == "cookies" or (
        descriptor.auth_mode in {"optional", "hybrid"} and has_cookie_perm
    )
    cookie_enabled = uses_cookies or has_cookie_perm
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
        if cookie_enabled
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
