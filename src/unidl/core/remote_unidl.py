"""Dedicated configuration and runtime synthesis for the official Remote UniDL API.

Kept strictly separate from user-defined ``remote_cdm`` and ``key_vaults`` entries
so activating, switching keys, tweaking, or disconnecting Remote UniDL never
mutates a user's own custom remote endpoints.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from .cloud_connect import (
    DEFAULT_CLOUD_SERVER_URL,
    CloudConnectError,
    CloudDeviceInfo,
    CloudServerStatus,
    normalize_cloud_server_url,
)
from .remote_service_protocol import validated_setting_specs

DEFAULT_REMOTE_UNIDL_ENDPOINT = DEFAULT_CLOUD_SERVER_URL
DEFAULT_REMOTE_UNIDL_SERVICES_ENDPOINT = "https://svc.unidl.net"
DEFAULT_REMOTE_UNIDL_PORTAL = "https://app.unidl.net"
_LEGACY_OFFICIAL_ENDPOINTS: dict[str, str] = {
    "https://api.unidlapp.com": DEFAULT_REMOTE_UNIDL_ENDPOINT,
    "https://svc.unidlapp.com": DEFAULT_REMOTE_UNIDL_SERVICES_ENDPOINT,
}
REMOTE_UNIDL_VAULT_NAME = "remote_unidl"
REMOTE_UNIDL_CDM_PREFIX = "unidl:"

VAULT_PRIORITIES = ("after_local", "before_local", "fallback")
SERVICE_PRIORITIES = ("local_first", "remote_first", "ask")
SERVICE_REFRESH_INTERVALS = (0, 15, 30, 60, 360, 720, 1440)
LOW_QUOTA_WARN_PCTS = (0, 5, 10, 20)


@dataclass(frozen=True, slots=True)
class CdmTierSpec:
    """Declarative specification for one Remote UniDL CDM security tier."""

    key: str
    system: str  # "widevine" | "playready"
    supported: bool
    default_enabled: bool
    label_key: str
    default_label: str
    help_key: str
    default_help: str


CDM_TIER_SPECS: tuple[CdmTierSpec, ...] = (
    CdmTierSpec(
        key="chrome_l3",
        system="widevine",
        supported=True,
        default_enabled=True,
        label_key="remote_unidl.cdm.tier.chrome_l3",
        default_label="Widevine Chrome L3",
        help_key="remote_unidl.cdm.tier.chrome_l3_help",
        default_help="Use Remote UniDL Widevine ChromeCDM L3 devices.",
    ),
    CdmTierSpec(
        key="android_l3",
        system="widevine",
        supported=True,
        default_enabled=True,
        label_key="remote_unidl.cdm.tier.android_l3",
        default_label="Widevine L3",
        help_key="remote_unidl.cdm.tier.android_l3_help",
        default_help="Use Remote UniDL standard Widevine L3 devices.",
    ),
    CdmTierSpec(
        key="widevine_l2",
        system="widevine",
        supported=False,
        default_enabled=False,
        label_key="remote_unidl.cdm.tier.widevine_l2",
        default_label="Widevine L2",
        help_key="remote_unidl.cdm.tier.widevine_l2_help",
        default_help="Reserved interface — Widevine L2 CDMs are currently revoked and unavailable.",
    ),
    CdmTierSpec(
        key="widevine_l1",
        system="widevine",
        supported=False,
        default_enabled=False,
        label_key="remote_unidl.cdm.tier.widevine_l1",
        default_label="Widevine L1",
        help_key="remote_unidl.cdm.tier.widevine_l1_help",
        default_help="Reserved interface — Widevine L1 CDMs are currently revoked and unavailable.",
    ),
    CdmTierSpec(
        key="playready_sl2000",
        system="playready",
        supported=True,
        default_enabled=True,
        label_key="remote_unidl.cdm.tier.playready_sl2000",
        default_label="PlayReady SL2000",
        help_key="remote_unidl.cdm.tier.playready_sl2000_help",
        default_help="Use Remote UniDL PlayReady SL2000 devices.",
    ),
    CdmTierSpec(
        key="playready_sl3000",
        system="playready",
        supported=True,
        default_enabled=True,
        label_key="remote_unidl.cdm.tier.playready_sl3000",
        default_label="PlayReady SL3000",
        help_key="remote_unidl.cdm.tier.playready_sl3000_help",
        default_help="Use Remote UniDL PlayReady SL3000 devices.",
    ),
)

CDM_TIER_BY_KEY: dict[str, CdmTierSpec] = {spec.key: spec for spec in CDM_TIER_SPECS}


def default_cdm_tiers() -> dict[str, bool]:
    return {spec.key: (spec.default_enabled and spec.supported) for spec in CDM_TIER_SPECS}


def _bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
    return bool(value)


def _opt_bool(value: object) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"1", "true", "yes", "on", "enabled"}:
            return True
        if low in {"0", "false", "no", "off", "disabled"}:
            return False
        return None
    return bool(value)


def _float(value: object, default: float, *, low: float = 1.0, high: float = 300.0) -> float:
    if value in (None, ""):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if parsed != parsed or parsed <= 0:
        return default
    return max(low, min(high, parsed))


def _int(value: object, default: int, *, low: int = 0, high: int = 100) -> int:
    if value in (None, ""):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(low, min(high, parsed))


def _quota_fields(account: Mapping[str, Any]) -> dict[str, int]:
    """Cached counters are advisory. An invalid counter must not block startup."""
    return {
        key: _int(account.get(key), 0, low=-1, high=2**63 - 1)
        for key in ("daily_limit", "daily_used", "daily_remaining")
    }


def _safe_https_endpoint(raw: object) -> str:
    text = str(raw or DEFAULT_REMOTE_UNIDL_ENDPOINT).strip()
    try:
        normalized = normalize_cloud_server_url(text, require_https=True)
    except (ValueError, CloudConnectError):
        return ""
    return _LEGACY_OFFICIAL_ENDPOINTS.get(normalized.lower(), normalized)


def _parse_discovered_devices(raw_items: object) -> list[dict[str, Any]]:
    discovered: list[dict[str, Any]] = []
    if not isinstance(raw_items, (list, tuple)):
        return discovered
    for item in raw_items:
        if isinstance(item, Mapping) and str(item.get("device_name") or "").strip():
            discovered.append(
                {
                    "device_name": str(item.get("device_name")).strip(),
                    "system": str(item.get("system") or "widevine").strip().lower(),
                    "scheme": str(item.get("scheme") or "").strip(),
                    "security_level": _int(item.get("security_level"), 0, low=0, high=65535),
                }
            )
    return discovered


def _parse_discovered_services(raw_items: object) -> list[dict[str, Any]]:
    discovered: list[dict[str, Any]] = []
    if not isinstance(raw_items, (list, tuple)):
        return discovered
    for item in raw_items:
        if isinstance(item, Mapping) and str(item.get("id") or "").strip():
            row = dict(item)
            if "setting_specs" in row:
                row["setting_specs"] = list(validated_setting_specs(row["setting_specs"]))
            discovered.append(row)
    return discovered


def _parse_discovered_drm_systems(raw_items: object) -> list[dict[str, Any]]:
    discovered: list[dict[str, Any]] = []
    if not isinstance(raw_items, (list, tuple)):
        return discovered
    for item in raw_items:
        if isinstance(item, Mapping) and str(item.get("system") or "").strip():
            discovered.append(dict(item))
    return discovered


def _clean_id_list(raw_items: object) -> list[str]:
    if not isinstance(raw_items, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        sid = str(item or "").strip().lower()
        if sid and sid not in seen:
            seen.add(sid)
            out.append(sid)
    return out


_VAULT_WRITE_SCOPES = frozenset({"admin", "vault:submit", "vault:trusted"})
_MANUAL_VAULT_TIERS = frozenset({"standard", "vip", "admin"})


def _scopes_allow_vault_write(scopes: Iterable[str] | None) -> bool:
    return bool(
        _VAULT_WRITE_SCOPES
        & {str(s).strip().lower() for s in (scopes or ()) if str(s).strip()}
    )


def _mask_secret(api_key: str) -> str:
    key = api_key.strip()
    return "••••" + (key[-4:] if len(key) > 8 else "") if key else ""


@dataclass
class RemoteUniDLKeyProfile:
    """One saved Remote UniDL API key entry (official or custom HTTPS endpoint)."""

    id: str = ""
    label: str = ""
    endpoint: str = DEFAULT_REMOTE_UNIDL_ENDPOINT
    api_key: str = field(default="", repr=False)
    enabled: bool = True
    auto_submit: bool = False
    auto_submit_explicit: bool = False
    disabled_services: list[str] = field(default_factory=list)
    cookie_read_allowed: list[str] = field(default_factory=list)
    # Rotate the storage namespace without changing the UI's stable key id.
    service_instance: str = ""
    verification: str = "saved"
    verified_at: int = 0
    key_prefix: str = ""
    account_tier: str = ""
    vault_manual_submit: bool | None = None
    scopes: list[str] = field(default_factory=list)
    daily_used: int = 0
    daily_limit: int = 0
    daily_remaining: int = 0
    discovered_devices: list[dict[str, Any]] = field(default_factory=list)
    services_endpoint: str = ""
    discovered_services: list[dict[str, Any]] = field(default_factory=list)
    services_synced_at: int = 0
    custom_drm_endpoint: str = ""
    discovered_drm_systems: list[dict[str, Any]] = field(default_factory=list)

    @property
    def endpoint_host(self) -> str:
        return urlparse(self.endpoint or DEFAULT_REMOTE_UNIDL_ENDPOINT).netloc or self.endpoint

    @property
    def is_custom_endpoint(self) -> bool:
        return _safe_https_endpoint(self.endpoint) != DEFAULT_REMOTE_UNIDL_ENDPOINT

    def masked_key(self) -> str:
        return _mask_secret(self.api_key)

    @property
    def effective_services_endpoint(self) -> str:
        if self.services_endpoint:
            return self.services_endpoint
        if _safe_https_endpoint(self.endpoint) == DEFAULT_REMOTE_UNIDL_ENDPOINT:
            return DEFAULT_REMOTE_UNIDL_SERVICES_ENDPOINT
        return _safe_https_endpoint(self.endpoint)

    def service_enabled(self, service_id: str) -> bool:
        return str(service_id or "").strip().lower() not in set(self.disabled_services)

    def set_service_enabled(self, service_id: str, enabled: bool) -> None:
        sid = str(service_id or "").strip().lower()
        if not sid:
            return
        cur = [s for s in self.disabled_services if s != sid]
        if not enabled:
            cur.append(sid)
        self.disabled_services = cur

    def cookie_read_enabled(self, service_id: str) -> bool:
        return str(service_id or "").strip().lower() in set(self.cookie_read_allowed)

    def set_cookie_read_enabled(self, service_id: str, allowed: bool) -> None:
        sid = str(service_id or "").strip().lower()
        if not sid:
            return
        cur = [s for s in self.cookie_read_allowed if s != sid]
        if allowed:
            cur.append(sid)
        self.cookie_read_allowed = cur

    def scope_summary(self) -> str:
        scopes = {s.strip().lower() for s in self.scopes if str(s).strip()}
        if not scopes:
            return ""
        if "admin" in scopes:
            return "Admin"
        tags: list[str] = []
        if "cdm:l3" in scopes:
            tags.append("L3")
        if "cdm:sl2" in scopes or "cdm:sl2000" in scopes:
            tags.append("SL2")
        if "cdm:sl3" in scopes or "cdm:sl3000" in scopes:
            tags.append("SL3")
        if {"vault:submit", "vault:trusted"} & scopes:
            tags.append("Vault R/W")
        elif "vault:read" in scopes:
            tags.append("Vault R")
        return " · ".join(tags) if tags else ", ".join(sorted(scopes)[:3])

    def is_low_quota(self, warn_pct: int) -> bool:
        if warn_pct <= 0 or self.daily_limit <= 0:
            return False
        pct = (max(0, self.daily_remaining) * 100.0) / float(self.daily_limit)
        return pct <= float(warn_pct)


@dataclass
class RemoteUniDLConfig:
    """Normalized representation of the ``remote_unidl`` YAML section."""

    endpoint: str = DEFAULT_REMOTE_UNIDL_ENDPOINT
    api_key: str = field(default="", repr=False)
    activated: bool = False
    disconnected: bool = False

    # Multi-key profiles (single active key switched cleanly by active_key_id)
    keys: list[RemoteUniDLKeyProfile] = field(default_factory=list)
    active_key_id: str = ""
    key_low_quota_warn_pct: int = 10
    key_auto_refresh_on_open: bool = False

    # CDM settings
    cdm_enabled: bool = True
    cdm_tiers: dict[str, bool] = field(default_factory=default_cdm_tiers)
    cdm_timeout: float = 30.0
    discovered_devices: list[dict[str, Any]] = field(default_factory=list)

    # Custom Remote DRM settings (URDP v1 — FairPlay, reserved Nagra, etc.)
    custom_drm_enabled: bool = True
    custom_drm_endpoint: str = ""
    discovered_drm_systems: list[dict[str, Any]] = field(default_factory=list)
    disabled_drm_systems: list[str] = field(default_factory=list)

    # Vault settings
    vault_enabled: bool = True
    vault_auto_lookup: bool = True
    vault_auto_submit: bool = False
    vault_backfill_local: bool = True
    vault_priority: str = "after_local"
    vault_timeout: float = 15.0

    # Services settings (URSP v1 Remote UniDL Services)
    services_enabled: bool = True
    services_endpoint: str = ""
    services_refresh_minutes: int = 720
    services_timeout: float = 30.0
    services_priority: str = "local_first"
    services_synced_at: int = 0
    discovered_services: list[dict[str, Any]] = field(default_factory=list)
    disabled_services: list[str] = field(default_factory=list)
    cookie_read_allowed: list[str] = field(default_factory=list)

    # Cached account metadata from last /v1/ping (mirrors active key)
    key_prefix: str = ""
    account_tier: str = ""
    vault_manual_submit: bool | None = None
    scopes: list[str] = field(default_factory=list)
    daily_used: int = 0
    daily_limit: int = 0
    daily_remaining: int = 0

    @property
    def is_active(self) -> bool:
        return bool(self.activated and self.api_key.strip())

    @property
    def connection_state(self) -> str:
        current = active_key_profile(self)
        if not current or self.disconnected:
            return "disconnected"
        return current.verification

    @property
    def scope_set(self) -> set[str]:
        return {s.strip().lower() for s in self.scopes if str(s).strip()}

    @property
    def has_vault_read(self) -> bool:
        if not self.scopes:
            return True
        return bool({"admin", "vault:read"} & self.scope_set)

    @property
    def can_vault_write(self) -> bool:
        return _scopes_allow_vault_write(self.scopes)

    @property
    def can_manual_vault_write(self) -> bool:
        return allows_manual_vault_write(self)

    @property
    def active_key_label(self) -> str:
        active = active_key_profile(self)
        return active.label if active is not None else ""

    def is_low_quota(self) -> bool:
        if self.key_low_quota_warn_pct <= 0 or self.daily_limit <= 0:
            return False
        pct = (max(0, self.daily_remaining) * 100.0) / float(self.daily_limit)
        return pct <= float(self.key_low_quota_warn_pct)

    def tier_enabled(self, tier_key: str) -> bool:
        spec = CDM_TIER_BY_KEY.get(tier_key)
        if spec is None or not spec.supported:
            return False
        return bool(self.cdm_tiers.get(tier_key, spec.default_enabled))

    def set_tier_enabled(self, tier_key: str, enabled: bool) -> bool:
        spec = CDM_TIER_BY_KEY.get(tier_key)
        if spec is None or not spec.supported:
            return False
        self.cdm_tiers[tier_key] = bool(enabled)
        return True

    def masked_key(self) -> str:
        return _mask_secret(self.api_key)

    @property
    def effective_services_endpoint(self) -> str:
        if self.services_endpoint:
            return self.services_endpoint
        if _safe_https_endpoint(self.endpoint) == DEFAULT_REMOTE_UNIDL_ENDPOINT:
            return DEFAULT_REMOTE_UNIDL_SERVICES_ENDPOINT
        return _safe_https_endpoint(self.endpoint)

    def service_enabled(self, service_id: str) -> bool:
        return str(service_id or "").strip().lower() not in set(self.disabled_services)

    def set_service_enabled(self, service_id: str, enabled: bool) -> None:
        sid = str(service_id or "").strip().lower()
        if not sid:
            return
        cur = [s for s in self.disabled_services if s != sid]
        if not enabled:
            cur.append(sid)
        self.disabled_services = cur

    def cookie_read_enabled(self, service_id: str) -> bool:
        return str(service_id or "").strip().lower() in set(self.cookie_read_allowed)

    def set_cookie_read_enabled(self, service_id: str, allowed: bool) -> None:
        sid = str(service_id or "").strip().lower()
        if not sid:
            return
        cur = [s for s in self.cookie_read_allowed if s != sid]
        if allowed:
            cur.append(sid)
        self.cookie_read_allowed = cur

    @property
    def effective_custom_drm_endpoint(self) -> str:
        if self.custom_drm_endpoint:
            return self.custom_drm_endpoint
        return _safe_https_endpoint(self.endpoint)

    def custom_drm_system_enabled(self, system: str) -> bool:
        clean = str(system or "").strip().lower()
        if not clean or not self.custom_drm_enabled:
            return False
        return clean not in set(self.disabled_drm_systems)

    def set_custom_drm_system_enabled(self, system: str, enabled: bool) -> None:
        clean = str(system or "").strip().lower()
        if not clean:
            return
        cur = [s for s in self.disabled_drm_systems if s != clean]
        if not enabled:
            cur.append(clean)
        self.disabled_drm_systems = cur


def active_key_profile(cfg: RemoteUniDLConfig) -> RemoteUniDLKeyProfile | None:
    """Return the currently active enabled key profile, if any."""
    if not cfg.keys:
        return None
    if cfg.active_key_id:
        for profile in cfg.keys:
            if profile.id == cfg.active_key_id and profile.enabled and profile.api_key.strip():
                return profile
    for profile in cfg.keys:
        if profile.enabled and profile.api_key.strip():
            return profile
    return None


def find_key_profile(cfg: RemoteUniDLConfig, key_id: str) -> RemoteUniDLKeyProfile | None:
    """Look up a saved key profile by ID."""
    for profile in cfg.keys:
        if profile.id == key_id:
            return profile
    return None


def enabled_key_count(cfg: RemoteUniDLConfig) -> int:
    """Count saved keys that are currently enabled and have a non-empty token."""
    return sum(1 for p in cfg.keys if p.enabled and p.api_key.strip())


def sync_active_fields(cfg: RemoteUniDLConfig, *, select: str | None = None) -> RemoteUniDLConfig:
    """Mirror the currently active enabled key profile onto top-level ``cfg`` fields."""
    if not cfg.keys:
        return cfg
    # Per-credential submission preference belongs to one credential, never to the server selected next.
    previous = find_key_profile(cfg, cfg.active_key_id)
    if previous:
        if previous.auto_submit != cfg.vault_auto_submit:
            previous.auto_submit_explicit = True
        previous.auto_submit = cfg.vault_auto_submit
        previous.disabled_services = list(cfg.disabled_services)
        previous.cookie_read_allowed = list(cfg.cookie_read_allowed)
    if select:
        cfg.active_key_id = select
    active = active_key_profile(cfg)
    cfg.vault_auto_submit = bool(active and active.auto_submit)
    cfg.disabled_services = list(active.disabled_services) if active else []
    cfg.cookie_read_allowed = list(active.cookie_read_allowed) if active else []
    if active is None:
        cfg.active_key_id = ""
        cfg.activated = False
        cfg.api_key = ""
        cfg.key_prefix = ""
        cfg.account_tier = ""
        cfg.vault_manual_submit = None
        cfg.scopes = []
        cfg.daily_used = 0
        cfg.daily_limit = 0
        cfg.daily_remaining = 0
        cfg.discovered_devices = []
        cfg.services_endpoint = ""
        cfg.discovered_services = []
        cfg.services_synced_at = 0
        cfg.custom_drm_endpoint = ""
        cfg.discovered_drm_systems = []
        return cfg

    cfg.active_key_id = active.id
    cfg.endpoint = _safe_https_endpoint(active.endpoint) if not cfg.disconnected else DEFAULT_REMOTE_UNIDL_ENDPOINT
    cfg.activated = bool(cfg.endpoint) and not cfg.disconnected and active.verification not in {"expired", "denied"}
    cfg.api_key = active.api_key.strip() if cfg.activated else ""
    cfg.key_prefix = active.key_prefix
    cfg.account_tier = str(active.account_tier or "").strip().lower()
    cfg.vault_manual_submit = active.vault_manual_submit
    cfg.scopes = list(active.scopes)
    cfg.daily_used = int(active.daily_used)
    cfg.daily_limit = int(active.daily_limit)
    cfg.daily_remaining = int(active.daily_remaining)
    cfg.discovered_devices = [dict(dev) for dev in active.discovered_devices]
    cfg.services_endpoint = _safe_https_endpoint(active.services_endpoint) if active.services_endpoint else ""
    cfg.discovered_services = [dict(svc) for svc in active.discovered_services]
    cfg.services_synced_at = int(active.services_synced_at or 0)
    cfg.custom_drm_endpoint = _safe_https_endpoint(active.custom_drm_endpoint) if active.custom_drm_endpoint else ""
    cfg.discovered_drm_systems = [dict(s) for s in active.discovered_drm_systems]
    return cfg


def classify_device_tier(device: Mapping[str, Any] | CloudDeviceInfo) -> str:
    """Map one server-advertised CDM device into a canonical Remote UniDL tier key."""
    if isinstance(device, CloudDeviceInfo):
        system = device.system.strip().lower()
        scheme = device.scheme.strip().lower()
        level = int(device.security_level or 0)
    else:
        system = str(device.get("system") or "widevine").strip().lower()
        scheme = str(device.get("scheme") or "").strip().lower()
        try:
            level = int(device.get("security_level") or 0)
        except (TypeError, ValueError):
            level = 0

    if system == "playready" or scheme in {"sl2", "sl3", "sl2000", "sl3000"} or level >= 1000:
        if scheme in {"sl3", "sl3000"} or level >= 3000:
            return "playready_sl3000"
        return "playready_sl2000"

    if scheme == "l1" or level == 1:
        return "widevine_l1"
    if scheme == "l2" or level == 2:
        return "widevine_l2"
    if scheme in {"chromecdm", "chrome_l3", "chrome"}:
        return "chrome_l3"
    return "android_l3"


def _parse_key_profiles(raw_keys: object) -> list[RemoteUniDLKeyProfile]:
    profiles: list[RemoteUniDLKeyProfile] = []
    if not isinstance(raw_keys, list):
        return profiles
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_keys):
        if not isinstance(item, Mapping):
            continue
        api_key = str(item.get("api_key") or "").strip()
        endpoint = _safe_https_endpoint(item.get("endpoint"))
        if not api_key or not endpoint:
            # Never redirect a credential from a malformed server to the official host.
            continue
        raw_id = str(item.get("id") or "").strip()
        if not raw_id or raw_id in seen_ids:
            raw_id = f"key_{idx + 1}_{secrets.token_hex(3)}"
        seen_ids.add(raw_id)
        label = str(item.get("label") or "").strip() or (
            "Default" if idx == 0 else f"Key {idx + 1}"
        )
        scopes = _clean_id_list(item.get("scopes"))
        can_write = _scopes_allow_vault_write(scopes)
        explicit_submit = _bool(item.get("auto_submit_explicit"), False)
        raw_auto_submit = item.get("auto_submit")
        if explicit_submit:
            profile_auto_submit = _bool(raw_auto_submit, can_write) and can_write
        elif can_write:
            # Accounts with write scope default to auto-submitting unless the user
            # explicitly opted out (auto_submit_explicit=True).
            profile_auto_submit = True
        else:
            profile_auto_submit = False
        profiles.append(
            RemoteUniDLKeyProfile(
                id=raw_id,
                label=label[:64],
                endpoint=endpoint,
                auto_submit=profile_auto_submit,
                auto_submit_explicit=explicit_submit,
                disabled_services=_clean_id_list(item.get("disabled_services")),
                cookie_read_allowed=_clean_id_list(item.get("cookie_read_allowed")),
                service_instance=str(item.get("service_instance") or ""),
                verification=str(item.get("verification") or "saved"),
                verified_at=_int(item.get("verified_at"), 0, low=0, high=253402300799),
                api_key=api_key,
                enabled=_bool(item.get("enabled"), True),
                key_prefix=str(item.get("key_prefix") or "").strip(),
                account_tier=str(item.get("account_tier") or item.get("tier") or "").strip().lower(),
                vault_manual_submit=_opt_bool(item.get("vault_manual_submit")),
                scopes=scopes,
                **_quota_fields(item),
                discovered_devices=_parse_discovered_devices(item.get("discovered_devices")),
                services_endpoint=_safe_https_endpoint(item.get("services_endpoint"))
                if item.get("services_endpoint")
                else "",
                discovered_services=_parse_discovered_services(item.get("discovered_services")),
                services_synced_at=_int(item.get("services_synced_at"), 0, low=0, high=253402300799),
                custom_drm_endpoint=_safe_https_endpoint(item.get("custom_drm_endpoint"))
                if item.get("custom_drm_endpoint")
                else "",
                discovered_drm_systems=_parse_discovered_drm_systems(item.get("discovered_drm_systems")),
            )
        )
    return profiles


def load_remote_unidl(raw_root: Mapping[str, Any] | None) -> RemoteUniDLConfig:
    """Parse ``remote_unidl`` from root ``unidl.yaml`` dict with safe defaults and migration."""
    section = raw_root.get("remote_unidl") if isinstance(raw_root, Mapping) else None
    if not isinstance(section, Mapping):
        return RemoteUniDLConfig()

    endpoint = _safe_https_endpoint(section.get("endpoint"))
    api_key = str(section.get("api_key") or "").strip() if endpoint and not section.get("keys") else ""
    activated = _bool(section.get("activated"), bool(api_key)) and bool(api_key)

    cdm_sec = section.get("cdm") if isinstance(section.get("cdm"), Mapping) else {}
    raw_tiers = cdm_sec.get("tiers") if isinstance(cdm_sec.get("tiers"), Mapping) else {}
    tiers = default_cdm_tiers()
    for spec in CDM_TIER_SPECS:
        if spec.supported and spec.key in raw_tiers:
            tiers[spec.key] = _bool(raw_tiers.get(spec.key), spec.default_enabled)
        elif not spec.supported:
            tiers[spec.key] = False

    discovered = _parse_discovered_devices(cdm_sec.get("discovered_devices"))
    custom_drm_sec = section.get("custom_drm") if isinstance(section.get("custom_drm"), Mapping) else {}
    custom_drm_ep_raw = str(custom_drm_sec.get("endpoint") or "").strip()
    custom_drm_ep = _safe_https_endpoint(custom_drm_ep_raw) if custom_drm_ep_raw else ""
    custom_drm_discovered = _parse_discovered_drm_systems(custom_drm_sec.get("discovered_systems"))
    custom_drm_disabled = _clean_id_list(custom_drm_sec.get("disabled_systems"))

    vault_sec = section.get("vault") if isinstance(section.get("vault"), Mapping) else {}
    priority = str(vault_sec.get("priority") or "after_local").strip().lower()
    if priority not in VAULT_PRIORITIES:
        priority = "after_local"

    services_sec = section.get("services") if isinstance(section.get("services"), Mapping) else {}
    svc_priority = str(services_sec.get("priority") or "local_first").strip().lower()
    if svc_priority not in SERVICE_PRIORITIES:
        svc_priority = "local_first"
    svc_refresh = _int(services_sec.get("refresh_minutes"), 720, low=0, high=1440)
    svc_endpoint_raw = str(services_sec.get("endpoint") or "").strip()
    svc_endpoint = _safe_https_endpoint(svc_endpoint_raw) if svc_endpoint_raw else ""
    svc_discovered = _parse_discovered_services(services_sec.get("discovered_services"))
    svc_synced_at = _int(services_sec.get("synced_at"), 0, low=0, high=253402300799)
    svc_disabled = _clean_id_list(services_sec.get("disabled_services"))
    svc_cookie_read = _clean_id_list(services_sec.get("cookie_read_allowed"))
    account_sec = section.get("account") if isinstance(section.get("account"), Mapping) else {}
    scopes = _clean_id_list(account_sec.get("scopes"))
    account_tier = str(account_sec.get("tier") or account_sec.get("account_tier") or "").strip().lower()
    vault_manual_submit = _opt_bool(account_sec.get("vault_manual_submit"))

    key_settings = (
        section.get("key_settings") if isinstance(section.get("key_settings"), Mapping) else {}
    )
    low_quota_warn_pct = _int(key_settings.get("low_quota_warn_pct"), 10, low=0, high=50)
    auto_refresh_on_open = _bool(key_settings.get("auto_refresh_on_open"), False)

    profiles = _parse_key_profiles(section.get("keys"))
    active_key_id = str(section.get("active_key_id") or "").strip()

    # Seamless migration from single-key YAML format into multi-key list
    if not profiles and activated and api_key:
        can_write_legacy = _scopes_allow_vault_write(scopes)
        legacy_has_explicit = "auto_submit" in vault_sec and _bool(vault_sec.get("auto_submit_explicit"), False)
        legacy_submit = (
            _bool(vault_sec.get("auto_submit"), can_write_legacy) and can_write_legacy
            if legacy_has_explicit
            else can_write_legacy
        )
        profiles = [
            RemoteUniDLKeyProfile(
                id="default",
                label="Default",
                endpoint=endpoint,
                api_key=api_key,
                enabled=True,
                auto_submit=legacy_submit,
                auto_submit_explicit=legacy_has_explicit,
                key_prefix=str(account_sec.get("key_prefix") or "").strip(),
                account_tier=account_tier,
                vault_manual_submit=vault_manual_submit,
                scopes=scopes,
                **_quota_fields(account_sec),
                discovered_devices=discovered,
                services_endpoint=svc_endpoint,
                discovered_services=svc_discovered,
                services_synced_at=svc_synced_at,
                custom_drm_endpoint=custom_drm_ep,
                discovered_drm_systems=custom_drm_discovered,
            )
        ]
        active_key_id = "default"

    active_loaded = next(
        (p for p in profiles if p.id == active_key_id and p.enabled and p.api_key.strip()),
        next((p for p in profiles if p.enabled and p.api_key.strip()), None),
    )
    initial_auto_submit = bool(active_loaded.auto_submit) if active_loaded is not None else False

    cfg = RemoteUniDLConfig(
        endpoint=endpoint or DEFAULT_REMOTE_UNIDL_ENDPOINT,
        api_key=api_key,
        activated=activated,
        disconnected=_bool(section.get("disconnected"), False),
        keys=profiles,
        active_key_id=active_key_id,
        key_low_quota_warn_pct=low_quota_warn_pct,
        key_auto_refresh_on_open=auto_refresh_on_open,
        cdm_enabled=_bool(cdm_sec.get("enabled"), True),
        cdm_tiers=tiers,
        cdm_timeout=_float(cdm_sec.get("timeout"), 30.0),
        discovered_devices=discovered,
        custom_drm_enabled=_bool(custom_drm_sec.get("enabled"), True),
        custom_drm_endpoint=custom_drm_ep,
        discovered_drm_systems=custom_drm_discovered,
        disabled_drm_systems=custom_drm_disabled,
        vault_enabled=_bool(vault_sec.get("enabled"), True),
        vault_auto_lookup=_bool(vault_sec.get("auto_lookup"), True),
        vault_auto_submit=initial_auto_submit,
        vault_backfill_local=_bool(vault_sec.get("backfill_local"), True),
        vault_priority=priority,
        vault_timeout=_float(vault_sec.get("timeout"), 15.0),
        services_enabled=_bool(services_sec.get("enabled"), True),
        services_endpoint=svc_endpoint,
        services_refresh_minutes=svc_refresh,
        services_timeout=_float(services_sec.get("timeout"), 30.0),
        services_priority=svc_priority,
        services_synced_at=svc_synced_at,
        discovered_services=svc_discovered,
        disabled_services=svc_disabled,
        cookie_read_allowed=svc_cookie_read,
        key_prefix=str(account_sec.get("key_prefix") or "").strip(),
        account_tier=account_tier,
        vault_manual_submit=vault_manual_submit,
        scopes=scopes,
        **_quota_fields(account_sec),
    )
    return sync_active_fields(cfg)


def serialize_remote_unidl(cfg: RemoteUniDLConfig) -> dict[str, Any]:
    """Serialize credentials once, including legacy objects built without profiles."""
    if not cfg.keys and cfg.api_key.strip():
        cfg.keys.append(RemoteUniDLKeyProfile(
            id="default", label="Default", endpoint=cfg.endpoint, api_key=cfg.api_key,
            enabled=cfg.activated, key_prefix=cfg.key_prefix,
            account_tier=cfg.account_tier, vault_manual_submit=cfg.vault_manual_submit,
            scopes=list(cfg.scopes),
            auto_submit=cfg.vault_auto_submit,
            auto_submit_explicit=bool(not cfg.vault_auto_submit and _scopes_allow_vault_write(cfg.scopes)),
            daily_used=cfg.daily_used, daily_limit=cfg.daily_limit, daily_remaining=cfg.daily_remaining,
            discovered_devices=cfg.discovered_devices,
        ))
    sync_active_fields(cfg)
    serialized_keys = [
        {
            "id": p.id,
            "label": p.label,
            "endpoint": normalize_cloud_server_url(p.endpoint),
            "api_key": p.api_key.strip(),
            "enabled": bool(p.enabled),
            "auto_submit": bool(p.auto_submit),
            **({"auto_submit_explicit": True} if p.auto_submit_explicit else {}),
            **({"service_instance": p.service_instance} if p.service_instance else {}),
            "disabled_services": list(p.disabled_services),
            "cookie_read_allowed": list(p.cookie_read_allowed),
            "verification": p.verification,
            "verified_at": p.verified_at,
            "key_prefix": p.key_prefix if p.key_prefix and p.api_key not in p.key_prefix else "",
            **({"account_tier": p.account_tier} if p.account_tier else {}),
            **(
                {"vault_manual_submit": bool(p.vault_manual_submit)}
                if p.vault_manual_submit is not None
                else {}
            ),
            "scopes": list(p.scopes),
            "daily_used": int(p.daily_used),
            "daily_limit": int(p.daily_limit),
            "daily_remaining": int(p.daily_remaining),
            "discovered_devices": [dict(dev) for dev in p.discovered_devices],
            **({"services_endpoint": p.services_endpoint} if p.services_endpoint else {}),
            "discovered_services": [dict(svc) for svc in p.discovered_services],
            "services_synced_at": int(p.services_synced_at or 0),
            **({"custom_drm_endpoint": p.custom_drm_endpoint} if p.custom_drm_endpoint else {}),
            "discovered_drm_systems": [dict(s) for s in p.discovered_drm_systems],
        }
        for p in cfg.keys
        if p.api_key.strip()
    ]
    return {
        "endpoint": cfg.endpoint or DEFAULT_REMOTE_UNIDL_ENDPOINT,
        # Legacy single-key input is migrated on save; never mirror the live secret.
        "disconnected": cfg.disconnected,
        "activated": bool(cfg.is_active),
        "active_key_id": cfg.active_key_id,
        "keys": serialized_keys,
        "key_settings": {
            "low_quota_warn_pct": int(cfg.key_low_quota_warn_pct),
            "auto_refresh_on_open": bool(cfg.key_auto_refresh_on_open),
        },
        "cdm": {
            "enabled": bool(cfg.cdm_enabled),
            "tiers": {
                spec.key: (
                    bool(cfg.cdm_tiers.get(spec.key, spec.default_enabled))
                    if spec.supported
                    else False
                )
                for spec in CDM_TIER_SPECS
            },
            "timeout": float(cfg.cdm_timeout),
            "discovered_devices": [dict(dev) for dev in cfg.discovered_devices],
        },
        "custom_drm": {
            "enabled": bool(cfg.custom_drm_enabled),
            "endpoint": cfg.custom_drm_endpoint or "",
            "disabled_systems": list(cfg.disabled_drm_systems),
            "discovered_systems": [dict(s) for s in cfg.discovered_drm_systems],
        },
        "vault": {
            "enabled": bool(cfg.vault_enabled),
            "auto_lookup": bool(cfg.vault_auto_lookup),
            "auto_submit": bool(cfg.vault_auto_submit),
            "backfill_local": bool(cfg.vault_backfill_local),
            "priority": cfg.vault_priority if cfg.vault_priority in VAULT_PRIORITIES else "after_local",
            "timeout": float(cfg.vault_timeout),
        },
        "services": {
            "enabled": bool(cfg.services_enabled),
            "endpoint": cfg.services_endpoint or "",
            "refresh_minutes": int(cfg.services_refresh_minutes),
            "timeout": float(cfg.services_timeout),
            "priority": (
                cfg.services_priority if cfg.services_priority in SERVICE_PRIORITIES else "local_first"
            ),
            "synced_at": int(cfg.services_synced_at or 0),
            "disabled_services": list(cfg.disabled_services),
            "cookie_read_allowed": list(cfg.cookie_read_allowed),
            "discovered_services": [dict(svc) for svc in cfg.discovered_services],
        },
        "account": {
            "key_prefix": cfg.key_prefix if cfg.api_key and cfg.api_key not in cfg.key_prefix else "",
            **({"tier": cfg.account_tier} if cfg.account_tier else {}),
            **(
                {"vault_manual_submit": bool(cfg.vault_manual_submit)}
                if cfg.vault_manual_submit is not None
                else {}
            ),
            "scopes": list(cfg.scopes),
            "daily_used": int(cfg.daily_used),
            "daily_limit": int(cfg.daily_limit),
            "daily_remaining": int(cfg.daily_remaining),
        },
    }


def upsert_key_profile(
    cfg: RemoteUniDLConfig,
    status: CloudServerStatus,
    api_key: str,
    *,
    label: str = "",
    key_id: str | None = None,
    enabled: bool = True,
    make_active: bool = True,
) -> RemoteUniDLKeyProfile:
    """Create or update a verified Remote UniDL API key profile and sync active fields."""
    token = api_key.strip()
    endpoint = normalize_cloud_server_url(status.base_url, require_https=True)
    devices = [
        {
            "device_name": dev.device_name,
            "system": dev.system,
            "scheme": dev.scheme,
            "security_level": dev.security_level,
        }
        for dev in status.devices
    ]

    if not token or any(p.api_key == token and p.endpoint != endpoint for p in cfg.keys):
        raise ValueError("A separate API key is required for this server")
    target: RemoteUniDLKeyProfile | None = None
    if key_id:
        target = find_key_profile(cfg, key_id)
        if target is None:
            raise ValueError("This saved profile no longer exists")
        if target.api_key != token and any(
            other is not target and other.endpoint == endpoint and other.api_key.strip() == token
            for other in cfg.keys
        ):
            raise ValueError("This API key already belongs to another saved profile")
    if target is None:
        # Deduplicate exact (endpoint, api_key) re-additions gracefully
        for existing in cfg.keys:
            if existing.endpoint == endpoint and existing.api_key.strip() == token:
                target = existing
                break

    clean_label = label.strip()[:64]
    if target is None:
        new_id = f"key_{secrets.token_hex(4)}"
        while find_key_profile(cfg, new_id) is not None:
            new_id = f"key_{secrets.token_hex(4)}"
        if not clean_label:
            clean_label = "Default" if not cfg.keys else f"Key {len(cfg.keys) + 1}"
        default_submit = _scopes_allow_vault_write(status.scopes)
        target = RemoteUniDLKeyProfile(
            id=new_id,
            label=clean_label,
            endpoint=endpoint,
            api_key=token,
            enabled=bool(enabled),
            auto_submit=default_submit,
            auto_submit_explicit=False,
            key_prefix=status.key_prefix,
            account_tier=str(status.tier or "").strip().lower(),
            vault_manual_submit=status.vault_manual_submit,
            scopes=list(status.scopes),
            daily_used=int(status.daily_used),
            daily_limit=int(status.daily_limit),
            daily_remaining=int(status.daily_remaining),
            discovered_devices=devices,
            services_endpoint=_safe_https_endpoint(status.services_endpoint)
            if status.services_endpoint
            else "",
            discovered_services=_parse_discovered_services(status.services),
            services_synced_at=int(time.time()) if (status.services or status.services_present) else 0,
            custom_drm_endpoint=_safe_https_endpoint(status.custom_drm_endpoint)
            if status.custom_drm_endpoint
            else "",
            discovered_drm_systems=[dict(s) for s in status.drm_systems],
        )
        cfg.keys.append(target)
    else:
        if clean_label:
            target.label = clean_label
        changed = target.endpoint != endpoint or target.api_key != token
        moved = status.services_endpoint and (
            _safe_https_endpoint(status.services_endpoint) != target.effective_services_endpoint
        )
        if changed or moved:
            target.service_instance = secrets.token_hex(12)
            target.services_endpoint = ""
            target.discovered_services = []
            target.services_synced_at = 0
            target.disabled_services = []
            target.cookie_read_allowed = []
            if target.id == cfg.active_key_id:
                cfg.disabled_services = []
                cfg.cookie_read_allowed = []
        had_write = _scopes_allow_vault_write(target.scopes)
        now_write = _scopes_allow_vault_write(status.scopes)
        if changed:
            target.custom_drm_endpoint = ""
            target.discovered_drm_systems = []
            target.auto_submit = now_write
            target.auto_submit_explicit = False
            if target.id == cfg.active_key_id:
                cfg.vault_auto_submit = now_write
        elif not now_write:
            # Losing a permission is not consent to re-enable a previous opt-out.
            target.auto_submit = False
            if target.id == cfg.active_key_id:
                cfg.vault_auto_submit = False
        elif not had_write and not target.auto_submit_explicit:
            target.auto_submit = True
            if target.id == cfg.active_key_id:
                cfg.vault_auto_submit = True
        target.endpoint = endpoint
        target.api_key = token
        target.enabled = bool(enabled)
        target.key_prefix = status.key_prefix
        if changed:
            target.account_tier = str(status.tier or "").strip().lower()
            target.vault_manual_submit = status.vault_manual_submit
        else:
            if status.tier:
                target.account_tier = str(status.tier).strip().lower()
            if status.vault_manual_submit is not None:
                target.vault_manual_submit = status.vault_manual_submit
            elif not now_write:
                target.vault_manual_submit = False
        target.scopes = list(status.scopes)
        target.daily_used = int(status.daily_used)
        target.daily_limit = int(status.daily_limit)
        target.daily_remaining = int(status.daily_remaining)
        target.discovered_devices = devices
        if status.services_endpoint:
            target.services_endpoint = _safe_https_endpoint(status.services_endpoint)
        if status.services or status.services_present:
            target.discovered_services = _parse_discovered_services(status.services)
            target.services_synced_at = max(int(time.time()), int(target.services_synced_at or 0) + 1)
        if status.custom_drm_endpoint:
            target.custom_drm_endpoint = _safe_https_endpoint(status.custom_drm_endpoint)
        if status.drm_systems or status.drm_systems_present:
            target.discovered_drm_systems = [dict(s) for s in status.drm_systems]

    target.verification = "connected"
    target.verified_at = int(time.time())
    select = make_active and target.enabled
    if select:
        cfg.disconnected = False
    sync_active_fields(cfg, select=target.id if select else None)
    return target


def apply_ping_status(
    cfg: RemoteUniDLConfig,
    status: CloudServerStatus,
    api_key: str,
    *,
    label: str = "",
    key_id: str | None = None,
    make_active: bool = True,
) -> RemoteUniDLConfig:
    """Refresh an existing profile without changing user choices, or activate a new key."""
    target = find_key_profile(cfg, key_id) if key_id else None
    if key_id and (not target or target.api_key != api_key.strip() or target.endpoint != status.base_url):
        return cfg
    upsert_key_profile(
        cfg,
        status,
        api_key,
        label=target.label if target else label,
        key_id=key_id,
        enabled=target.enabled if target else True,
        make_active=make_active and not key_id,
    )
    return cfg


def set_active_key(cfg: RemoteUniDLConfig, key_id: str) -> RemoteUniDLKeyProfile | None:
    """Switch the single active Remote UniDL key to *key_id*."""
    target = find_key_profile(cfg, key_id)
    if target is None or not target.api_key.strip():
        return None
    target.enabled = True
    cfg.disconnected = False
    sync_active_fields(cfg, select=target.id)
    return target


def update_key_meta(
    cfg: RemoteUniDLConfig,
    key_id: str,
    *,
    label: str | None = None,
    enabled: bool | None = None,
) -> RemoteUniDLKeyProfile | None:
    """Update a saved key's label and/or enabled state without re-probing the server."""
    target = find_key_profile(cfg, key_id)
    if target is None:
        return None
    if label is not None and label.strip():
        target.label = label.strip()[:64]
    if enabled is not None:
        target.enabled = bool(enabled)
    sync_active_fields(cfg)
    return target


