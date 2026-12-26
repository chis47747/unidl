"""URSP v1 wire models, client security sandbox, and persistent service cache.

Enforces the five mandatory client safety boundaries from
``docs/remote-service-protocol.md``:
1. Strict ``allowed_hosts`` + HTTPS verification (no cross-host redirects or downgrades).
2. DNS resolution + private/loopback/link-local IP rejection (anti-SSRF / DNS rebinding).
3. Explicit permission tracking and consent change detection.
4. Cookie & credential isolation (strip Set-Cookie unless ``read_cookies`` approved).
5. Bounded payloads and safe subtitle/artwork sidecar extension allowlist.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import ipaddress
import json
import re
import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .i18n import tr
from .secureio import atomic_write_text, private_directory

URSP_PROTOCOL = "ursp/1"
URSP_VERSION_HEADER = "X-URSP-Version"
CLIENT_VERSION_HEADER = "X-UniDL-Version"
REF_HEADER = "X-UniDL-Ref"
DEFAULT_MAX_RESPONSE_BYTES = 8 * 1024 * 1024  # 8 MiB
MAX_CA_BUNDLE_BYTES = 32 * 1024  # 32 KiB extra TLS CA PEM bundle per fetch
MAX_CLIENT_CERT_BYTES = 32 * 1024  # 32 KiB client mTLS cert/key PEM limit per fetch

SAFE_SIDECAR_EXTENSIONS = frozenset(
    {".srt", ".vtt", ".ttml", ".dfxp", ".ass", ".ssa", ".jpg", ".jpeg", ".png", ".webp"}
)
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_SENSITIVE_PERMISSIONS = frozenset(
    {"read_cookies", "cdm", "drm", "tls_ca", "tls_client_cert", "ws"}
)
_VERSION_RE = re.compile(
    r"^[vV]?(\d+(?:\.\d+)*)"
    r"(?:[-._]?(dev|a|alpha|b|beta|rc|post)\.?(\d+)?)?"
    r"(?:\+[A-Za-z0-9._-]+)?$",
    re.IGNORECASE,
)
_STAGE_RANK = {
    "dev": -4,
    "a": -3,
    "alpha": -3,
    "b": -2,
    "beta": -2,
    "rc": -1,
    None: 0,
    "post": 1,
}


def normalize_version_string(raw: Any) -> str:
    """Return a trimmed version string without a leading ``v``, or ``""``."""
    text = str(raw or "").strip()
    if text.startswith(("v", "V")) and len(text) > 1 and text[1].isdigit():
        text = text[1:]
    return text


def parse_client_version(raw: Any) -> tuple[tuple[int, ...], int, int] | None:
    """Parse a PEP-440 / SemVer-like version into a comparable tuple."""
    text = normalize_version_string(raw)
    if not text:
        return None
    match = _VERSION_RE.fullmatch(text)
    if match is None:
        return None
    nums = [int(part) for part in match.group(1).split(".")]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    stage = match.group(2).lower() if match.group(2) else None
    stage_num = int(match.group(3)) if match.group(3) else 0
    return (tuple(nums), _STAGE_RANK[stage], stage_num)


def current_client_version() -> str:
    """Return the running UniDL client version string."""
    try:
        from .. import __version__

        return normalize_version_string(__version__)
    except Exception:
        return ""


def is_client_version_supported(
    client_version: Any,
    min_client_version: Any,
) -> bool:
    """Return True when ``client_version`` meets ``min_client_version``.

    An unset/empty ``min_client_version`` allows every client. When set,
    missing or unparseable client versions are treated as unsupported.
    """
    min_parsed = parse_client_version(min_client_version)
    if min_parsed is None:
        return True
    client_parsed = parse_client_version(client_version)
    if client_parsed is None:
        return False
    return client_parsed >= min_parsed


def format_min_client_version_error(
    min_version: str,
    *,
    current_version: str | None = None,
) -> str:
    """Build the localized upgrade prompt for an outdated UniDL client."""
    mv = normalize_version_string(min_version) or str(min_version or "").strip()
    cv = normalize_version_string(current_version) if current_version is not None else current_client_version()
    return tr(
        "remote_service.version_too_old",
        default=f"This remote service requires UniDL {mv} or newer. Please upgrade UniDL to the latest version.",
        min_version=mv,
        current_version=cv,
    )


def format_message_with_ref(message: str, ref: str = "") -> str:
    """Append a compact server Reference No. suffix when present and not already shown."""
    clean_msg = str(message or "").strip()
    clean_ref = str(ref or "").strip()
    if not clean_ref or clean_ref in clean_msg:
        return clean_msg
    return f"{clean_msg} (ref: {clean_ref})" if clean_msg else f"ref: {clean_ref}"


class UrspProtocolError(RuntimeError):
    """Raised when a remote service server returns invalid URSP v1 data or an HTTP error."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "protocol_error",
        status_code: int = 0,
        min_client_version: str = "",
        ref: str = "",
    ):
        clean_ref = str(ref or "").strip()
        super().__init__(format_message_with_ref(message, clean_ref))
        self.code = code
        self.status_code = status_code
        self.min_client_version = normalize_version_string(min_client_version)
        self.ref = clean_ref


