"""Connect UniDL to a standard UniDL Remote CDM & Key Vault server via ``/v1/ping``."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests

from .network import NetworkSession, request_with_aia_fallback
from .remote_service_protocol import RemoteServiceDescriptor

DEFAULT_CLOUD_SERVER_URL = "https://api.unidl.net"
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class CloudConnectError(RuntimeError):
    """Raised when probing or validating a UniDL cloud server fails."""

    def __init__(self, message: str, *, state: str = "unavailable"):
        super().__init__(message)
        self.state = state


@dataclass(frozen=True, slots=True)
class CloudDeviceInfo:
    device_name: str
    system: str
    scheme: str
    security_level: int


@dataclass(frozen=True, slots=True)
class CloudServerStatus:
    base_url: str
    key_prefix: str
    scopes: tuple[str, ...]
    daily_used: int
    daily_limit: int
    daily_remaining: int
    devices: tuple[CloudDeviceInfo, ...]
    services_endpoint: str = ""
    services: tuple[dict[str, Any], ...] = ()
    services_present: bool = False
    custom_drm_endpoint: str = ""
    drm_systems: tuple[dict[str, Any], ...] = ()
    drm_systems_present: bool = False
    tier: str = ""
    vault_manual_submit: bool | None = None

    @property
    def host_label(self) -> str:
        return urlparse(self.base_url).netloc or self.base_url


def normalize_cloud_server_url(raw: str, *, require_https: bool = True) -> str:
    """Normalize a UniDL server base URL and strip accidental endpoint suffixes.

    Official Remote UniDL endpoints enforce HTTPS by default so API keys are
    never transmitted over plaintext HTTP. Self-hosted callers may opt out
    explicitly via ``require_https=False``.
    """
    text = str(raw or "").strip().rstrip("/")
    for suffix in ("/v1/ping", "/cdm", "/vault"):
        if text.lower().endswith(suffix):
            text = text[: -len(suffix)].rstrip("/")
    try:
        parsed = urlparse(text)
        _ = parsed.port
    except ValueError as exc:
        raise CloudConnectError("Invalid server address") from exc
    if (
        not parsed.hostname or parsed.username is not None or "?" in text or "#" in text
        or "\\" in text or any(ord(c) < 33 or c.isspace() for c in text)
    ):
        raise CloudConnectError("Expected a server URL without credentials, query or fragment")
    allowed_schemes = {"https"} if require_https else {"http", "https"}
    if parsed.scheme not in allowed_schemes or not parsed.netloc:
        if require_https:
            raise CloudConnectError("Official UniDL cloud endpoint must use https://")
        raise CloudConnectError("Server URL must start with http:// or https://")
    return text


def probe_cloud_server(
    server_url: str,
    api_key: str,
    *,
    timeout: float = 15.0,
    require_https: bool = True,
) -> CloudServerStatus:
    """Call ``GET {base}/v1/ping`` to verify credentials, quota, and available devices."""
    base = normalize_cloud_server_url(server_url, require_https=require_https)
    token = str(api_key or "").strip()
    if not token:
        raise CloudConnectError("API key is required")

    session = NetworkSession()
    session.trust_env = False
    try:
        response = request_with_aia_fallback(
            session,
            "GET",
            f"{base}/v1/ping",
            retry_delays=(0.2, 0.5),
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "unidl",
            },
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise CloudConnectError("Could not reach server", state="offline") from exc
    finally:
        close = getattr(session, "close", None)
        if callable(close):
            close()

    if 300 <= response.status_code < 400:
        raise CloudConnectError(
            f"Server returned redirect ({response.status_code}); refused to protect API key"
        )
    if response.status_code == 401:
        raise CloudConnectError("API key was rejected (401 Unauthorized)", state="expired")
    if response.status_code == 403:
        raise CloudConnectError("Access denied (403 Forbidden)", state="denied")
    if response.status_code == 429:
        raise CloudConnectError("Rate limit or daily quota reached (429)", state="limited")
    if response.status_code >= 400:
        raise CloudConnectError(f"Server returned HTTP {response.status_code}")

    try:
        payload = response.json()
    except ValueError as exc:
        raise CloudConnectError("Server did not return valid JSON from /v1/ping") from exc

    if not isinstance(payload, dict) or str(payload.get("status") or "").lower() != "ok":
        raise CloudConnectError("Unexpected response format from /v1/ping")

    for field in ("devices", "scopes"):
        if payload.get(field) is not None and not isinstance(payload[field], list):
            raise CloudConnectError(f"Invalid {field} in server response")
    scopes = tuple(
        str(item).strip().lower()
        for item in (payload.get("scopes") or ())
        if str(item).strip()
    )
    devices: list[CloudDeviceInfo] = []
    for raw_dev in payload.get("devices") or ():
        if not isinstance(raw_dev, dict):
            continue
        name = str(raw_dev.get("device_name") or "").strip()
        system = str(raw_dev.get("system") or "widevine").strip().lower()
        if not name:
            continue
        try:
            sec_level = int(raw_dev.get("security_level") or (2000 if system == "playready" else 3))
        except (TypeError, ValueError):
            sec_level = 2000 if system == "playready" else 3
        devices.append(
            CloudDeviceInfo(
                device_name=name,
                system=system,
                scheme=str(raw_dev.get("scheme") or "").strip(),
                security_level=sec_level,
            )
        )

    def counter(name: str, default: int = 0) -> int:
        value = payload.get(name)
        if value is None:
            return default
        try:
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                raise ValueError
            return int(value)
        except ValueError as exc:
            raise CloudConnectError(f"Invalid quota field: {name}") from exc

    daily_used = counter("daily_used")
    daily_limit = counter("daily_limit")
    daily_remaining = counter("daily_remaining", max(0, daily_limit - daily_used))

    services_endpoint = ""
    custom_drm_endpoint = ""
    raw_endpoints = payload.get("endpoints")
    if isinstance(raw_endpoints, dict):
        raw_svc_ep = str(raw_endpoints.get("services") or "").strip()
        if raw_svc_ep:
            try:
                services_endpoint = normalize_cloud_server_url(
                    raw_svc_ep, require_https=require_https
                )
            except CloudConnectError:
                services_endpoint = ""
        raw_drm_ep = str(raw_endpoints.get("custom_drm") or "").strip()
        if raw_drm_ep:
            for suffix in ("/v1/drm",):
                if raw_drm_ep.lower().endswith(suffix):
                    raw_drm_ep = raw_drm_ep[: -len(suffix)].rstrip("/")
            try:
                custom_drm_endpoint = normalize_cloud_server_url(
                    raw_drm_ep, require_https=require_https
                )
            except CloudConnectError:
                custom_drm_endpoint = ""

    raw_services = payload.get("services")
    services: list[dict[str, Any]] = []
    if isinstance(raw_services, list):
        for item in raw_services:
            if isinstance(item, dict) and RemoteServiceDescriptor.from_dict(item) is not None:
                services.append(dict(item))
        if raw_services and not services:
            # A nonempty but unusable list is not an authoritative revocation.
            # Keep the last usable endpoint and catalog while refreshing quota.
            services_endpoint = ""

    raw_drm_systems = payload.get("drm_systems")
    drm_systems: list[dict[str, Any]] = []
    if isinstance(raw_drm_systems, list):
        for item in raw_drm_systems:
            if isinstance(item, dict) and str(item.get("system") or "").strip():
                drm_systems.append(dict(item))

    raw_tier = str(payload.get("tier") or "").strip().lower()
    raw_manual = payload.get("vault_manual_submit")
    vault_manual_submit: bool | None
    if isinstance(raw_manual, bool):
        vault_manual_submit = raw_manual
    elif isinstance(raw_manual, str) and raw_manual.strip().lower() in {"true", "1", "yes"}:
        vault_manual_submit = True
    elif isinstance(raw_manual, str) and raw_manual.strip().lower() in {"false", "0", "no"}:
        vault_manual_submit = False
    else:
        vault_manual_submit = None

    return CloudServerStatus(
        base_url=base,
        key_prefix=str(payload.get("key_prefix") or "").strip(),
        scopes=scopes,
        daily_used=daily_used,
        daily_limit=daily_limit,
        daily_remaining=daily_remaining,
        devices=tuple(devices),
        services_endpoint=services_endpoint,
        services=tuple(services),
        services_present=isinstance(raw_services, list) and (not raw_services or bool(services)),
        custom_drm_endpoint=custom_drm_endpoint,
        drm_systems=tuple(drm_systems),
        drm_systems_present="drm_systems" in payload and isinstance(raw_drm_systems, list),
        tier=raw_tier,
        vault_manual_submit=vault_manual_submit,
    )


def _vault_name_for_host(base_url: str) -> str:
    host = (urlparse(base_url).hostname or "unidl").lower()
    if host.startswith("api."):
        host = host[4:]
    slug = _SLUG_RE.sub("_", host.split(".")[0]).strip("_") or "unidl"
    return f"{slug}_vault"


def build_cloud_resources(
    status: CloudServerStatus,
    api_key: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Build standard ``serve`` Remote CDM entries and an ``API`` Key Vault entry."""
    base = status.base_url.rstrip("/")
    token = str(api_key or "").strip()
    cdms: list[dict[str, Any]] = []
    for dev in status.devices:
        cdms.append(
            {
                "name": dev.device_name,
                "type": "serve",
                "system": dev.system,
                "device_name": dev.device_name,
                "security_level": dev.security_level,
                "host": f"{base}/cdm",
                "secret": token,
                "enabled": True,
            }
        )

    scope_set = set(status.scopes)
    vault_entry: dict[str, Any] | None = None
    if "admin" in scope_set or "vault:read" in scope_set:
        can_push = bool({"admin", "vault:submit", "vault:trusted"} & scope_set)
        vault_entry = {
            "name": _vault_name_for_host(base),
            "type": "api",
            "uri": f"{base}/vault",
            "token": token,
            "no_push": not can_push,
            "enabled": True,
        }
    return cdms, vault_entry