def remove_key_profile(cfg: RemoteUniDLConfig, key_id: str) -> bool:
    """Delete one saved API key profile and switch active key (or lock if none remain)."""
    before = len(cfg.keys)
    cfg.keys = [p for p in cfg.keys if p.id != key_id]
    if len(cfg.keys) == before:
        return False
    if cfg.active_key_id == key_id:
        cfg.active_key_id = ""
    if not cfg.keys:
        clear_activation(cfg)
    else:
        sync_active_fields(cfg)
    return True


def clear_activation(cfg: RemoteUniDLConfig) -> RemoteUniDLConfig:
    """Disconnect Remote UniDL, clearing saved keys and returning to the locked gate."""
    cfg.endpoint = DEFAULT_REMOTE_UNIDL_ENDPOINT
    cfg.disconnected = False
    cfg.disabled_services = []
    cfg.cookie_read_allowed = []
    cfg.vault_auto_submit = False
    cfg.keys = []
    cfg.active_key_id = ""
    cfg.api_key = ""
    cfg.activated = False
    cfg.key_prefix = ""
    cfg.account_tier = ""
    cfg.vault_manual_submit = None
    cfg.scopes = []
    cfg.daily_used = 0
    cfg.daily_limit = 0
    cfg.daily_remaining = 0
    cfg.discovered_devices = []
    cfg.services_endpoint = ""
    cfg.discovered_services = []
    cfg.services_synced_at = 0
    cfg.custom_drm_endpoint = ""
    cfg.discovered_drm_systems = []
    return cfg


