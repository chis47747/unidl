"""A CDM that lives on somebody else's machine.

The device file is the part of this project that cannot be shared, so a lot of
setups keep it on a server and expose the three steps over HTTP instead. The
protocol is pywidevine's ``serve`` API, which pyplayready's server copies, and
which existing service integrations use:

===============================================  ==========================
``GET  {host}/{device}/open``                     a session id, and the device
``POST {host}/{device}/set_service_certificate``  optional, Widevine only
``POST {host}/{device}/get_license_challenge``    init data in, challenge out
``POST {host}/{device}/parse_license``            the licence response in
``POST {host}/{device}/get_keys``                 the content keys out
``GET  {host}/{device}/close/{session}``          tidy up
===============================================  ==========================

Authenticated with an ``X-Secret-Key`` header. Every response is
``{"status"|"message", "data": {...}}`` and a request that worked says so in one
of those two fields - which is why :meth:`_ok` looks at both rather than trusting
the HTTP status.

Three details are not guesses, they are what a real server needs:

* **The challenge path differs by system.** PlayReady servers answer
  ``get_license_challenge``; Widevine servers answer
  ``get_license_challenge/STREAMING``. Both are tried, in the order that is right
  for the system, because a server answering "not found" for the other one is
  normal rather than an error.
* **The licence body differs by system.** PlayReady exchanges XML as text;
  Widevine exchanges bytes as base64. Sending base64 to a PlayReady server gets a
  parse error from deep inside its CDM.
* **The device is verified on open.** The server states its own ``system_id`` and
  ``security_level``, and a mismatch with the config means the name resolved to a
  different device than intended - worth failing on, because the alternative is a
  licence request that is refused for a reason that looks like the service's.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

from .drm import PLAYREADY, WIDEVINE, CdmError
from .network import NetworkSession, request_with_aia_fallback
from .redact import MASK, redact

_HEX = re.compile(r"[^0-9a-fA-F]")

DEFAULT_KEYXTRACTOR_HOST = "https://keyxtractor.decryptlabs.com"
_KEYXTRACTOR_PROVIDERS = {"keyxtractor", "decryptlabs", "decrypt_labs"}
_SERVE_PROVIDERS = {"serve", "pywidevine", "pyplayready", "default"}

# Canonical Decrypt Labs KeyXtractor schemes -> (api_scheme, drm_system, security_level).
_KEYXTRACTOR_SCHEMES: dict[str, tuple[str, str, int]] = {
    "chromecdm": ("ChromeCDM", WIDEVINE, 3),
    "chrome": ("ChromeCDM", WIDEVINE, 3),
    "l3": ("ChromeCDM", WIDEVINE, 3),
    "widevine": ("ChromeCDM", WIDEVINE, 3),
    "l2": ("L2", WIDEVINE, 2),
    "l1": ("L1", WIDEVINE, 1),
    "sl2": ("SL2", PLAYREADY, 2000),
    "sl2000": ("SL2", PLAYREADY, 2000),
    "playready": ("SL2", PLAYREADY, 2000),
    "sl3": ("SL3", PLAYREADY, 3000),
    "sl3000": ("SL3", PLAYREADY, 3000),
}

# Remote-CDM configurations have existed in a few forms.  In particular,
# older manager versions wrote ``system: widevine`` for every endpoint while
# still preserving the authoritative ``device_type: PLAYREADY`` and
# ``security_level: 2000`` fields.  Keep one canonical value at the boundary so
# every picker and resolver agrees about which DRM the server can answer for.
_SYSTEM_ALIASES = {
    "wv": WIDEVINE,
    "wvd": WIDEVINE,
    "widevine": WIDEVINE,
    "pr": PLAYREADY,
    "prd": PLAYREADY,
    "playready": PLAYREADY,
}


def _system_hint(value: object) -> str:
    """Return a canonical DRM id for a common system/device spelling."""
    token = re.sub(r"[^a-z0-9]", "", str(value or "").strip().lower())
    if token in _SYSTEM_ALIASES:
        return _SYSTEM_ALIASES[token]
    # Some remote providers use values such as ``com.microsoft.playready`` or
    # ``playready-device``.  They still unambiguously name the DRM system.
    if "playready" in token:
        return PLAYREADY
    if "widevine" in token:
        return WIDEVINE
    return ""


def resolve_scheme_info(value: object) -> tuple[str, str, int] | None:
    """Resolve a KeyXtractor scheme alias into ``(scheme, drm_system, security_level)``."""
    token = re.sub(r"[^a-z0-9]", "", str(value or "").strip().lower())
    return _KEYXTRACTOR_SCHEMES.get(token) if token else None


def _scheme_info(value: object) -> tuple[str, str, int] | None:
    return resolve_scheme_info(value)


def parse_service_map(value: Any) -> tuple[tuple[str, str], ...]:
    """Normalize a ``service_map`` mapping or line list into immutable pairs."""
    pairs: dict[str, str] = {}
    if isinstance(value, dict):
        items = value.items()
    elif isinstance(value, str):
        items = []
        for chunk in re.split(r"[,\n]+", value.strip()):
            part = chunk.strip()
            if not part:
                continue
            pieces = re.split(r"\s*[:=]\s*", part, maxsplit=1)
            if len(pieces) == 2:
                items.append((pieces[0], pieces[1]))
    else:
        items = ()
    for source, target in items:
        src = str(source or "").strip().lower()
        dst = str(target or "").strip().lower()
        if src and dst:
            pairs[src] = dst
    return tuple(pairs.items())


def parse_typed_keys_payload(
    raw_keys: Any, *, key_types: Iterable[str] | None = None
) -> list[dict[str, str]]:
    """Parse key payloads preserving optional Widevine/PlayReady key ``type`` labels."""
    allowed = (
        {str(t).strip().upper() for t in key_types if str(t).strip()}
        if key_types is not None
        else None
    )
    allow_all = bool(allowed and "ALL" in allowed)
    found: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(kid_raw: Any, key_raw: Any, ktype_raw: Any = "") -> None:
        kid = _HEX.sub("", str(kid_raw or "")).lower()
        key = _HEX.sub("", str(key_raw or "")).lower()
        ktype = str(ktype_raw or "").strip().upper() or "CONTENT"
        if allowed is not None and not allow_all and ktype not in allowed:
            return
        if len(kid) == 32 and len(key) == 32 and key != "0" * 32:
            ident = (kid, key, ktype)
            if ident not in seen:
                seen.add(ident)
                found.append({"kid": kid, "key": key, "type": ktype})

    if isinstance(raw_keys, dict):
        for kid_raw, key_raw in raw_keys.items():
            add(kid_raw, key_raw)
        return found

    entries: Iterable[Any]
    if isinstance(raw_keys, str):
        entries = raw_keys.splitlines()
    elif isinstance(raw_keys, (list, tuple, set)):
        entries = raw_keys
    else:
        return found

    for entry in entries:
        if isinstance(entry, dict):
            ktype_raw = entry.get("type") or entry.get("key_type") or ""
            if allowed is None and str(ktype_raw).upper() == "SIGNING":
                continue
            add(entry.get("kid") or entry.get("key_id"), entry.get("key"), ktype_raw)
            continue
        text = str(entry or "").strip()
        if not text:
            continue
        text = re.sub(r"^(?:--key|-k)\s+", "", text, flags=re.IGNORECASE).strip()
        if ":" in text:
            kid_raw, _, key_raw = text.partition(":")
            add(kid_raw, key_raw)
    return found


def parse_keys_payload(raw_keys: Any) -> list[str]:
    """Parse ``--key kid:key`` text, ``kid:key`` lines, dict lists, or KID maps."""
    found: list[str] = []
    seen: set[str] = set()

    def add(kid_raw: Any, key_raw: Any) -> None:
        kid = _HEX.sub("", str(kid_raw or "")).lower()
        key = _HEX.sub("", str(key_raw or "")).lower()
        if len(kid) == 32 and len(key) == 32 and key != "0" * 32:
            pair = f"{kid}:{key}"
            if pair not in seen:
                seen.add(pair)
                found.append(pair)

    if isinstance(raw_keys, dict):
        for kid_raw, key_raw in raw_keys.items():
            add(kid_raw, key_raw)
        return found

    entries: Iterable[Any]
    if isinstance(raw_keys, str):
        entries = raw_keys.splitlines()
    elif isinstance(raw_keys, (list, tuple, set)):
        entries = raw_keys
    else:
        return found

    for entry in entries:
        if isinstance(entry, dict):
            if str(entry.get("type") or entry.get("key_type") or "").upper() == "SIGNING":
                continue
            add(entry.get("kid") or entry.get("key_id"), entry.get("key"))
            continue
        text = str(entry or "").strip()
        if not text:
            continue
        text = re.sub(r"^(?:--key|-k)\s+", "", text, flags=re.IGNORECASE).strip()
        if ":" in text:
            kid_raw, _, key_raw = text.partition(":")
            add(kid_raw, key_raw)
    return found


@dataclass(frozen=True)
class RemoteCdmConfig:
    """One entry from the ``remote_cdm`` section of ``unidl.yaml``."""

    name: str
    system: str = WIDEVINE
    device_name: str = ""
    device_type: str = ""
    system_id: int | None = None
    security_level: int | None = None
    host: str = ""
    secret: str = ""
    timeout: float = 30.0
    #: Disabled entries remain visible in the manager but never enter a picker
    #: or a licence exchange. This is separate from the app-wide CDM choice: it
    #: lets a server stay configured without being an available destination.
    enabled: bool = True
    #: ``serve`` (pywidevine/pyplayready) or ``keyxtractor`` (Decrypt Labs).
    provider: str = "serve"
    #: Decrypt Labs KeyXtractor scheme (ChromeCDM, L1, L2, SL2, SL3).
    scheme: str = ""
    #: Optional default or fixed ``service`` name sent to KeyXtractor.
    service: str = ""
    #: Optional UniDL service_id -> remote service name aliases.
    service_map: tuple[tuple[str, str], ...] = ()
    #: Optional Base64 Widevine service certificate for L1/L2 KeyXtractor.
    service_certificate: str = ""
    #: Whether KeyXtractor ``/get-request`` asks for cached keys first.
    get_cached_keys: bool = True

    @property
    def is_keyxtractor(self) -> bool:
        return self.provider == "keyxtractor"

    @property
    def service_mapping(self) -> dict[str, str]:
        return dict(self.service_map)

    @property
    def resolved_scheme(self) -> str:
        info = _scheme_info(self.scheme)
        if info is not None:
            return info[0]
        if self.system == PLAYREADY:
            return "SL3" if (self.security_level or 0) >= 3000 else "SL2"
        if self.security_level == 1:
            return "L1"
        if self.security_level == 2:
            return "L2"
        return "ChromeCDM"

    @property
    def usable(self) -> bool:
        if self.is_keyxtractor:
            return bool(self.host and self.secret and self.resolved_scheme)
        return bool(self.host and self.device_name)

    @property
    def level(self) -> str:
        """The security level, in the form the device pickers already show."""
        if self.security_level is None:
            return ""
        return (
            f"SL{self.security_level}"
            if self.system == PLAYREADY or self.security_level >= 1000
            else f"L{self.security_level}"
        )

    @property
    def display_level(self) -> str:
        """Picker-facing level badge separating Widevine Chrome L3 from standard L3."""
        base = self.level
        if self.system == WIDEVINE and base == "L3":
            sch = re.sub(r"[^a-z0-9]", "", str(self.scheme or "").strip().lower())
            if sch in {"chromecdm", "chromel3", "chrome"} or (
                not sch and "chrome" in (self.device_name or self.name).lower()
            ):
                return "Chrome L3"
            if sch in {"l3", "androidl3", "android"}:
                return "Android L3"
        return base

    def line(self) -> str:
        identity = self.resolved_scheme if self.is_keyxtractor else (self.device_name or "?")
        bits = [identity, self.level or "?", self.host or "?"]
        return "  ".join(bit for bit in bits if bit)


def parse_entry(entry: dict[str, Any]) -> RemoteCdmConfig | None:
    """Read one config entry.

    Keys are normalised - lowercased, spaces to underscores - because the two
    documented spellings disagree: unshackle's example file uses ``device_type``
    while its loader reads ``Device Type``. Accepting both costs one line and
    means a config copied from either place works.
    """
    if not isinstance(entry, dict):
        return None
    data = {
        str(key).strip().lower().replace(" ", "_").replace("-", "_"): value
        for key, value in entry.items()
    }
    raw_provider = re.sub(
        r"[^a-z0-9_]",
        "",
        str(data.get("type") or data.get("provider") or data.get("protocol") or "")
        .strip()
        .lower()
        .replace("-", "_"),
    )
    host = str(data.get("host") or data.get("uri") or data.get("url") or "").strip()
    device_name = str(data.get("device_name") or data.get("device") or "").strip()
    device_type = str(data.get("device_type") or "").strip()
    scheme_candidate = (
        data.get("scheme")
        or (device_name if _scheme_info(device_name) else "")
        or (device_type if _scheme_info(device_type) else "")
    )
    scheme_info = _scheme_info(scheme_candidate)

    if raw_provider in _KEYXTRACTOR_PROVIDERS:
        provider = "keyxtractor"
    elif raw_provider in _SERVE_PROVIDERS and raw_provider:
        provider = "serve"
    elif data.get("scheme") and scheme_info is not None:
        provider = "keyxtractor"
    elif "decryptlabs.com" in host.lower() or "keyxtractor" in host.lower():
        provider = "keyxtractor"
    else:
        provider = "serve"

    name = str(data.get("name") or "").strip()
    if provider == "serve" and not name and not device_name:
        return None

    security_level = _int(data.get("security_level"))
    configured_system = _system_hint(data.get("system"))
    device_system = _system_hint(device_type)

    if provider == "keyxtractor":
        if not host:
            host = DEFAULT_KEYXTRACTOR_HOST
        if scheme_info is None:
            if (security_level or 0) >= 1000 or configured_system == PLAYREADY or device_system == PLAYREADY:
                scheme_info = ("SL3", PLAYREADY, 3000) if (security_level or 0) >= 3000 else ("SL2", PLAYREADY, 2000)
            elif security_level == 1:
                scheme_info = ("L1", WIDEVINE, 1)
            elif security_level == 2:
                scheme_info = ("L2", WIDEVINE, 2)
            else:
                scheme_info = ("ChromeCDM", WIDEVINE, 3)
        canonical_scheme, system, default_level = scheme_info
        if security_level is None:
            security_level = default_level
        if not name:
            name = device_name or canonical_scheme
        if not name:
            return None
        cert_raw = data.get("service_certificate") or ""
        service_certificate = _b64(cert_raw) if cert_raw else ""
        cached_raw = (
            data.get("get_cached_keys_if_exists")
            if "get_cached_keys_if_exists" in data
            else data.get("get_cached_keys")
            if "get_cached_keys" in data
            else data.get("cached_keys")
        )
        return RemoteCdmConfig(
            name=name,
            system=system,
            device_name=device_name,
            device_type=device_type or canonical_scheme,
            system_id=_int(data.get("system_id")),
            security_level=security_level,
            host=host,
            secret=str(
                data.get("secret")
                or data.get("api_key")
                or data.get("token")
                or data.get("key")
                or data.get("password")
                or ""
            ).strip(),
            timeout=float(data.get("timeout") or 30.0),
            enabled=_bool(data.get("enabled"), True),
            provider="keyxtractor",
            scheme=canonical_scheme,
            service=str(data.get("service") or "").strip(),
            service_map=parse_service_map(data.get("service_map")),
            service_certificate=service_certificate,
            get_cached_keys=_bool(cached_raw, True),
        )

    # The device type and its security level describe the server-side device;
    # they are more authoritative than a stale/generic system field written by
    # an older editor.  A four-digit level is the historical PlayReady signal.
    # Unknown explicit systems are retained for forward-compatible extensions.
    if device_system in {WIDEVINE, PLAYREADY}:
        system = device_system
    elif (security_level or 0) >= 1000:
        system = PLAYREADY
    elif configured_system:
        system = configured_system
    else:
        raw_system = str(data.get("system") or "").strip().lower()
        system = raw_system or WIDEVINE

    return RemoteCdmConfig(
        name=name or device_name,
        system=system,
        device_name=device_name or name,
        device_type=device_type,
        system_id=_int(data.get("system_id")),
        security_level=security_level,
        host=host,
        secret=str(
            data.get("secret")
            or data.get("api_key")
            or data.get("token")
            or data.get("key")
            or data.get("password")
            or ""
        ).strip(),
        timeout=float(data.get("timeout") or 30.0),
        enabled=_bool(data.get("enabled"), True),
        scheme=str(data.get("scheme") or "").strip(),
    )


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
    return bool(value)


class RemoteCdm:
    """One session against a remote CDM.

    Used as a context manager so the session is closed even when the licence
    request fails: a server that hands out a limited number of concurrent
    sessions will otherwise refuse the next run for a reason that has nothing to
    do with it.
    """

    def __init__(self, config: RemoteCdmConfig, log=None, *, service: str | None = None):
        if not config.usable:
            if config.is_keyxtractor:
                raise CdmError(
                    f"remote CDM {config.name!r} needs host, scheme, and API key / secret in unidl.yaml"
                )
            raise CdmError(
                f"remote CDM {config.name!r} needs both a host and a device_name in unidl.yaml"
            )
        self.config = config
        self.log = log or (lambda _message: None)
        self.session_id: str = ""
        self.http = NetworkSession()
        if config.name.startswith("unidl:"):
            self.http.trust_env = False
        self._service_certificate: str = config.service_certificate
        self._kx_challenge_b64: str = ""
        self._kx_init_data: str = ""
        self._kx_keys: list[str] = []
        if config.is_keyxtractor:
            self.base = config.host.rstrip("/")
            self.http.headers.update(
                {"Content-Type": "application/json", "decrypt-labs-api-key": config.secret}
            )
        else:
            self.base = f"{config.host.rstrip('/')}/{config.device_name}"
            headers = {"Content-Type": "application/json", "X-Secret-Key": config.secret}
            clean_service = re.sub(r"[^a-zA-Z0-9._-]", "", str(service or "").strip())[:64]
            if config.name.startswith("unidl:") and clean_service:
                headers["X-UniDL-Service"] = clean_service
            self.http.headers.update(headers)

    # ----------------------------------------------------------- lifecycle
    def __enter__(self) -> RemoteCdm:
        self.open()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def open(self) -> str:
        if self.config.is_keyxtractor:
            if not self.session_id:
                self.session_id = "keyxtractor"
                self.log(
                    f"remote CDM {self.config.name}: KeyXtractor ready ({self.config.resolved_scheme})"
                )
            return self.session_id
        if self.session_id:
            return self.session_id
        data = self._data(self._get("open"))
        session_id = str(data.get("session_id") or "")
        if not session_id:
            raise CdmError(f"remote CDM {self.config.name}: open returned no session id")
        # Keep it before validating the advertised device. A mismatch is still an
        # opened server session and must be closed rather than leaked.
        self.session_id = session_id
        device = data.get("device") or {}
        try:
            self._verify("system_id", self.config.system_id, device.get("system_id"))
            self._verify(
                "security_level", self.config.security_level, device.get("security_level")
            )
        except Exception:
            self.close()
            raise
        self.log(
            f"remote CDM {self.config.name}: session open "
            f"({device.get('device_name') or self.config.device_name})"
        )
        return session_id

    def close(self) -> None:
        if not self.session_id:
            return
        if self.config.is_keyxtractor:
            self.session_id = ""
            self._kx_challenge_b64 = ""
            self._kx_init_data = ""
            self._kx_keys = []
            return
        session_id, self.session_id = self.session_id, ""
        for attempt in (
            lambda: self._get(f"close/{session_id}"),
            lambda: self._post("close", {"session_id": session_id}),
        ):
            try:
                attempt()
                return
            except (CdmError, requests.RequestException):
                continue
        # Not raised: the keys are already in hand by this point, and a server
        # that will not close a session is its own problem, not this download's.
        self.log(f"remote CDM {self.config.name}: session was not closed cleanly")

    def _verify(self, field: str, expected: int | None, reported: Any) -> None:
        if expected is None or reported is None:
            return
        if int(reported) != int(expected):
            raise CdmError(
                f"remote CDM {self.config.name}: {field} is {reported} on the server "
                f"but {expected} in unidl.yaml - the name is pointing at a "
                "different device than you think"
            )

    # ------------------------------------------------------------ exchange
    def set_service_certificate(self, certificate: bytes | str | None) -> None:
        """Widevine privacy mode. PlayReady servers answer "not found"; that is fine."""
        if not certificate:
            return
        if self.config.is_keyxtractor:
            self._service_certificate = _b64(certificate)
            return
        try:
            self._post(
                "set_service_certificate",
                {"session_id": self.open(), "certificate": _b64(certificate)},
            )
        except CdmError as exc:
            if "not found" in str(exc).lower():
                return
            raise

    def resolve_service_name(self, service: str | None = None) -> str:
        """Resolve the service label sent to Decrypt Labs KeyXtractor."""
        raw = str(service or "").strip()
        if raw:
            mapped = self.config.service_mapping.get(raw.lower())
            if mapped:
                return mapped
        return self.config.service or raw or "generic"

    def _resolve_keyxtractor_certificate(self, scheme: str) -> str:
        cert = self._service_certificate or self.config.service_certificate
        if cert:
            return cert
        if scheme in {"L1", "L2"}:
            try:
                from pywidevine.cdm import Cdm

                return _b64(Cdm.common_privacy_cert)
            except Exception as exc:  # noqa: BLE001
                raise CdmError(
                    f"remote CDM {self.config.name}: {scheme} requires a service_certificate "
                    "(install pywidevine or configure service_certificate on the remote CDM)"
                ) from exc
        return ""

    def _prepare_keyxtractor_init_data(self, init_data: str) -> str:
        text = str(init_data or "").strip()
        if not text:
            raise CdmError(f"remote CDM {self.config.name}: init_data must not be empty")
        if self.config.system != PLAYREADY:
            return text
        from . import playready

        normalized = playready.normalize_playready_pssh(text)
        if not normalized:
            raise CdmError(
                f"remote CDM {self.config.name}: PlayReady KeyXtractor requires a PlayReady PSSH or WRM header"
            )
        return normalized

    def _keyxtractor_post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("post", path, json=body)

    def request_keyxtractor(
        self,
        init_data: str,
        *,
        service: str | None = None,
        get_cached_keys: bool | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Call KeyXtractor ``POST /get-request`` and classify challenge vs cached keys."""
        scheme = self.config.resolved_scheme
        resolved_init = self._prepare_keyxtractor_init_data(init_data)
        cached_flag = self.config.get_cached_keys if get_cached_keys is None else bool(get_cached_keys)
        body: dict[str, Any] = {
            "scheme": scheme,
            "init_data": resolved_init,
            "service": self.resolve_service_name(service),
            "get_cached_keys_if_exists": cached_flag,
        }
        if self.config.system == WIDEVINE:
            cert = self._resolve_keyxtractor_certificate(scheme)
            if cert:
                body["service_certificate"] = cert
        data = self._keyxtractor_post("get-request", body)
        message_type = str(data.get("message_type") or "").strip().lower()
        if message_type == "cached-keys" or ("cached_keys" in data and not data.get("challenge")):
            return "cached", {"_resolved_init_data": resolved_init, **data}
        if not data.get("challenge"):
            raise CdmError(f"remote CDM {self.config.name}: get-request returned no challenge")
        return "challenge", {"_resolved_init_data": resolved_init, **data}

    def decrypt_keyxtractor(
        self,
        session_id: str,
        init_data: str,
        challenge_b64: str,
        license_response: bytes | str,
    ) -> list[str]:
        """Call KeyXtractor ``POST /decrypt-response`` and parse returned content keys."""
        if not session_id:
            raise CdmError(f"remote CDM {self.config.name}: get-request returned no session_id")
        body = {
            "scheme": self.config.resolved_scheme,
            "session_id": session_id,
            "init_data": init_data,
            "license_request": challenge_b64,
            "license_response": _b64_license_response(license_response, self.config.system),
        }
        data = self._keyxtractor_post("decrypt-response", body)
        found = parse_keys_payload(data.get("keys"))
        if not found:
            raise CdmError(
                f"remote CDM {self.config.name}: the license was accepted but no content keys came back"
            )
        return found

    def challenge(self, init_data: str, *, privacy_mode: bool = False) -> bytes:
        if self.config.is_keyxtractor:
            del privacy_mode
            kind, data = self.request_keyxtractor(init_data, get_cached_keys=False)
            if kind != "challenge":
                raise CdmError(
                    f"remote CDM {self.config.name}: get-request did not return a license challenge"
                )
            self.session_id = str(data.get("session_id") or "")
            self._kx_challenge_b64 = str(data.get("challenge") or "")
            self._kx_init_data = str(data.get("_resolved_init_data") or init_data)
            try:
                return base64.b64decode(self._kx_challenge_b64)
            except Exception as exc:  # noqa: BLE001
                raise CdmError(f"remote CDM {self.config.name}: invalid base64 challenge") from exc
        body = {
            "session_id": self.open(),
            "init_data": init_data,
            "privacy_mode": privacy_mode,
        }
        paths = (
            ("get_license_challenge", "get_license_challenge/STREAMING")
            if self.config.system == PLAYREADY
            else ("get_license_challenge/STREAMING", "get_license_challenge")
        )
        data = self._first(paths, body, "challenge")
        raw = data.get("challenge_b64") or data.get("challenge")
        if not raw:
            raise CdmError(f"remote CDM {self.config.name}: no challenge in the answer")
        if data.get("challenge_b64"):
            return base64.b64decode(raw)
        return raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)

    def parse_license(self, response: bytes | str) -> None:
        if self.config.is_keyxtractor:
            self._kx_keys = self.decrypt_keyxtractor(
                self.session_id,
                self._kx_init_data,
                self._kx_challenge_b64,
                response,
            )
            return
        self._post(
            "parse_license",
            {"session_id": self.open(), "license_message": self._license_body(response)},
        )

    def keys(self) -> list[str]:
        if self.config.is_keyxtractor:
            if not self._kx_keys:
                raise CdmError(
                    f"remote CDM {self.config.name}: the license was accepted but no content keys came back"
                )
            return list(self._kx_keys)
        data = self._first(("get_keys", "get_keys/ALL"), {"session_id": self.open()}, "keys")
        found = parse_keys_payload(data.get("keys"))
        if not found:
            raise CdmError(
                f"remote CDM {self.config.name}: the license was accepted but "
                "no content keys came back"
            )
        return found

    def typed_keys(self, *, key_types: Iterable[str] | None = None) -> list[dict[str, str]]:
        """Return parsed keys preserving ``type`` metadata (supports non-CONTENT key types)."""
        if self.config.is_keyxtractor:
            return parse_typed_keys_payload(self._kx_keys, key_types=key_types)
        data = self._first(("get_keys/ALL", "get_keys"), {"session_id": self.open()}, "keys")
        found = parse_typed_keys_payload(data.get("keys"), key_types=key_types)
        if not found:
            raise CdmError(
                f"remote CDM {self.config.name}: the license was accepted but "
                "no matching keys came back"
            )
        return found

    def _license_body(self, response: bytes | str) -> str:
        """PlayReady wants the SOAP text; Widevine wants base64 bytes."""
        if self.config.system != PLAYREADY:
            return _b64(response)
        if isinstance(response, bytes):
            try:
                return response.decode("utf-8")
            except UnicodeDecodeError:
                return base64.b64encode(response).decode("ascii")
        text = str(response)
        if text.lstrip().startswith("<"):
            return text
        # A server that handed back base64 of the XML: unwrap it, because the
        # other end is going to parse it as XML either way.
        try:
            decoded = base64.b64decode(text, validate=True).decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            return text
        return decoded if decoded.lstrip().startswith("<") else text

    # ------------------------------------------------------------ plumbing
    def _get(self, path: str) -> dict[str, Any]:
        return self._request("get", path)

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("post", path, json=body)

    def _first(
        self, paths: tuple[str, ...], body: dict[str, Any], what: str
    ) -> dict[str, Any]:
        """Try each path, treating "not found" as "this server spells it differently"."""
        last: Exception | None = None
        for path in paths:
            try:
                return self._data(self._post(path, body))
            except CdmError as exc:
                last = exc
                if "not found" in str(exc).lower():
                    continue
                raise
        raise CdmError(f"remote CDM {self.config.name}: no endpoint answered for {what} ({last})")

    @staticmethod
    def _origin_key(url: str) -> tuple[str, str, int]:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if scheme == "https" else 80)
        return scheme, host, port

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        url = f"{self.base}/{path}"
        is_keyxtractor = self.config.is_keyxtractor
        disallow_all_redirects = is_keyxtractor or self.config.name.startswith("unidl:")
        req_kwargs = {**kwargs, "allow_redirects": False}

        def clean(value: str) -> str:
            if not is_keyxtractor:
                return value
            return redact(value.replace(self.config.secret, MASK) if self.config.secret else value)

        current_url = url
        response = None
        for _hop in range(3):
            try:
                response = request_with_aia_fallback(
                    self.http,
                    method,
                    current_url,
                    retry_delays=(0.2, 0.5),
                    pre_response_only=(is_keyxtractor or method.upper() not in {"GET", "HEAD"}),
                    timeout=self.config.timeout,
                    **req_kwargs,
                )
            except requests.RequestException as exc:
                if is_keyxtractor:
                    raise CdmError(
                        f"remote CDM {self.config.name}: could not reach {path} ({clean(str(exc))})"
                    ) from None
                raise CdmError(
                    f"remote CDM {self.config.name}: could not reach {current_url} ({exc})"
                ) from exc
            if not (300 <= response.status_code < 400):
                break
            headers = getattr(response, "headers", None) or {}
            location = str(headers.get("Location") or headers.get("location") or "").strip()
            if disallow_all_redirects or not location or _hop >= 2:
                raise CdmError(
                    f"remote CDM {self.config.name}: {path} returned a redirect "
                    f"({response.status_code}); refused to protect credentials"
                )
            target = urljoin(current_url, location)
            orig_scheme, orig_host, orig_port = self._origin_key(current_url)
            tgt_scheme, tgt_host, tgt_port = self._origin_key(target)
            if (
                tgt_scheme not in {"http", "https"}
                or (orig_scheme == "https" and tgt_scheme != "https")
                or tgt_host != orig_host
                or tgt_port != orig_port
                or (method.lower() != "get" and response.status_code not in {307, 308})
            ):
                raise CdmError(
                    f"remote CDM {self.config.name}: {path} refused cross-origin or downgrade "
                    f"redirect ({response.status_code}) to protect credentials"
                )
            current_url = target
        assert response is not None
        resp_headers = getattr(response, "headers", None) or {}
        hdr_ref = str(resp_headers.get("X-UniDL-Ref") or resp_headers.get("x-unidl-ref") or "").strip()
        try:
            payload = response.json()
        except ValueError as exc:
            preview = clean(response.text or "")[:120]
            ref_suffix = f" (ref: {hdr_ref})" if hdr_ref else ""
            raise CdmError(
                f"remote CDM {self.config.name}: {path} answered "
                f"{response.status_code} with something that is not JSON ({preview}){ref_suffix}"
            ) from exc
        if not isinstance(payload, dict):
            raise CdmError(f"remote CDM {self.config.name}: {path} answered with a {type(payload).__name__}")
        if response.status_code >= 400 or not self._ok(payload):
            message = str(
                payload.get("Error")
                or payload.get("error")
                or payload.get("details")
                or payload.get("message")
                or ""
            ).strip()
            ref = str(payload.get("ref") or hdr_ref).strip()
            ref_suffix = f" (ref: {ref})" if ref and ref not in message else ""
            raise CdmError(
                f"remote CDM {self.config.name}: {path} refused "
                f"({response.status_code}{f' - {clean(message)}' if message else ''}){ref_suffix}"
            )
        return payload

    @staticmethod
    def _ok(payload: dict[str, Any]) -> bool:
        status = payload.get("status")
        if status is not None:
            try:
                return int(status) == 200
            except (TypeError, ValueError):
                return str(status).strip().lower() in {"ok", "success"}
        message = str(payload.get("message") or "").strip().lower()
        return message in {"success", "ok"} or message.startswith("successfully")

    @staticmethod
    def _data(payload: dict[str, Any]) -> dict[str, Any]:
        data = payload.get("data")
        return data if isinstance(data, dict) else {}