class UrspSandboxError(UrspProtocolError):
    """Raised when a remote service violates the client security sandbox."""

    def __init__(self, message: str, *, code: str = "sandbox_violation"):
        super().__init__(message, code=code, status_code=403)


def validated_setting_specs(raw: object) -> tuple[dict[str, Any], ...]:
    """Keep each well-formed setting independently of its siblings."""
    if not isinstance(raw, (list, tuple)):
        return ()
    result = []
    for spec in raw:
        if not isinstance(spec, Mapping):
            continue
        kind = str(spec.get("kind") or "text").strip().lower()
        if kind == "int":
            try:
                int(spec.get("default") or 0)
            except (ValueError, TypeError, OverflowError):
                continue
        elif kind in {"choice", "multi"}:
            choices = spec.get("choices")
            if not isinstance(choices, (list, tuple)) or not choices:
                continue
            if any(isinstance(c, Mapping) and "value" not in c for c in choices):
                continue
        result.append(dict(spec))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class RemoteServiceDescriptor:
    """Normalized URSP v1 service descriptor returned by ``GET /v1/services``."""

    id: str
    name: str
    tag: str = ""
    version: str = "1.0.0"
    description: str = ""
    media_types: tuple[str, ...] = ("movie", "episode")
    geofence: tuple[str, ...] = ()
    url_patterns: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ("http",)
    auth_mode: str = "none"
    drm_systems: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ("open_url",)
    hooks: tuple[str, ...] = ("release",)
    setting_specs: tuple[dict[str, Any], ...] = ()
    min_client_version: str = ""

    def is_client_supported(self, client_version: str | None = None) -> bool:
        if not self.min_client_version:
            return True
        ver = client_version if client_version is not None else current_client_version()
        return is_client_version_supported(ver, self.min_client_version)

    def min_client_version_error(self, client_version: str | None = None) -> str | None:
        if not self.min_client_version or self.is_client_supported(client_version):
            return None
        return format_min_client_version_error(
            self.min_client_version,
            current_version=client_version,
        )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RemoteServiceDescriptor | None:
        sid = str(raw.get("id") or "").strip().lower()
        if not sid or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", sid):
            return None
        name = str(raw.get("name") or sid).strip() or sid

        def _tup(val: Any, default: tuple[str, ...] = ()) -> tuple[str, ...]:
            if not isinstance(val, (list, tuple)):
                return default
            return tuple(str(x).strip() for x in val if str(x).strip())

        specs = validated_setting_specs(raw.get("setting_specs"))
        return cls(
            id=sid,
            name=name,
            tag=str(raw.get("tag") or sid.upper()[:8]).strip(),
            version=str(raw.get("version") or "1.0.0").strip(),
            description=str(raw.get("description") or "").strip(),
            media_types=_tup(raw.get("media_types"), ("movie", "episode")),
            geofence=tuple(c.upper() for c in _tup(raw.get("geofence"))),
            url_patterns=_tup(raw.get("url_patterns")),
            allowed_hosts=tuple(h.lower() for h in _tup(raw.get("allowed_hosts"))),
            permissions=tuple(p.lower() for p in _tup(raw.get("permissions"), ("http",))),
            auth_mode=str(raw.get("auth_mode") or "none").strip().lower(),
            drm_systems=tuple(d.lower() for d in _tup(raw.get("drm_systems"))),
            capabilities=tuple(c.lower() for c in _tup(raw.get("capabilities"), ("open_url",))),
            hooks=tuple(h.lower() for h in _tup(raw.get("hooks"), ("release",))),
            setting_specs=specs,
            min_client_version=normalize_version_string(raw.get("min_client_version")),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "tag": self.tag,
            "version": self.version,
            "description": self.description,
            "media_types": list(self.media_types),
            "geofence": list(self.geofence),
            "url_patterns": list(self.url_patterns),
            "allowed_hosts": list(self.allowed_hosts),
            "permissions": list(self.permissions),
            "auth_mode": self.auth_mode,
            "drm_systems": list(self.drm_systems),
            "capabilities": list(self.capabilities),
            "hooks": list(self.hooks),
            "setting_specs": [dict(s) for s in self.setting_specs],
        }
        if self.min_client_version:
            out["min_client_version"] = self.min_client_version
        return out