_TIER_REQUIRED_SCOPE: dict[str, str] = {
    "chrome_l3": "cdm:l3",
    "android_l3": "cdm:l3",
    "widevine_l2": "cdm:l2",
    "widevine_l1": "cdm:l1",
    "playready_sl2000": "cdm:sl2",
    "playready_sl3000": "cdm:sl3",
}

_TIER_DEFAULT_SCHEME: dict[str, str] = {
    "chrome_l3": "ChromeCDM",
    "android_l3": "L3",
    "widevine_l2": "L2",
    "widevine_l1": "L1",
    "playready_sl2000": "SL2",
    "playready_sl3000": "SL3",
}


def required_scope_for_tier(tier_key: str) -> str:
    """Return the server scope required to use CDM devices in *tier_key*."""
    return _TIER_REQUIRED_SCOPE.get(tier_key, "")


def matching_devices_for_tier(cfg: RemoteUniDLConfig, tier_key: str) -> list[dict[str, Any]]:
    """Return discovered server devices matching *tier_key*."""
    return [dev for dev in cfg.discovered_devices if classify_device_tier(dev) == tier_key]


def build_runtime_cdm_entries(cfg: RemoteUniDLConfig) -> list[dict[str, Any]]:
    """Synthesize standard ``serve`` Remote CDM entries for active supported tiers."""
    if not cfg.is_active or not cfg.cdm_enabled:
        return []
    try:
        base = normalize_cloud_server_url(cfg.endpoint, require_https=True).rstrip("/")
    except Exception:
        return []
    entries: list[dict[str, Any]] = []
    for dev in cfg.discovered_devices:
        tier_key = classify_device_tier(dev)
        if not cfg.tier_enabled(tier_key):
            continue
        device_name = str(dev.get("device_name") or "").strip()
        if not device_name:
            continue
        system = str(dev.get("system") or "widevine").strip().lower()
        sec_level = int(dev.get("security_level") or (2000 if system == "playready" else 3))
        scheme = str(dev.get("scheme") or "").strip() or _TIER_DEFAULT_SCHEME.get(tier_key, "")
        entries.append(
            {
                "name": f"{REMOTE_UNIDL_CDM_PREFIX}{device_name}",
                "type": "serve",
                "system": system,
                "device_name": device_name,
                "scheme": scheme,
                "security_level": sec_level,
                "host": f"{base}/cdm",
                "secret": cfg.api_key.strip(),
                "timeout": cfg.cdm_timeout,
                "enabled": True,
            }
        )
    return entries