def merge_cloud_resources(
    existing_cdms: list[dict[str, Any]],
    existing_vaults: list[dict[str, Any]],
    status: CloudServerStatus,
    api_key: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, bool]:
    """Upsert discovered Remote CDMs and Key Vault into existing YAML lists."""
    new_cdms, new_vault = build_cloud_resources(status, api_key)

    merged_cdms = [dict(item) for item in existing_cdms]
    for entry in new_cdms:
        wanted = str(entry.get("name") or "").casefold()
        idx = next(
            (i for i, cur in enumerate(merged_cdms) if str(cur.get("name") or "").casefold() == wanted),
            None,
        )
        if idx is None:
            merged_cdms.append(entry)
        else:
            merged_cdms[idx] = entry

    merged_vaults = [dict(item) for item in existing_vaults]
    vault_synced = False
    if new_vault is not None:
        if not merged_vaults:
            merged_vaults.append({"type": "sqlite", "name": "local"})
        wanted = str(new_vault.get("name") or "").casefold()
        idx = next(
            (i for i, cur in enumerate(merged_vaults) if str(cur.get("name") or "").casefold() == wanted),
            None,
        )
        if idx is None:
            merged_vaults.append(new_vault)
        else:
            merged_vaults[idx] = new_vault
        vault_synced = True

    return merged_cdms, merged_vaults, len(new_cdms), vault_synced