@dataclass(slots=True)
class RemoteServiceServerSpec:
    """One configured URSP v1 server (official Remote UniDL or custom self-hosted)."""

    id: str
    name: str
    endpoint: str
    token: str = field(default="", repr=False)
    enabled: bool = True
    allow_http: bool = False
    timeout: float = 30.0
    is_official: bool = False
    cache_key: str = ""
    disabled_services: tuple[str, ...] = ()
    cookie_read_allowed: tuple[str, ...] = ()
    approved_hosts: tuple[str, ...] = ()
    approved_permissions: tuple[str, ...] = ()
    trust_declared_hosts: bool = False

    @property
    def slug(self) -> str:
        clean = _SLUG_RE.sub("_", self.id.strip().lower()).strip("_")
        return clean or "custom"

    @property
    def effective_cache_key(self) -> str:
        return self.cache_key or f"{self.id}:{self.endpoint.rstrip('/')}"

    def is_service_enabled(self, service_id: str) -> bool:
        return str(service_id or "").strip().lower() not in set(self.disabled_services)

    def is_cookie_read_allowed(self, service_id: str) -> bool:
        return str(service_id or "").strip().lower() in set(self.cookie_read_allowed)

    def permits_cookie_use(self, descriptor: RemoteServiceDescriptor) -> bool:
        return "cookies" in descriptor.permissions and (
            self.is_official or "cookies" in self.approved_permissions
        )

    def permits_cookie_read(self, descriptor: RemoteServiceDescriptor) -> bool:
        return (
            "read_cookies" in descriptor.permissions
            and self.is_cookie_read_allowed(descriptor.id)
            and (self.is_official or "read_cookies" in self.approved_permissions)
        )

    def state_id(self, service_id: str) -> str:
        """Own local state by source and credential, independently of UI labels."""
        if self.is_official:
            return make_safe_remote_service_id(self, service_id)
        scope = (self.effective_cache_key, self.endpoint.rstrip("/"), self.token, service_id)
        digest = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:32]
        return f"ursp_{self.slug[:24]}_{digest}"

    def needs_permission_review(self, descriptor: RemoteServiceDescriptor) -> bool:
        """True when a third-party service requests unapproved hosts or sensitive permissions."""
        if self.is_official:
            return False
        approved_hosts = set(self.approved_hosts)
        approved_perms = set(self.approved_permissions)
        if not self.trust_declared_hosts and any(h not in approved_hosts for h in descriptor.allowed_hosts):
            return True
        sensitive_needed = set(descriptor.permissions) & _SENSITIVE_PERMISSIONS
        # read_cookies is enforced separately via explicit per-service consent;
        # cdm is allowed if approved or server is trusted.
        if self.trust_declared_hosts:
            return False
        return any(p not in approved_perms for p in sensitive_needed)


def make_safe_remote_service_id(server: RemoteServiceServerSpec, remote_service_id: str) -> str:
    """Keep simple historical IDs and disambiguate lossy slug conversions."""
    raw = remote_service_id.strip().lower()
    clean_svc = _SLUG_RE.sub("_", raw).strip("_") or "service"
    if server.is_official:
        # Both separators are valid registry characters. Do not merge two IDs.
        return "remote_" + (raw if re.fullmatch(r"[a-z0-9][a-z0-9_-]*", raw) else clean_svc)
    # Custom services historically used underscores for single hyphens.
    # Reserve a double separator for IDs that do not round trip.
    if raw != clean_svc.replace("_", "-"):
        clean_svc += "__" + hashlib.sha256(raw.encode()).hexdigest()[:16]
    return f"remote_{server.slug}_{clean_svc}"