def allows_manual_vault_write(
    cfg: RemoteUniDLConfig,
    *,
    account_tier_hint: str = "",
) -> bool:
    """Whether the active Remote UniDL account may manually upload keys via Add Keys."""
    if not cfg.is_active or not cfg.vault_enabled or not cfg.can_vault_write:
        return False
    if cfg.vault_manual_submit is not None:
        return bool(cfg.vault_manual_submit)
    tier = str(cfg.account_tier or "").strip().lower()
    if tier:
        return tier in _MANUAL_VAULT_TIERS
    hint = str(account_tier_hint or "").strip().lower()
    if hint:
        return hint in _MANUAL_VAULT_TIERS
    # Pre-upgrade YAML without cached tier or OAuth hint: allow showing the option for
    # writable keys while the server still strictly enforces the account tier.
    return True


def build_manual_vault_spec(
    cfg: RemoteUniDLConfig,
    *,
    account_tier_hint: str = "",
) -> dict[str, Any] | None:
    """Synthesize an explicit-push Remote UniDL vault spec for manual uploads.

    Unlike :func:`build_runtime_vault_spec`, manual upload is an explicit user action
    in Add Keys and therefore permits pushing even when ``vault_auto_submit`` is off,
    as long as Remote UniDL Vault is enabled and the account tier/scopes allow it.
    """
    active = active_key_profile(cfg)
    effective_hint = "" if (active is not None and active.is_custom_endpoint) else account_tier_hint
    if not allows_manual_vault_write(cfg, account_tier_hint=effective_hint):
        return None
    try:
        base = normalize_cloud_server_url(cfg.endpoint, require_https=True).rstrip("/")
    except Exception:
        return None
    return {
        "name": REMOTE_UNIDL_VAULT_NAME,
        "type": "api",
        "uri": f"{base}/vault",
        "token": cfg.api_key.strip(),
        "no_push": False,
        "no_pull": not cfg.vault_auto_lookup,
        "backfill_local": bool(cfg.vault_backfill_local),
        "priority": cfg.vault_priority,
        "timeout": cfg.vault_timeout,
        "enabled": True,
        "always_active": True,
        "managed_by": "remote_unidl",
    }


