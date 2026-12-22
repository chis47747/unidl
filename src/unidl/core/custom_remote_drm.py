"""Open Custom Remote DRM (URDP v1) client and standard local media decryptors.

Keeps proprietary DRM protocol implementations (such as FairPlay SPC/CKC or
future Nagra PRM) strictly on remote servers (official Remote UniDL Cloud or
self-hosted URDP v1 servers), while executing standard ISO/HLS media decryption
(``cbcs``, ``SAMPLE-AES``, whole-sample ``AES-128-CBC``) locally in memory with
zero local DRM certificate or protocol caches.
"""

from __future__ import annotations

import base64
import hashlib
import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlparse

import requests

from .cdm import CdmError
from .cloud_connect import CloudConnectError, normalize_cloud_server_url
from .network import NetworkSession, request_with_aia_fallback

URDP_PROTOCOL = "urdp/1"
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")


class CustomRemoteDrmError(CdmError):
    """Raised when a URDP v1 Custom Remote DRM server request fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "drm_error",
        status_code: int = 0,
        ref: str = "",
    ):
        clean_ref = str(ref or "").strip()
        full_msg = (
            f"{message} (ref: {clean_ref})"
            if clean_ref and clean_ref not in str(message or "")
            else message
        )
        super().__init__(full_msg)
        self.code = code
        self.status_code = int(status_code)
        self.ref = clean_ref


@dataclass(frozen=True, slots=True)
class CustomRemoteDrmSpec:
    """Configuration for one official or third-party URDP v1 Custom Remote DRM server."""

    id: str
    name: str
    endpoint: str
    token: str = field(default="", repr=False)
    systems: tuple[str, ...] = ()
    enabled: bool = True
    allow_http: bool = False
    timeout: float = 25.0
    is_official: bool = False

    @property
    def base_url(self) -> str:
        return self.endpoint.rstrip("/")

    def supports_system(self, system: str) -> bool:
        clean = str(system or "").strip().lower()
        if not clean:
            return False
        if not self.systems:
            return True
        return clean in self.systems or "*" in self.systems


@dataclass(frozen=True, slots=True)
class CustomDrmSystemInfo:
    """Public capability descriptor returned by ``GET /v1/drm/systems``."""

    system: str
    display_name: str
    mode: str = "key_material"
    enabled: bool = True
    available: bool = True
    supported_ciphers: tuple[str, ...] = ()
    via_remote_service: bool = True
    direct_api: bool = False
    policy: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CustomDrmSystemInfo:
        system = str(raw.get("system") or "").strip().lower()
        return cls(
            system=system,
            display_name=str(raw.get("display_name") or system.upper()).strip(),
            mode=str(raw.get("mode") or "key_material").strip().lower(),
            enabled=bool(raw.get("enabled", True)),
            available=bool(raw.get("available", True)),
            supported_ciphers=tuple(
                str(c).strip().lower()
                for c in (raw.get("supported_ciphers") or ())
                if str(c).strip()
            ),
            via_remote_service=bool(raw.get("via_remote_service", True)),
            direct_api=bool(raw.get("direct_api", False)),
            policy=dict(raw.get("policy") or {}) if isinstance(raw.get("policy"), Mapping) else {},
        )


def clean_hex32(value: object) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    cleaned = text.replace("-", "")
    return cleaned if _HEX32_RE.fullmatch(cleaned) else ""


def extract_key_uri_kid(uri: str) -> str:
    """Extract a 32-hex KID from standard HLS key URI patterns when available."""
    raw = str(uri or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme.lower() == "skd" and parsed.netloc.lower() == "itunes.apple.com":
        match = re.fullmatch(r"/p([0-9]{1,20})/c([0-9]+)", parsed.path)
        if match and int(match[1]) < 1 << 64:
            slot = f"c{match[2]}".encode("ascii")
            return (int(match[1]).to_bytes(8, "big") + slot.ljust(8, b" ")[:8]).hex()
    for name, value in parse_qsl(parsed.query, keep_blank_values=True):
        if name.lower() in {"keyid", "kid"}:
            if kid := clean_hex32(value):
                return kid
    for candidate in (parsed.netloc, *(seg for seg in parsed.path.split("/") if seg)):
        if kid := clean_hex32(candidate):
            return kid
    return ""


def normalize_custom_drm_url(raw: str, *, allow_http: bool = False) -> str:
    """Normalize a URDP v1 endpoint URL, stripping trailing ``/v1/drm`` or ``/systems``."""
    text = str(raw or "").strip().rstrip("/")
    for suffix in ("/v1/drm/systems", "/v1/drm", "/systems"):
        if text.lower().endswith(suffix):
            text = text[: -len(suffix)].rstrip("/")
    try:
        return normalize_cloud_server_url(text, require_https=not allow_http)
    except CloudConnectError as exc:
        raise CustomRemoteDrmError(str(exc), code="invalid_endpoint") from exc


def parse_custom_drm_entry(entry: Mapping[str, Any], *, index: int = 0) -> CustomRemoteDrmSpec | None:
    """Normalize one user-configured ``custom_drm_servers`` YAML entry."""
    if not isinstance(entry, Mapping):
        return None
    raw_url = str(entry.get("endpoint") or entry.get("url") or entry.get("host") or "").strip()
    if not raw_url:
        return None
    allow_http = bool(entry.get("allow_http", False))
    try:
        endpoint = normalize_custom_drm_url(raw_url, allow_http=allow_http)
    except CustomRemoteDrmError:
        return None
    name = str(entry.get("name") or urlparse(endpoint).netloc or f"Custom DRM {index + 1}").strip()
    raw_id = str(entry.get("id") or "").strip().lower()
    if not raw_id:
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or f"drm_{index + 1}"
        raw_id = f"custom_{slug}"
    raw_systems = entry.get("systems")
    if isinstance(raw_systems, str):
        systems = tuple(
            s.strip().lower() for s in re.split(r"[,\s]+", raw_systems) if s.strip()
        )
    elif isinstance(raw_systems, (list, tuple, set)):
        systems = tuple(str(s).strip().lower() for s in raw_systems if str(s).strip())
    else:
        systems = ()
    try:
        timeout = max(3.0, min(120.0, float(entry.get("timeout") or 25.0)))
    except (TypeError, ValueError):
        timeout = 25.0
    return CustomRemoteDrmSpec(
        id=raw_id,
        name=name,
        endpoint=endpoint,
        token=str(entry.get("token") or entry.get("api_key") or entry.get("secret") or "").strip(),
        systems=systems,
        enabled=bool(entry.get("enabled", True)),
        allow_http=allow_http,
        timeout=timeout,
        is_official=bool(entry.get("is_official", False)),
    )


def configured_custom_drm_servers(config: Any) -> list[CustomRemoteDrmSpec]:
    """Return official Remote UniDL Custom DRM (if active) + user-defined URDP v1 servers."""
    from .remote_unidl import build_runtime_custom_drm_server

    out: list[CustomRemoteDrmSpec] = []
    if config is None:
        return out
    official_raw = build_runtime_custom_drm_server(config.remote_unidl_config())
    if official_raw is not None:
        spec = parse_custom_drm_entry(official_raw, index=0)
        if spec is not None and spec.enabled:
            out.append(spec)
    raw_list = getattr(config, "custom_drm_servers", lambda: [])()
    for idx, entry in enumerate(raw_list or (), start=1):
        spec = parse_custom_drm_entry(entry, index=idx)
        if spec is not None and spec.enabled:
            out.append(spec)
    return out


def resolve_custom_drm_server(
    config: Any,
    system: str,
    *,
    preferred: str = "",
) -> CustomRemoteDrmSpec | None:
    """Resolve the active Custom Remote DRM server for *system*."""
    clean_sys = str(system or "").strip().lower()
    pref = str(preferred or "").strip().lower()
    servers = configured_custom_drm_servers(config)
    if pref and pref not in {"auto", "default"}:
        for srv in servers:
            if pref in {srv.id.lower(), srv.name.lower()} and srv.supports_system(clean_sys):
                return srv
        # Honor explicit preference even if system list wasn't pre-populated
        for srv in servers:
            if pref in {srv.id.lower(), srv.name.lower()}:
                return srv
        return None
    for srv in servers:
        if srv.supports_system(clean_sys):
            return srv
    return None


class CustomRemoteDrmClient:
    """Secure HTTP client implementing the open ``URDP v1`` Custom Remote DRM protocol."""

    def __init__(self, spec: CustomRemoteDrmSpec):
        parsed = urlparse(spec.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise CustomRemoteDrmError(
                f"Custom Remote DRM server '{spec.name}' has invalid endpoint URL",
                code="invalid_endpoint",
            )
        if parsed.scheme != "https" and (spec.is_official or not spec.allow_http):
            raise CustomRemoteDrmError(
                f"Custom Remote DRM server '{spec.name}' requires HTTPS",
                code="https_required",
            )
        self.spec = spec
        self._session = NetworkSession()
        self._session.trust_env = False
        self._active_sessions: dict[str, str] = {}  # session_id -> system

    def _headers(self, service_tag: str = "") -> dict[str, str]:
        hdrs = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "unidl-urdp/1",
        }
        if self.spec.token:
            hdrs["Authorization"] = f"Bearer {self.spec.token}"
        if service_tag:
            hdrs["X-UniDL-Service"] = service_tag
        return hdrs

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        service_tag: str = "",
    ) -> dict[str, Any]:
        url = f"{self.spec.base_url}{path}"
        try:
            resp = request_with_aia_fallback(
                self._session,
                method,
                url,
                retry_delays=(0.2, 0.5),
                pre_response_only=(method.upper() not in {"GET", "HEAD"}),
                json=payload,
                headers=self._headers(service_tag),
                timeout=self.spec.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise CustomRemoteDrmError(
                f"Custom Remote DRM server '{self.spec.name}' unreachable: {exc}",
                code="unreachable",
            ) from exc
        if 300 <= resp.status_code < 400:
            raise CustomRemoteDrmError(
                f"Custom Remote DRM server '{self.spec.name}' returned redirect ({resp.status_code}); refused",
                code="redirect_refused",
                status_code=resp.status_code,
            )
        resp_headers = getattr(resp, "headers", None) or {}
        hdr_ref = str(resp_headers.get("X-UniDL-Ref") or resp_headers.get("x-unidl-ref") or "").strip()
        try:
            data = resp.json()
        except ValueError as exc:
            raise CustomRemoteDrmError(
                f"Custom Remote DRM server '{self.spec.name}' returned non-JSON ({resp.status_code})",
                code="invalid_response",
                status_code=resp.status_code,
                ref=hdr_ref,
            ) from exc
        if resp.status_code >= 400:
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                code = str(err.get("code") or "drm_error")
                msg = str(err.get("message") or f"HTTP {resp.status_code}")
                ref = str(err.get("ref") or data.get("ref") or hdr_ref).strip()
            else:
                code = "drm_error"
                msg = str(
                    (data.get("detail") or data.get("message")) if isinstance(data, dict) else data
                ) or f"HTTP {resp.status_code}"
                ref = str((data.get("ref") if isinstance(data, dict) else "") or hdr_ref).strip()
            raise CustomRemoteDrmError(msg, code=code, status_code=resp.status_code, ref=ref)
        return data if isinstance(data, dict) else {}

    def list_systems(self) -> list[CustomDrmSystemInfo]:
        data = self._request("GET", "/v1/drm/systems")
        raw_items = data.get("systems")
        if not isinstance(raw_items, list):
            return []
        return [
            CustomDrmSystemInfo.from_dict(item)
            for item in raw_items
            if isinstance(item, Mapping) and str(item.get("system") or "").strip()
        ]

    def open_session(self, system: str, *, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        clean = system.strip().lower()
        data = self._request(
            "POST",
            f"/v1/drm/{clean}/sessions",
            payload={"params": dict(params or {})},
        )
        sid = str(data.get("session_id") or "").strip()
        if sid:
            self._active_sessions[sid] = clean
        return data

    def create_challenge(
        self,
        system: str,
        session_id: str,
        *,
        service: str = "generic",
        check_vault: bool = True,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean = system.strip().lower()
        return self._request(
            "POST",
            f"/v1/drm/{clean}/sessions/{session_id}/challenge",
            payload={
                "service": service or "generic",
                "check_vault": bool(check_vault),
                "params": dict(params or {}),
            },
            service_tag=service,
        )

    def parse_response(
        self,
        system: str,
        session_id: str,
        *,
        service: str = "generic",
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean = system.strip().lower()
        data = self._request(
            "POST",
            f"/v1/drm/{clean}/sessions/{session_id}/parse",
            payload={
                "service": service or "generic",
                "params": dict(params or {}),
            },
            service_tag=service,
        )
        mat = data.get("material")
        return dict(mat) if isinstance(mat, Mapping) else dict(data)

    def decrypt_chunk(
        self,
        system: str,
        session_id: str,
        *,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean = system.strip().lower()
        return self._request(
            "POST",
            f"/v1/drm/{clean}/sessions/{session_id}/decrypt",
            payload={"params": dict(params or {})},
        )

    def close_session(self, system: str, session_id: str) -> bool:
        clean = system.strip().lower()
        self._active_sessions.pop(session_id, None)
        try:
            data = self._request("DELETE", f"/v1/drm/{clean}/sessions/{session_id}")
            return bool(data.get("closed", True))
        except CustomRemoteDrmError:
            return False

    def execute_drm_op(self, effect: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        """Execute a URSP v1 ``drm_op`` effect against this URDP v1 server."""
        system = str(effect.get("system") or "").strip().lower()
        op = str(effect.get("op") or "").strip().lower()
        service = str(effect.get("service") or "generic").strip().lower() or "generic"
        params = dict(effect.get("params") or {}) if isinstance(effect.get("params"), Mapping) else {}
        session_ref = str(effect.get("session_ref") or params.get("session_id") or "").strip()

        if op == "vault_lookup":
            # Optional remote vault lookup if server exposes /vault/drm/lookup
            try:
                res = self._request(
                    "POST",
                    "/vault/drm/lookup",
                    payload={
                        "service": service,
                        "kid": str(effect.get("kid") or params.get("kid") or ""),
                        "key_uri": str(effect.get("key_uri") or params.get("key_uri") or ""),
                    },
                    service_tag=service,
                )
                if res.get("hit") and res.get("content_key"):
                    raw_scheme = str(res.get("drm_scheme") or "").lower()
                    cipher = str(effect.get("cipher") or params.get("cipher") or "").lower()
                    if not cipher:
                        cipher = raw_scheme.split(":", 1)[1] if ":" in raw_scheme else (
                            "sample_cbc_whole" if res.get("key_iv") else "cbcs"
                        )
                    kid = str(res.get("kid") or "")
                    key = str(res.get("content_key") or "")
                    return "drm_result", {
                        "hit": True,
                        "material": {
                            "system": system,
                            "mode": "key_material",
                            "cipher": cipher,
                            "kid": kid,
                            "content_key": key,
                            "iv": str(res.get("key_iv") or ""),
                            "key_uri": str(effect.get("key_uri") or ""),
                            "keys": [f"{kid}:{key}"] if kid and key else [],
                            "from_remote_vault": True,
                            "policy": {
                                "allow_local_vault": False,
                                "allow_remote_vault": True,
                                "allow_export": True,
                                "display_keys": True,
                            },
                        },
                    }
            except CustomRemoteDrmError:
                pass
            return "drm_result", {"hit": False}

        if op == "open_session":
            res = self.open_session(system, params=params)
            return "drm_result", {
                "session_ref": str(res.get("session_id") or ""),
                "system": system,
                "mode": str(res.get("mode") or "key_material"),
            }
        if op == "challenge":
            res = self.create_challenge(
                system,
                session_ref,
                service=service,
                check_vault=bool(effect.get("check_vault", False)),
                params=params,
            )
            return "drm_result", res
        if op == "parse":
            mat = self.parse_response(system, session_ref, service=service, params=params)
            return "drm_result", {"material": mat}
        if op == "decrypt":
            res = self.decrypt_chunk(system, session_ref, params=params)
            return "drm_result", res
        if op == "close_session":
            closed = self.close_session(system, session_ref) if session_ref else True
            return "drm_result", {"closed": closed}
        raise CustomRemoteDrmError(f"Unsupported drm_op '{op}'", code="invalid_op")

    def close(self) -> None:
        for sid, system in list(self._active_sessions.items()):
            self.close_session(system, sid)
        self._active_sessions.clear()
        self._session.close()


# ------------------------------------------------------------------- generic standard decryptors


def normalize_custom_drm_materials(
    materials: Iterable[Mapping[str, Any]],
) -> tuple[dict[str, Any], ...]:
    """Validate and normalize serialized Custom Remote DRM material records (portable for Export)."""
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str, str]] = set()
    for raw in materials:
        if not isinstance(raw, Mapping):
            continue
        system = str(raw.get("system") or "custom").strip().lower()
        mode = str(raw.get("mode") or "key_material").strip().lower()
        cipher = str(raw.get("cipher") or "cbcs").strip().lower()
        key_hex = clean_hex32(raw.get("content_key") or raw.get("key"))
        iv_hex = clean_hex32(raw.get("iv") or raw.get("key_iv"))
        uri = str(raw.get("key_uri") or raw.get("uri") or "").strip()
        kid_hex = clean_hex32(raw.get("kid")) or extract_key_uri_kid(uri)
        if not kid_hex and uri:
            kid_hex = hashlib.sha256(f"fp_uri:{uri}".encode()).hexdigest()[:32]
        if mode == "key_material" and not key_hex:
            continue
        identity = (system, cipher, uri, kid_hex, key_hex)
        if identity in seen:
            continue
        seen.add(identity)
        row: dict[str, Any] = {
            "system": system,
            "mode": mode,
            "cipher": cipher,
            "content_key": key_hex,
        }
        if kid_hex:
            row["kid"] = kid_hex
        if iv_hex:
            row["iv"] = iv_hex
        if uri:
            row["key_uri"] = uri
        policy = raw.get("policy")
        if isinstance(policy, Mapping):
            row["policy"] = dict(policy)
        normalized.append(row)
    return tuple(normalized)


class StandardSampleMaterialDecryptor:
    """In-memory standard AES-128-CBC / SAMPLE-AES key+IV provider (zero proprietary DRM logic)."""

    defer_to_sample_postprocess = True

    def __init__(
        self,
        materials: Iterable[Mapping[str, Any]],
        *,
        sample_postprocess_mode: str = "",
        system_label: str = "Custom Remote DRM",
    ) -> None:
        self._lock = threading.RLock()
        self._records = normalize_custom_drm_materials(materials)
        self.sample_postprocess_mode = sample_postprocess_mode
        self._label = system_label
        self._by_uri: dict[str, tuple[bytes, bytes]] = {}
        self._by_kid: dict[str, tuple[bytes, bytes]] = {}
        self._display: list[str] = []
        for row in self._records:
            key_hex = row.get("content_key") or ""
            iv_hex = row.get("iv") or ("0" * 32)
            if not key_hex:
                continue
            pair = (bytes.fromhex(key_hex), bytes.fromhex(iv_hex))
            if uri := row.get("key_uri"):
                self._by_uri.setdefault(uri, pair)
            if kid := row.get("kid"):
                self._by_kid.setdefault(kid, pair)
                self._display.append(f"{kid}:{key_hex}")
            else:
                self._display.append(key_hex)
        self._display = list(dict.fromkeys(self._display))
        self._closed = False

    @property
    def records(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(r) for r in self._records)

    def export_custom_drm_materials(self) -> tuple[dict[str, Any], ...]:
        return self.records

    def display_keys(self) -> list[str]:
        return list(self._display)

    def mp4_sample_ecb_key(self, stream: Any) -> bytes | None:
        """Resolve a 16-byte AES-128-ECB key for a direct/muxed MP4 stream."""
        with self._lock:
            if self._closed:
                raise CdmError(f"{self._label} decryptor is closed")
            candidates: list[str] = []
            for attr in ("url", "original_url"):
                val = str(getattr(stream, attr, "") or "").strip()
                if val:
                    candidates.append(val)
            extra = getattr(stream, "extra", None)
            if isinstance(extra, Mapping):
                src = extra.get("_unidl_muxed_source")
                if isinstance(src, Mapping):
                    for k in ("url", "original_url"):
                        val = str(src.get(k) or "").strip()
                        if val:
                            candidates.append(val)
            for seg in getattr(stream, "segments", None) or ():
                for attr in ("key_uri", "url"):
                    val = str(getattr(seg, attr, "") or "").strip()
                    if val:
                        candidates.append(val)
            for uri in candidates:
                if uri in self._by_uri:
                    return self._by_uri[uri][0]
            stream_kid = clean_hex32(getattr(stream, "key_id", None))
            if stream_kid and stream_kid in self._by_kid:
                return self._by_kid[stream_kid][0]
            if len(self._by_uri) == 1:
                return next(iter(self._by_uri.values()))[0]
            if len(self._by_kid) == 1:
                return next(iter(self._by_kid.values()))[0]
            return None

    def handles_stream(self, stream: Any, keys: Iterable[Any] = ()) -> bool:
        """Return True when *stream* should be decrypted via per-segment standard material postprocessing."""
        if self.sample_postprocess_mode == "mp4_sample_ecb":
            return self.mp4_sample_ecb_key(stream) is not None
        if self.sample_postprocess_mode not in {"sample_cbc_whole", "sample_material"}:
            return False
        for seg in getattr(stream, "segments", None) or ():
            uri = str(getattr(seg, "key_uri", "") or "").strip()
            if uri and uri in self._by_uri:
                return True
            kid = clean_hex32(getattr(seg, "key_id", None)) or extract_key_uri_kid(uri)
            if kid and kid in self._by_kid:
                return True
        stream_kid = clean_hex32(getattr(stream, "key_id", None))
        if stream_kid and stream_kid in self._by_kid:
            return True
        if not list(keys):
            return True
        return getattr(stream, "media_type", "") == "audio" and bool(self._by_uri or self._by_kid)

    def sample_aes_material(self, segment: Any) -> tuple[bytes, bytes]:
        """Resolve ``(16-byte key, 16-byte iv)`` for an HLS SAMPLE-AES or whole-sample fMP4 segment."""
        with self._lock:
            if self._closed:
                raise CdmError(f"{self._label} decryptor is closed")
            uri = str(getattr(segment, "key_uri", "") or "").strip()
            kid = clean_hex32(getattr(segment, "key_id", None)) or extract_key_uri_kid(uri)
            if not kid and uri:
                kid = hashlib.sha256(f"fp_uri:{uri}".encode()).hexdigest()[:32]
            material = self._by_uri.get(uri) or (self._by_kid.get(kid) if kid else None)
            if material is None:
                if len(self._by_uri) == 1:
                    material = next(iter(self._by_uri.values()))
                elif len(self._by_kid) == 1:
                    material = next(iter(self._by_kid.values()))
            if material is None:
                raise CdmError(f"{self._label}: segment has no authorized key/IV material")
            explicit_iv = getattr(segment, "key_iv", None)
            iv = material[1] if explicit_iv is None else bytes(explicit_iv)
            if len(iv) != 16:
                raise CdmError(f"{self._label}: segment requires a 16-byte CBC IV")
            return material[0], iv

    def decrypt(self, sample: bytes, segment: Any = None) -> bytes:
        del sample, segment
        if self._closed:
            raise CdmError(f"{self._label} decryptor is closed")
        raise CdmError(f"{self._label} uses segment/sample postprocessing")

    def close(self) -> None:
        with self._lock:
            self._by_uri.clear()
            self._by_kid.clear()
            self._records = ()
            self._closed = True


class RemoteChunkDecryptor:
    """Streaming/chunk decryptor delegating non-standard cipher decryption to a URDP v1 server."""

    hls_method = "CUSTOM_REMOTE_DRM"

    def __init__(self, client: CustomRemoteDrmClient, system: str, session_id: str) -> None:
        self._client = client
        self._system = system.strip().lower()
        self._session_id = session_id
        self._closed = False

    def decrypt(self, data: bytes, segment: Any = None) -> bytes:
        if self._closed:
            raise CdmError("Remote chunk decryptor is closed")
        params: dict[str, Any] = {
            "data_b64": base64.b64encode(bytes(data)).decode("ascii"),
            "key_uri": str(getattr(segment, "key_uri", "") or ""),
            "key_id": str(getattr(segment, "key_id", "") or ""),
            "index": getattr(segment, "index", None),
        }
        iv = getattr(segment, "key_iv", None)
        if isinstance(iv, (bytes, bytearray)) and iv:
            params["iv_hex"] = bytes(iv).hex()
        res = self._client.decrypt_chunk(self._system, self._session_id, params=params)
        out_b64 = str(res.get("data_b64") or "")
        if not out_b64:
            raise CdmError("Custom Remote DRM server returned empty decrypted chunk")
        return base64.b64decode(out_b64)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._client.close_session(self._system, self._session_id)


def build_decryptor_from_materials(
    materials: Iterable[Mapping[str, Any]],
    *,
    system_label: str = "Custom Remote DRM",
) -> tuple[list[str], StandardSampleMaterialDecryptor | None, list[str], bool]:
    """Build standard ``keys``, optional local ``hls_decryptor``, ``display_keys``, and ``allow_local_vault``.

    - ``cbcs`` materials emit standard ``KID:KEY`` strings handled natively by Python/Rust CBCS.
    - ``sample_cbc_whole`` and ``sample_aes`` materials attach ``StandardSampleMaterialDecryptor``
      (pure in-memory standard AES-128-CBC / SAMPLE-AES) and populate ``display_keys`` so
      ``KID:KEY`` still logs cleanly like Widevine/PlayReady.
    """
    normalized = normalize_custom_drm_materials(materials)
    if not normalized:
        return [], None, [], False

    cbcs_keys: list[str] = []
    display_keys: list[str] = []
    sample_rows: list[dict[str, Any]] = []
    has_sample_cbc_whole = False
    has_mp4_sample_ecb = False
    has_uri_keyed_cbcs = False
    allow_local_vault = False

    for row in normalized:
        policy = row.get("policy")
        if isinstance(policy, Mapping) and policy.get("allow_local_vault") is True:
            allow_local_vault = True
        kid = str(row.get("kid") or "")
        key = str(row.get("content_key") or "")
        pair = f"{kid}:{key}" if (kid and key) else ""
        if pair:
            display_keys.append(pair)
        cipher = str(row.get("cipher") or "cbcs").lower()
        if cipher in {"cbcs", "cbcs_no_senc", "cenc", "cbc1", "cens"}:
            if pair:
                cbcs_keys.append(pair)
            if row.get("key_uri"):
                sample_rows.append(row)
                has_uri_keyed_cbcs = True
        else:
            sample_rows.append(row)
            if cipher == "sample_cbc_whole":
                has_sample_cbc_whole = True
            elif cipher == "mp4_sample_ecb":
                has_mp4_sample_ecb = True

    cbcs_keys = list(dict.fromkeys(cbcs_keys))
    display_keys = list(dict.fromkeys(display_keys))

    decryptor: StandardSampleMaterialDecryptor | None = None
    if sample_rows:
        if has_mp4_sample_ecb:
            mode = "mp4_sample_ecb"
        elif has_sample_cbc_whole:
            mode = "sample_cbc_whole"
        elif has_uri_keyed_cbcs:
            mode = "sample_material"
        else:
            mode = "sample_aes"
        decryptor = StandardSampleMaterialDecryptor(
            sample_rows,
            sample_postprocess_mode=mode,
            system_label=system_label,
        )
    return cbcs_keys, decryptor, display_keys, allow_local_vault


def prepare_custom_drm_playback(
    playback: Any,
    service: Any,
    tracks: Any = None,
    log: Callable[[str], None] = lambda message: None,
) -> list[str]:
    """Generic ``prepare_playback`` hook for Custom Remote DRM systems (e.g. FairPlay, Nagra).

    Works seamlessly for:
    1. Imported portable Export files carrying ``drm.custom_drm_materials`` (zero network calls).
    2. URSP v1 Remote Services whose cloud ``prepare_drm`` hook resolves keys via cloud DRM.
    3. Local/custom services implementing ``prepare_drm`` backed by a configured URDP v1 server.
    """
    drm = getattr(playback, "drm", None)
    if drm is None:
        raise CdmError("Custom Remote DRM preparation requires a DRM playback context")
    system_id = str(drm.system or "").strip().lower() or "custom"
    from_export = bool(getattr(playback, "from_export", False))

    # 1. Restore from portable Export materials without any server call
    existing_materials = tuple(getattr(drm, "custom_drm_materials", ()) or ())
    if existing_materials and not playback.keys and drm.hls_decryptor is None:
        cbcs_keys, decryptor, disp_keys, allow_local = build_decryptor_from_materials(
            existing_materials, system_label=system_id.upper()
        )
        drm.allow_local_vault = allow_local
        if cbcs_keys:
            playback.keys = cbcs_keys
        if decryptor is not None:
            drm.hls_decryptor = decryptor
        if disp_keys and not playback.display_keys:
            playback.display_keys = disp_keys

    # 2. Otherwise invoke the service's prepare_drm hook (e.g. Remote Service cloud FairPlay)
    if not playback.keys and drm.hls_decryptor is None and not drm.clear:
        if from_export:
            raise CdmError(
                f"This {system_id} export contains no usable content keys or custom DRM material."
            )
        prepare = getattr(service, "prepare_drm", None)
        if not callable(prepare):
            raise CdmError(
                f"{getattr(service, 'NAME', 'This service')} does not support Custom Remote DRM ({system_id})"
            )
        prepare(playback, tracks, log)

    drm = playback.drm
    if drm is None or drm.clear:
        return []

    # 3. Materialize any custom_drm_materials returned by prepare_drm
    new_materials = tuple(getattr(drm, "custom_drm_materials", ()) or ())
    if new_materials and not playback.keys and drm.hls_decryptor is None:
        cbcs_keys, decryptor, disp_keys, allow_local = build_decryptor_from_materials(
            new_materials, system_label=system_id.upper()
        )
        drm.allow_local_vault = allow_local
        if cbcs_keys:
            playback.keys = cbcs_keys
        if decryptor is not None:
            drm.hls_decryptor = decryptor
        if disp_keys:
            playback.display_keys = list(dict.fromkeys([*playback.display_keys, *disp_keys]))

    if drm.hls_decryptor is not None and not playback.display_keys:
        getter = getattr(drm.hls_decryptor, "display_keys", None)
        if callable(getter):
            playback.display_keys = list(
                dict.fromkeys(str(k).strip() for k in (getter() or ()) if str(k).strip())
            )

    if playback.keys:
        playback.keys = list(dict.fromkeys(str(k).strip() for k in playback.keys if str(k).strip()))
        return playback.keys
    if drm.hls_decryptor is not None:
        return []
    raise CdmError(
        f"Custom Remote DRM ({system_id}) returned no usable content keys or media decryptor"
    )