# ------------------------------------------------------------------ sandbox


def host_matches_pattern(
    hostname: str, pattern: str, *, allow_public_ip_pattern: bool = False
) -> bool:
    host = str(hostname or "").strip().lower().rstrip(".")
    pat = str(pattern or "").strip().lower().rstrip(".")
    if not host or not pat:
        return False
    if allow_public_ip_pattern and pat == "public_ip":
        try:
            addr = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            return False
        return not is_forbidden_ip(str(addr), allow_fake_ip_tun=False)
    if pat.startswith("*."):
        suffix = pat[2:]
        return bool(suffix) and (host == suffix or host.endswith("." + suffix))
    return host == pat


_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
# RFC 6052 Well-Known NAT64 prefix (64:ff9b::/96) used by IPv6-only/DNS64
# mobile and ISP networks to reach public IPv4 hosts. Unwrapped only for
# validated domain DNS results so the embedded IPv4 address still undergoes
# every private/loopback/link-local/metadata/CGNAT check.
_NAT64_WELL_KNOWN_NET = ipaddress.IPv6Network("64:ff9b::/96")
# Non-LAN special-use IPv4 pools commonly returned by local TUN Fake-IP or
# VPN SmartPlay/SmartDNS transparent proxy resolvers for validated public
# hostnames (still strictly rejected as raw IP literals):
# - 198.18.0.0/15 (RFC 2544): Clash / Mihomo / Surge / sing-box / Shadowrocket
# - 192.0.0.0/24  (RFC 6890 IETF protocol assignments): NordVPN SmartPlay DNS
_FAKE_IP_TUN_NETS = (
    ipaddress.IPv4Network("198.18.0.0/15"),
    ipaddress.IPv4Network("192.0.0.0/24"),
)


def _is_fake_ip_tun_address(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return isinstance(addr, ipaddress.IPv4Address) and any(
        addr in net for net in _FAKE_IP_TUN_NETS
    )


def is_forbidden_ip(ip_str: str, *, allow_fake_ip_tun: bool = False) -> bool:
    """Return True for loopback, private, link-local, metadata, multicast, or reserved IPs."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif allow_fake_ip_tun and addr in _NAT64_WELL_KNOWN_NET:
            addr = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    if allow_fake_ip_tun and _is_fake_ip_tun_address(addr):
        return False
    if (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return True
    # Explicitly block CGNAT 100.64.0.0/10 as well
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return True
    return False


def validate_fetch_url(
    url: str,
    allowed_hosts: tuple[str, ...] | list[str],
    *,
    allow_http: bool = False,
) -> tuple[str, str, int]:
    """Validate scheme, absence of embedded credentials, and ``allowed_hosts``."""
    target = str(url or "").strip()
    try:
        parsed = urlparse(target)
        port = parsed.port
    except ValueError as exc:
        raise UrspSandboxError(f"Invalid http_fetch URL: {exc}", code="invalid_url") from exc

    scheme = (parsed.scheme or "").lower()
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if scheme not in allowed_schemes or not parsed.hostname:
        raise UrspSandboxError(
            "Remote service http_fetch must use https://", code="scheme_not_allowed"
        )
    if parsed.username is not None or parsed.password is not None:
        raise UrspSandboxError(
            "Embedded credentials in http_fetch URL are forbidden", code="invalid_url"
        )
    hostname = parsed.hostname.lower().rstrip(".")
    if not allowed_hosts or not any(host_matches_pattern(hostname, p) for p in allowed_hosts):
        raise UrspSandboxError(
            f"Host '{hostname}' is not in declared allowed_hosts", code="host_not_allowed"
        )
    return target, hostname, port or (443 if scheme == "https" else 80)


def validate_ws_url(
    url: str,
    allowed_hosts: tuple[str, ...] | list[str],
) -> tuple[str, str, int]:
    """Validate a ``wss://`` URL, absence of credentials/control chars, and ``allowed_hosts``."""
    target = str(url or "").strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in target):
        raise UrspSandboxError("WebSocket URL contains control characters", code="invalid_url")
    try:
        parsed = urlparse(target)
        port = parsed.port
    except ValueError as exc:
        raise UrspSandboxError(f"Invalid ws_op URL: {exc}", code="invalid_url") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme != "wss" or not parsed.hostname:
        raise UrspSandboxError(
            "Remote service ws_op must use wss://", code="scheme_not_allowed"
        )
    if parsed.username is not None or parsed.password is not None:
        raise UrspSandboxError(
            "Embedded credentials in ws_op URL are forbidden", code="invalid_url"
        )
    hostname = parsed.hostname.lower().rstrip(".")
    if not allowed_hosts or not any(
        host_matches_pattern(hostname, p, allow_public_ip_pattern=True) for p in allowed_hosts
    ):
        raise UrspSandboxError(
            f"WebSocket host '{hostname}' is not in declared allowed_hosts",
            code="host_not_allowed",
        )
    return target, hostname, port or 443