def build_runtime_vault_spec(cfg: RemoteUniDLConfig) -> dict[str, Any] | None:
    """Synthesize the dedicated Remote UniDL ``API`` vault spec when active and enabled."""
    if not cfg.is_active or not cfg.vault_enabled or not cfg.has_vault_read:
        return None
    try:
        base = normalize_cloud_server_url(cfg.endpoint, require_https=True).rstrip("/")
    except Exception:
        return None
    can_push = cfg.vault_auto_submit and cfg.can_vault_write
    return {
        "name": REMOTE_UNIDL_VAULT_NAME,
        "type": "api",
        "uri": f"{base}/vault",
        "token": cfg.api_key.strip(),
        "no_push": not can_push,
        "no_pull": not cfg.vault_auto_lookup,
        "backfill_local": bool(cfg.vault_backfill_local),
        "priority": cfg.vault_priority,
        "timeout": cfg.vault_timeout,
        "enabled": True,
        "always_active": True,
        "managed_by": "remote_unidl",
    }


def build_runtime_service_server(cfg: RemoteUniDLConfig) -> dict[str, Any] | None:
    """Synthesize the official Remote UniDL URSP v1 server descriptor when active."""
    if not cfg.is_active or not cfg.services_enabled:
        return None
    endpoint = cfg.effective_services_endpoint
    if not endpoint:
        return None
    account = active_key_profile(cfg)
    namespace = account.service_instance if account and account.service_instance else cfg.active_key_id
    return {
        "id": "remote_unidl",
        "name": "Remote UniDL",
        "endpoint": endpoint,
        "token": cfg.api_key.strip(),
        "enabled": True,
        "allow_http": False,
        "timeout": float(cfg.services_timeout),
        "is_official": True,
        "cache_key": f"remote_unidl:{namespace or 'default'}:{endpoint.rstrip('/')}",
        "disabled_services": list(cfg.disabled_services),
        "cookie_read_allowed": list(cfg.cookie_read_allowed),
    }


def build_runtime_custom_drm_server(cfg: RemoteUniDLConfig) -> dict[str, Any] | None:
    """Synthesize the official Remote UniDL URDP v1 Custom Remote DRM server when active."""
    if not cfg.is_active or not cfg.custom_drm_enabled:
        return None
    endpoint = cfg.effective_custom_drm_endpoint
    if not endpoint:
        return None
    systems: list[str] = []
    for item in cfg.discovered_drm_systems:
        sys_id = str(item.get("system") or "").strip().lower()
        if not sys_id:
            continue
        if not item.get("available") or not item.get("enabled"):
            continue
        if cfg.custom_drm_system_enabled(sys_id):
            systems.append(sys_id)
    if not systems and not cfg.discovered_drm_systems:
        # Before first refresh on upgraded client, allow probing fairplay if enabled
        if cfg.custom_drm_system_enabled("fairplay"):
            systems = ["fairplay"]
    return {
        "id": "remote_unidl",
        "name": "Remote UniDL Cloud",
        "endpoint": endpoint,
        "token": cfg.api_key.strip(),
        "systems": systems,
        "enabled": bool(systems),
        "allow_http": False,
        "timeout": float(cfg.cdm_timeout),
        "is_official": True,
    }