def _b64(value: bytes | str) -> str:
    if isinstance(value, str):
        try:
            base64.b64decode(value, validate=True)
            return value  # already base64, do not double-encode
        except Exception:  # noqa: BLE001
            value = value.encode("utf-8")
    return base64.b64encode(value).decode("ascii")


def _b64_license_response(response: bytes | str, system: str) -> str:
    """Encode license bytes/XML into base64 for KeyXtractor ``/decrypt-response``."""
    if isinstance(response, bytes):
        return base64.b64encode(response).decode("ascii")
    text = str(response)
    if system == PLAYREADY and "<" in text:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")
    return _b64(text)


# ------------------------------------------------------------- key getters


def _run_keyxtractor_exchange(
    config: RemoteCdmConfig,
    init_data: str,
    transport,
    *,
    system: str,
    certificate: bytes | None = None,
    service: str | None = None,
    required_kids: Iterable[str] | None = None,
    log=None,
) -> list[str]:
    """Run one KeyXtractor exchange, avoiding license POST when cached keys cover the request."""
    wanted = {
        _HEX.sub("", str(kid)).lower()
        for kid in (required_kids or ())
        if len(_HEX.sub("", str(kid))) == 32
    }
    with RemoteCdm(config, log=log) as cdm:
        if certificate:
            cdm.set_service_certificate(certificate)
        cached_map: dict[str, str] = {}
        kind, data = cdm.request_keyxtractor(init_data, service=service)
        if kind == "cached":
            for pair in parse_keys_payload(data.get("cached_keys")):
                kid, _, key = pair.partition(":")
                cached_map.setdefault(kid, key)
            if cached_map and (not wanted or wanted <= set(cached_map)):
                cdm.log(
                    f"remote CDM {config.name}: served {len(cached_map)} cached key(s) from KeyXtractor"
                )
                return [f"{kid}:{key}" for kid, key in cached_map.items()]
            if config.get_cached_keys:
                kind, data = cdm.request_keyxtractor(
                    init_data,
                    service=service,
                    get_cached_keys=False,
                )
                if kind == "cached":
                    for pair in parse_keys_payload(data.get("cached_keys")):
                        kid, _, key = pair.partition(":")
                        cached_map.setdefault(kid, key)
        if kind != "challenge":
            if cached_map:
                return [f"{kid}:{key}" for kid, key in cached_map.items()]
            raise CdmError(
                f"remote CDM {config.name}: KeyXtractor returned cached-keys with no usable keys"
            )
        session_id = str(data.get("session_id") or "")
        challenge_b64 = str(data.get("challenge") or "")
        resolved_init = str(data.get("_resolved_init_data") or init_data)
        raw_challenge = base64.b64decode(challenge_b64)
        challenge_arg = raw_challenge.decode("utf-8", "ignore") if system == PLAYREADY else raw_challenge
        response = transport(challenge_arg)
        if not response:
            raise CdmError("the license server returned an empty response")
        fresh = cdm.decrypt_keyxtractor(session_id, resolved_init, challenge_b64, response)
        merged = dict(cached_map)
        for pair in fresh:
            kid, _, key = pair.partition(":")
            merged.setdefault(kid, key)
        return [f"{kid}:{key}" for kid, key in merged.items()]