def validate_ca_bundle_pem(raw: Any) -> str:
    """Validate an optional per-fetch PEM CA bundle without disabling TLS verification."""
    if raw is None or raw == "":
        return ""
    if not isinstance(raw, str):
        raise UrspSandboxError(
            "http_fetch ca_bundle_pem must be a PEM string", code="invalid_ca_bundle"
        )
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if len(cleaned.encode("utf-8")) > MAX_CA_BUNDLE_BYTES:
        raise UrspSandboxError(
            f"http_fetch ca_bundle_pem exceeds {MAX_CA_BUNDLE_BYTES} byte limit",
            code="invalid_ca_bundle",
        )
    if "-----BEGIN CERTIFICATE-----" not in cleaned or "-----END CERTIFICATE-----" not in cleaned:
        raise UrspSandboxError(
            "http_fetch ca_bundle_pem must contain PEM X.509 certificate(s)",
            code="invalid_ca_bundle",
        )
    return cleaned


def validate_client_cert_pair(cert_raw: Any, key_raw: Any) -> tuple[str, str]:
    """Validate an optional per-fetch PEM client certificate and private key pair."""
    if (cert_raw is None or cert_raw == "") and (key_raw is None or key_raw == ""):
        return "", ""
    if not isinstance(cert_raw, str) or not isinstance(key_raw, str):
        raise UrspSandboxError(
            "http_fetch client_cert_pem and client_key_pem must be PEM strings",
            code="invalid_client_cert",
        )
    cert_cleaned = cert_raw.strip()
    key_cleaned = key_raw.strip()
    if not cert_cleaned and not key_cleaned:
        return "", ""
    if not cert_cleaned or not key_cleaned:
        raise UrspSandboxError(
            "http_fetch client_cert_pem and client_key_pem must be supplied together",
            code="invalid_client_cert",
        )
    if (
        len(cert_cleaned.encode("utf-8")) > MAX_CLIENT_CERT_BYTES
        or len(key_cleaned.encode("utf-8")) > MAX_CLIENT_CERT_BYTES
    ):
        raise UrspSandboxError(
            f"http_fetch client_cert_pem/client_key_pem exceeds {MAX_CLIENT_CERT_BYTES} byte limit",
            code="invalid_client_cert",
        )
    if "-----BEGIN CERTIFICATE-----" not in cert_cleaned or "-----END CERTIFICATE-----" not in cert_cleaned:
        raise UrspSandboxError(
            "http_fetch client_cert_pem must contain a PEM X.509 certificate",
            code="invalid_client_cert",
        )
    if not re.search(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+-----END [A-Z0-9 ]*PRIVATE KEY-----",
        key_cleaned,
    ):
        raise UrspSandboxError(
            "http_fetch client_key_pem must contain a PEM private key",
            code="invalid_client_cert",
        )
    return cert_cleaned, key_cleaned


