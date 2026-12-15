"""Shared metadata-only settings index and navigation for Home and Settings."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..core.i18n import load_catalogue, setting_help, setting_label, tr
from ..core.notifications import CHANNEL_IDS, EVENT_KEYS
from ..core.service import Service
from ..core.settings import TRACK_SETTINGS

MANAGER_LABELS = {
    "services": "settings.services.title", "storage": "storage.title",
    "justwatch": "justwatch.title", "proxy": "proxy.title", "resources": "resource.title",
    "remote_unidl": "remote_unidl.title",
    "download_behavior": "settings.group.download", "interface": "settings.group.interface",
    "vault_policy": "resource.policy.title", "notifications": "notifications.title",
}


@dataclass(frozen=True)
class SettingHit:
    key: str
    label: str
    help: str
    scope: str
    service: type[Service] | None = None
    aliases: tuple[str, ...] = ()
    target: tuple[str, str] | None = None

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.scope, self.service.ID if self.service else "", self.key


def setting_index(app, *, global_only: bool = False) -> list[SettingHit]:
    """Declaration metadata only: no account, setting value or client access."""
    from .justwatch_settings import JUSTWATCH_SETTING_ROWS
    from .proxy_manager import PROXY_ROUTING_ROWS
    from .resource_manager import VAULT_POLICY_FIELDS
    from .service_manager import SERVICE_MANAGER_ITEMS
    from .settings_group import SETTINGS_GROUPS
    from .storage_manager import STORAGE_TABS

    english = load_catalogue("en")

    def aliases(*texts: str) -> tuple[str, ...]:
        return tuple(dict.fromkeys(text for text in texts if text))

    def spec_hit(spec, scope: str, service=None) -> SettingHit:
        return SettingHit(spec.key, setting_label(spec), setting_help(spec), scope, service,
                          aliases(spec.label, english.get(f"setting.{spec.key}", "")))

    hits = []
    for spec in app.globals.specs:
        if spec.key not in {"download_location_confirmed", "license_after_tracks"}:
            hits.append(spec_hit(spec, "global"))

    def manager_hit(key: str, label_id: str, help_text: str, target: tuple[str, str], *names: str) -> None:
        # Replace the same global setting, preserving its old UI/English names.
        # Page-only actions receive an entry without inventing a persisted setting.
        previous = next((hit for hit in hits if hit.scope == "global" and hit.key == key), None)
        label = tr(label_id, default=english.get(label_id, key))
        hit = SettingHit(
            key, label, help_text or (previous.help if previous else ""), "global",
            aliases=aliases(label, english.get(label_id, ""), *names,
                            previous.label if previous else "", *(previous.aliases if previous else ())),
            target=target,
        )
        if previous is not None:
            hits[hits.index(previous)] = hit
        else:
            hits.append(hit)

    for ident, key in SERVICE_MANAGER_ITEMS:
        title_id = f"service.{ident}.title"
        manager_hit(key, f"service.{ident}.action", tr(f"service.{ident}.help"),
                    ("services", ident), tr(title_id, default=""), english.get(title_id, ""))
    for rows in STORAGE_TABS.values():
        for row in rows:
            manager_hit(row.key, f"storage.row.{row.key}",
                        tr(f"storage.row.{row.key}.help", default=row.help),
                        ("storage", row.key), row.label)
    for key, label_id in JUSTWATCH_SETTING_ROWS:
        jw_help = tr("schedule.setting.host_help") if key == "schedule_host" else ""
        manager_hit(key, label_id, jw_help, ("justwatch", key))
    for key, _kind, label_id in PROXY_ROUTING_ROWS:
        manager_hit(key, label_id, tr("proxy.help.routing"), ("proxy", key))
    for tab in ("endpoints", "providers"):
        manager_hit(f"proxy_{tab}", f"proxy.tab.{tab}", tr(f"proxy.help.{tab}"), ("proxy", tab))
    for key, label_id, target in (
        ("drm_system", "resource.row.drm", "drm-system"),
        ("cdm_rules", "resource.row.rules", "cdm-rules"),
        ("cdm_device", "setting.cdm_any", "cdm-choice"),
        ("local_cdm_files", "resource.row.local_files", "cdm-local"),
        ("cdm_devices", "resource.tab.cdm", "cdm"),
        ("key_vaults", "resource.tab.vault", "vault"),
        ("vault_policy", "resource.policy.title", "policy"),
    ):
        help_id = "resource.policy.help" if target == "policy" else f"resource.help.{'vault' if target == 'vault' else 'cdm'}"
        manager_hit(key, label_id, tr(help_id), ("resources", target))

    for key, label_id, _widget in VAULT_POLICY_FIELDS:
        manager_hit(key, label_id, tr("resource.policy.help"), ("vault_policy", key))

    for key, label_id, tab, extra_names in (
        ("remote_unidl_overview", "remote_unidl.tab.overview", "overview", ("Remote UniDL Overview", "Account", "Quota")),
        ("remote_unidl_cdm", "remote_unidl.tab.cdm", "cdm", ("Remote UniDL CDM", "Chrome L3", "PlayReady SL2000", "PlayReady SL3000")),
        ("remote_unidl_vaults", "remote_unidl.tab.vaults", "vaults", ("Remote UniDL Vaults", "Cloud Vault")),
        ("remote_unidl_services", "remote_unidl.tab.services", "services", ("Remote UniDL Services",)),
        ("remote_unidl_keys", "remote_unidl.tab.keys", "keys", ("Remote UniDL API Keys", "API Key", "Endpoint")),
    ):
        manager_hit(key, label_id, tr("setting.remote_unidl_manager.help"), ("remote_unidl", tab), *extra_names)

    for group, (_title, _help, keys) in SETTINGS_GROUPS.items():
        for key in keys:
            previous = next((hit for hit in hits if hit.scope == "global" and hit.key == key), None)
            if previous is not None:
                manager_hit(key, f"setting.{key}", previous.help, (group, key))

    for kind, keys, prefix in (("channel", CHANNEL_IDS, "ch"), ("event", EVENT_KEYS, "ev")):
        for key in keys:
            label_id = f"notifications.{kind}.{key}"
            manager_hit(label_id, label_id, tr("notifications.title"), ("notifications", f"{prefix}:{key}"))

    if global_only:
        return hits

    shared = {spec.key for spec in TRACK_SETTINGS}
    for spec in TRACK_SETTINGS:
        hits.append(spec_hit(spec, "shared"))
    for service in app.services:
        # Use the framework's declaration builder without a Config or a client.
        # Include generated CDM/cookie/proxy/licence fields without enumerating
        # real devices, cookie files, vault credentials or provider API state.
        for spec in Service.setting_specs.__func__(service):
            if spec.key == "license_after_tracks":
                continue
            # Shared declarations have one result followed by a service picker.
            # Provider-specific overrides retain their own labelled result.
            if spec.key in shared and any(spec is item for item in TRACK_SETTINGS):
                continue
            hits.append(spec_hit(spec, "service", service))
    return hits


def find_settings(index: list[SettingHit], query: str) -> list[SettingHit]:
    def normalize(text: str) -> str:
        return re.sub(r"[\W_]+", " ", text.casefold()).strip()

    needle = normalize(query)
    if not needle:
        return []
    terms = needle.split()

    def rank(hit: SettingHit) -> int:
        label, key = normalize(hit.label), normalize(hit.key)
        names = [normalize(name) for name in hit.aliases]
        if needle in {label, key}:
            return 0
        if needle in names:
            return 1
        if any(all(term in name for term in terms) for name in (label, key, *names)):
            return 2
        haystack = normalize(" ".join((hit.label, hit.key, *hit.aliases, hit.help,
                                      hit.service.NAME if hit.service else "",
                                      hit.service.ID if hit.service else "")))
        return 3 if all(term in haystack for term in terms) else 4

    ranked = [(rank(hit), hit) for hit in index]
    ranked.sort(key=lambda item: (item[0], item[1].scope != "global", item[1].label.casefold(), item[1].key))
    return [hit for score, hit in ranked if score < 4]


def open_setting_target(app, target: tuple[str, str], on_dismiss=None) -> None:
    """Navigate to the owning control without triggering its edit action."""
    manager, key = target
    if manager == "services":
        from .service_manager import ServicesManagerScreen

        screen = ServicesManagerScreen(app.globals, focus_key=key)
    elif manager == "storage":
        from .storage_manager import StorageManagerScreen

        screen = StorageManagerScreen(app.globals)
    elif manager == "justwatch":
        from .justwatch_settings import JustWatchSettingsScreen

        screen = JustWatchSettingsScreen(app.globals)
    elif manager == "proxy":
        from .proxy_manager import ProxyManagerScreen

        screen = ProxyManagerScreen(app.globals)
    elif manager in {"download_behavior", "interface"}:
        from .settings_group import SETTINGS_GROUPS, SettingsGroupScreen

        title, description, keys = SETTINGS_GROUPS[manager]
        screen = SettingsGroupScreen(app.globals, title, description, keys)
    elif manager == "notifications":
        from .notification_manager import NotificationManagerScreen

        screen = NotificationManagerScreen(app.globals)
    elif manager == "vault_policy":
        from .resource_manager import VaultPolicyScreen

        screen = VaultPolicyScreen(app.globals)
    elif manager == "remote_unidl":
        from .remote_unidl_screen import RemoteUniDLScreen

        screen = RemoteUniDLScreen(initial_tab=key)
    else:
        from .resource_manager import ResourceManagerScreen

        screen = ResourceManagerScreen()
    app.push_screen(screen, on_dismiss)
    if manager != "services":
        screen.call_after_refresh(screen.focus_setting, key)