def widevine_keys(
    config: RemoteCdmConfig,
    init_data: str,
    transport,
    *,
    certificate: bytes | None = None,
    log=None,
    service: str | None = None,
    required_kids: Iterable[str] | None = None,
) -> list[str]:
    """One Widevine exchange, with the CDM at the other end of a socket."""
    if getattr(config, "is_keyxtractor", False):
        return _run_keyxtractor_exchange(
            config,
            init_data,
            transport,
            system=WIDEVINE,
            certificate=certificate,
            service=service,
            required_kids=required_kids,
            log=log,
        )
    with RemoteCdm(config, log=log, service=service) as cdm:
        cdm.set_service_certificate(certificate)
        challenge = cdm.challenge(init_data, privacy_mode=bool(certificate))
        response = transport(challenge)
        if not response:
            raise CdmError("the license server returned an empty response")
        cdm.parse_license(response)
        return cdm.keys()


def playready_keys(
    config: RemoteCdmConfig,
    init_data: str,
    transport,
    *,
    log=None,
    service: str | None = None,
    required_kids: Iterable[str] | None = None,
    init_pssh: str | None = None,
) -> list[str]:
    """One PlayReady exchange. The challenge is XML, so it is passed as text."""
    if getattr(config, "is_keyxtractor", False):
        return _run_keyxtractor_exchange(
            config,
            init_pssh or init_data,
            transport,
            system=PLAYREADY,
            service=service,
            required_kids=required_kids,
            log=log,
        )
    with RemoteCdm(config, log=log, service=service) as cdm:
        challenge = cdm.challenge(init_data)
        response = transport(challenge.decode("utf-8", "ignore"))
        if not response:
            raise CdmError("the license server returned an empty response")
        cdm.parse_license(response)
        return cdm.keys()


__all__ = [
    "DEFAULT_KEYXTRACTOR_HOST",
    "RemoteCdm",
    "RemoteCdmConfig",
    "parse_entry",
    "parse_keys_payload",
    "parse_service_map",
    "playready_keys",
    "resolve_scheme_info",
    "widevine_keys",
]