def check_host_public_ips(hostname: str, port: int = 443, *, via_proxy: bool = False) -> None:
    """Resolve ``hostname`` and reject any loopback/private/link-local target IP.

    Raw IP literals in forbidden ranges (including 198.18.0.0/15) are always
    rejected.  For validated multi-label domain names:
    - When ``via_proxy`` is True, DNS resolution occurs on the user's explicit
      proxy server, so local ``getaddrinfo`` is skipped after rejecting local
      hostnames and raw private IPs.
    - Otherwise, local DNS results in known non-LAN transparent proxy / Fake-IP
      pools (``198.18.0.0/15`` for Clash/Surge/sing-box TUN, and
      ``192.0.0.0/24`` for NordVPN SmartPlay DNS) are permitted so validated
      public hostnames keep routing while real LAN, loopback, CGNAT, ULA, and
      cloud-metadata IPs remain strictly blocked.
    """
    clean_host = str(hostname or "").strip().lower().rstrip(".")
    try:
        # Reject raw IP literals immediately if forbidden (never exempt Fake-IP for literals)
        addr = ipaddress.ip_address(clean_host)
    except ValueError:
        addr = None
    if addr is not None:
        if is_forbidden_ip(str(addr), allow_fake_ip_tun=False):
            raise UrspSandboxError(
                f"Blocked access to private/loopback IP '{hostname}'", code="private_ip_blocked"
            )
        return

    if (
        not clean_host
        or clean_host == "localhost"
        or clean_host.endswith(".localhost")
        or clean_host.endswith(".local")
        or "." not in clean_host
    ):
        raise UrspSandboxError(
            f"Blocked access to local hostname '{hostname}'", code="private_ip_blocked"
        )

    if via_proxy:
        return

    try:
        infos = socket.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UrspProtocolError(
            f"DNS resolution failed for '{hostname}': {exc}", code="dns_error"
        ) from exc
    if not infos:
        raise UrspProtocolError(f"No IP addresses resolved for '{hostname}'", code="dns_error")
    for _family, _socktype, _proto, _canon, sockaddr in infos:
        ip_str = str(sockaddr[0])
        if is_forbidden_ip(ip_str, allow_fake_ip_tun=True):
            raise UrspSandboxError(
                f"Host '{hostname}' resolved to forbidden private/local IP ({ip_str}). "
                "If you are using a VPN/proxy or SmartDNS/ad-blocker that maps domains to private IPs, "
                "configure the proxy URL directly in UniDL Settings -> Proxy or exclude this domain.",
                code="private_ip_blocked",
            )


def validate_sidecar_filename(filename: str) -> str:
    """Validate a single-segment safe subtitle/artwork filename."""
    raw = str(filename or "").strip()
    if (
        not raw
        or raw in {".", ".."}
        or "/" in raw
        or "\\" in raw
        or "\0" in raw
        or Path(raw).name != raw
    ):
        raise UrspSandboxError(f"Invalid sidecar filename: {filename!r}", code="invalid_sidecar")
    ext = Path(raw).suffix.lower()
    if ext not in SAFE_SIDECAR_EXTENSIONS:
        raise UrspSandboxError(
            f"Sidecar extension '{ext}' is not allowed", code="invalid_sidecar_ext"
        )
    return raw


def encode_http_body(
    raw_bytes: bytes,
    *,
    use_gzip: bool = True,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
) -> tuple[str, str]:
    """Encode client HTTP body for URSP ``http_result`` with hard size ceiling."""
    if len(raw_bytes) > max_bytes:
        raise UrspSandboxError(
            f"HTTP response body ({len(raw_bytes)} bytes) exceeds max limit ({max_bytes} bytes)",
            code="body_too_large",
        )
    if not raw_bytes:
        return "", "raw"
    if use_gzip and len(raw_bytes) >= 512:
        compressed = gzip.compress(raw_bytes, compresslevel=6)
        if len(compressed) < len(raw_bytes):
            return base64.b64encode(compressed).decode("ascii"), "gzip"
    return base64.b64encode(raw_bytes).decode("ascii"), "raw"


def strip_sensitive_response_headers(
    headers: Mapping[str, str], *, allow_cookies: bool = False
) -> dict[str, str]:
    """Strip Set-Cookie headers before returning response metadata to a remote server."""
    out: dict[str, str] = {}
    for k, v in headers.items():
        lk = str(k).lower()
        if not allow_cookies and lk in {"set-cookie", "set-cookie2"}:
            continue
        out[str(k)] = str(v)
    return out


# --------------------------------------------------------------- disk cache


@dataclass(frozen=True, slots=True)
class SyncDiff:
    added: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    permission_changed: tuple[str, ...] = ()

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.updated or self.removed or self.permission_changed)

    def summary_text(self, total: int) -> str:
        parts: list[str] = []
        if self.added:
            parts.append(f"+{len(self.added)} added")
        if self.updated:
            parts.append(f"{len(self.updated)} updated")
        if self.removed:
            parts.append(f"-{len(self.removed)} removed")
        if self.permission_changed:
            parts.append(f"{len(self.permission_changed)} need review")
        if not parts:
            return f"Up to date ({total} services)"
        return f"{', '.join(parts)} ({total} total)"


def compute_sync_diff(
    previous: list[RemoteServiceDescriptor],
    current: list[RemoteServiceDescriptor],
) -> SyncDiff:
    prev_map = {d.id: d for d in previous}
    curr_map = {d.id: d for d in current}
    added = tuple(sorted(sid for sid in curr_map if sid not in prev_map))
    removed = tuple(sorted(sid for sid in prev_map if sid not in curr_map))
    updated: list[str] = []
    perm_changed: list[str] = []
    for sid, cur in sorted(curr_map.items()):
        old = prev_map.get(sid)
        if old is None:
            continue
        if (
            old.version != cur.version
            or old.min_client_version != cur.min_client_version
            or old.url_patterns != cur.url_patterns
            or old.setting_specs != cur.setting_specs
            or old.hooks != cur.hooks
            or old.name != cur.name
        ):
            updated.append(sid)
        if set(cur.allowed_hosts) - set(old.allowed_hosts) or (
            (set(cur.permissions) & _SENSITIVE_PERMISSIONS)
            - (set(old.permissions) & _SENSITIVE_PERMISSIONS)
        ):
            perm_changed.append(sid)
    return SyncDiff(
        added=added,
        updated=tuple(updated),
        removed=removed,
        permission_changed=tuple(perm_changed),
    )


class RemoteServiceCache:
    """Atomic JSON disk cache for discovered URSP v1 service catalogs."""

    def __init__(self, cache_dir: Path):
        self.path = Path(cache_dir) / "remote_services.json"

    def _read_raw(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"version": 1, "sources": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "sources": {}}
        if not isinstance(data, dict) or not isinstance(data.get("sources"), dict):
            return {"version": 1, "sources": {}}
        return data

    def _write_raw(self, data: dict[str, Any]) -> None:
        private_directory(self.path.parent)
        atomic_write_text(
            self.path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
        )

    def get_source(self, cache_key: str) -> tuple[list[RemoteServiceDescriptor], int, str]:
        """Return ``(descriptors, synced_at, server_name)`` for ``cache_key``."""
        raw = self._read_raw()
        entry = raw["sources"].get(cache_key)
        if not isinstance(entry, dict):
            return [], 0, ""
        descriptors: list[RemoteServiceDescriptor] = []
        rows = entry.get("services")
        if not isinstance(rows, list):
            return [], 0, ""
        for item in rows:
            if isinstance(item, Mapping):
                desc = RemoteServiceDescriptor.from_dict(item)
                if desc is not None:
                    descriptors.append(desc)
        try:
            synced_at = int(entry.get("synced_at") or 0)
            if not 0 <= synced_at <= 32503680000:
                synced_at = 0
        except (ValueError, TypeError, OverflowError):
            synced_at = 0
        server_name = str(entry.get("server_name") or "").strip()
        return descriptors, synced_at, server_name

    def put_source(
        self,
        cache_key: str,
        *,
        endpoint: str,
        server_name: str,
        descriptors: list[RemoteServiceDescriptor],
        synced_at: int | None = None,
    ) -> SyncDiff:
        raw = self._read_raw()
        previous, _, _ = self.get_source(cache_key)
        diff = compute_sync_diff(previous, descriptors)
        raw["sources"][cache_key] = {
            "endpoint": endpoint,
            "server_name": server_name,
            "synced_at": int(time.time()) if synced_at is None else int(synced_at),
            "services": [d.to_dict() for d in descriptors],
        }
        self._write_raw(raw)
        return diff

    def remove_source(self, cache_key: str) -> None:
        raw = self._read_raw()
        if cache_key in raw["sources"]:
            del raw["sources"][cache_key]
            self._write_raw(raw)
