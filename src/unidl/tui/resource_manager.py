"""One place to manage CDM endpoints and key-vault backends.

The original settings split one practical job across a device picker, YAML, two
vault safety switches and three target lists. This screen owns the *resources*
themselves: remote CDMs and remote/local vault definitions are edited here and
saved to the project YAML; the vault policy is available from the same screen.

It intentionally does not edit a local CDM file. A device file is credential
material, not configuration, and deleting or modifying it from a generic form
would be surprising. The standard CDM picker remains the safe place to choose
which local or remote device is active.
"""

from __future__ import annotations

import os
import re
import secrets
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import urlparse

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    Checkbox,
    Label,
    OptionList,
    Select,
    Static,
    Tab,
    Tabs,
)
from textual.widgets.option_list import Option

from ..core import cdmrules, vaults
from ..core.custom_remote_drm import (
    CustomRemoteDrmClient,
    CustomRemoteDrmError,
    CustomRemoteDrmSpec,
)
from ..core.drm import all_systems
from ..core.drm import get as drm_system
from ..core.i18n import phrase, tr
from ..core.remotecdm import DEFAULT_KEYXTRACTOR_HOST, parse_entry, resolve_scheme_info
from ..core.settings import Settings
from .bidi import escape_markup, visual_markup
from .chrome import Chrome, CloseMark, KeyBar, refresh_locale_widgets
from .input import ClipboardInput as Input
from .input import ClipboardTextArea as TextArea
from .settings_layout import SettingRow, label_width, section_header_markup, setting_row, stable_help
from .vault_targets import VaultCheckbox, VaultTargetResult, VaultTargetScreen

_NAME_RE = re.compile(r"^[^\s][^\n\r]*$")


class ResourceOptionList(OptionList):
    """Option list whose mouse clicks select without activating a resource.

    The stock OptionList turns a click into ``OptionSelected``. On this screen
    that event historically toggled a vault, so selecting a remote row to edit
    could silently enable/disable it. Keyboard Enter still emits the normal
    selection event; only the mouse path is intentionally passive.
    """

    async def _on_click(self, event: events.Click) -> None:
        clicked_option = event.style.meta.get("option")
        if clicked_option is not None and not self._options[clicked_option].disabled:
            # OptionList's default handler is also found through the MRO after
            # this override.  Prevent it explicitly, otherwise it calls
            # ``action_select`` and the manager treats a plain mouse selection
            # as the Enable/disable command.
            event.prevent_default()
            self.highlighted = clicked_option


def _text(value: object) -> str:
    return str(value or "").strip()


def _bool(value: object, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
    return bool(value)


def _normalised_entries(value: object) -> list[dict[str, Any]]:
    """Return a mutable list for either documented YAML list/mapping spelling."""
    if isinstance(value, dict):
        return [
            {**dict(entry), "name": name}
            for name, entry in value.items()
            if isinstance(entry, dict)
        ]
    if isinstance(value, list):
        return [dict(entry) for entry in value if isinstance(entry, dict)]
    return []


def _pairs(value: object) -> dict[str, str]:
    """Parse a forgiving service-map field without accepting ambiguous lines."""
    found: dict[str, str] = {}
    for part in re.split(r"[,\n]+", _text(value)):
        item = part.strip()
        if not item:
            continue
        pieces = re.split(r"\s*[:=]\s*", item, maxsplit=1)
        if len(pieces) != 2 or not pieces[0].strip() or not pieces[1].strip():
            raise ValueError(f"service map entry {item!r} must look like source=destination")
        source, target = pieces
        found[source.strip().lower()] = target.strip().lower()
    return found


def _map_text(value: object) -> str:
    if not isinstance(value, dict):
        return ""
    return "\n".join(
        f"{source}={target}"
        for source, target in value.items()
        if _text(source) and _text(target)
    )


def _service_list(value: object) -> list[str]:
    found: list[str] = []
    for part in re.split(r"[,\s]+", _text(value)):
        item = part.strip().lower()
        if item and item not in found:
            found.append(item)
    return found


def _masked(value: object) -> str:
    text = _text(value)
    return f"{text[:4]}…{text[-4:]}" if len(text) > 9 else ("stored" if text else "missing")


def _secret_placeholder(
    existing: dict[str, Any], keys: tuple[str, ...], fallback: str
) -> str:
    """Describe an existing secret without putting any part of it in the UI."""
    if any(_text(existing.get(key)) for key in keys):
        # The field label carries the same instruction, but repeating it in the
        # empty password box is important: an Input with no value otherwise looks
        # exactly like a resource that was never configured.
        return tr("resource.field.secret_keep").strip(" ·")
    return fallback


@dataclass(frozen=True)
class ResourceRow:
    """One selectable manager row; headings are represented by ``None``."""

    kind: str
    name: str
    detail: str
    enabled: bool = True
    entry: dict[str, Any] | None = None
    source_key: str | None = None

    @property
    def identity(self) -> tuple[str, str]:
        return self.kind, self.name.casefold()


class _DeleteConfirm(ModalScreen[bool]):
    """A deliberately small confirmation before removing a configured backend."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
    ]

    def __init__(self, noun: str, name: str):
        super().__init__()
        self.noun = noun
        self.resource_name = name

    def compose(self) -> ComposeResult:
        with Vertical(id="resource-confirm-card"):
            with Horizontal(classes="modal-head"):
                yield Label(tr("resource.delete_title", noun=self.noun), id="resource-confirm-title")
                yield CloseMark(id="resource-confirm-close")
            yield Static(
                tr("resource.delete_help", name=f"[$warn]{visual_markup(self.resource_name)}[/]"),
                id="resource-confirm-help",
            )
            with Horizontal(id="resource-confirm-actions"):
                yield Button(phrase("Delete"), variant="error", id="resource-confirm-delete")
                yield Button(phrase("Cancel"), id="resource-confirm-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-confirm-cancel", Button).focus()

    def action_cancel(self) -> None:
        self.dismiss(False)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "resource-confirm-delete")


class _RemoteCdmEditor(ModalScreen[dict[str, Any] | None]):
    """Add or edit one remote pywidevine/pyplayready CDM endpoint."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
    ]

    _KNOWN = {
        "name", "type", "provider", "protocol", "system", "device_name", "device",
        "device_type", "scheme", "service", "service_map", "service_certificate",
        "get_cached_keys", "get_cached_keys_if_exists", "cached_keys", "system_id",
        "security_level", "host", "uri", "url", "secret", "api_key", "token", "key",
        "password", "timeout", "enabled",
    }

    def __init__(self, existing: dict[str, Any] | None = None):
        super().__init__()
        self.existing = dict(existing or {})
        self.editing = bool(existing)

    def compose(self) -> ComposeResult:
        systems = [(system.label, system.id) for system in all_systems() if system.remote_capable]
        parsed = parse_entry(self.existing) if self.existing else None
        provider = "keyxtractor" if parsed is not None and parsed.is_keyxtractor else "serve"
        default_system = parsed.system if parsed is not None else (_text(self.existing.get("system")) or "widevine")
        if default_system not in {value for _label, value in systems}:
            systems.append((tr("resource.configured", system=default_system), default_system))
        scheme_value = _text(self.existing.get("scheme")) or (parsed.scheme if provider == "keyxtractor" and parsed else "")
        title = tr("resource.edit_cdm") if self.editing else tr("resource.add_cdm")
        with Vertical(id="resource-editor-card"):
            with Horizontal(classes="modal-head"):
                yield Label(title, id="resource-editor-title")
                yield CloseMark(id="resource-editor-close")
            yield Label(tr("resource.cdm_help"), id="resource-editor-help")
            with VerticalScroll(id="resource-editor-fields"):
                yield Label(tr("resource.field.name"), classes="resource-field-label")
                yield Input(value=_text(self.existing.get("name")), id="resource-name")
                yield Label(tr("resource.field.provider"), classes="resource-field-label")
                yield Select(
                    [
                        (tr("resource.cdm_provider.serve"), "serve"),
                        (tr("resource.cdm_provider.keyxtractor"), "keyxtractor"),
                    ],
                    value=provider,
                    allow_blank=False,
                    compact=True,
                    id="resource-cdm-provider",
                )
                yield Label(tr("resource.field.system"), classes="resource-field-label")
                yield Select(
                    systems,
                    value=default_system,
                    allow_blank=False,
                    compact=True,
                    id="resource-cdm-system",
                )
                yield Label(tr("resource.field.scheme"), classes="resource-field-label")
                yield Input(
                    value=scheme_value,
                    placeholder=tr("resource.placeholder.scheme"),
                    id="resource-cdm-scheme",
                )
                yield Label(tr("resource.field.device_name"), classes="resource-field-label")
                yield Input(
                    value=_text(self.existing.get("device_name") or self.existing.get("device")),
                    placeholder=tr("resource.placeholder.device"),
                    id="resource-device-name",
                )
                yield Label(tr("resource.field.address"), classes="resource-field-label")
                yield Input(
                    value=_text(
                        self.existing.get("host")
                        or self.existing.get("uri")
                        or self.existing.get("url")
                        or (DEFAULT_KEYXTRACTOR_HOST if provider == "keyxtractor" else "")
                    ),
                    placeholder=tr("resource.placeholder.address"),
                    id="resource-address",
                )
                existing_secret = _text(
                    self.existing.get("secret")
                    or self.existing.get("api_key")
                    or self.existing.get("token")
                    or self.existing.get("key")
                    or self.existing.get("password")
                )
                yield Label(
                    tr("resource.field.secret_cdm"),
                    classes="resource-field-label",
                )
                with Horizontal(id="resource-secret-row"):
                    yield Input(
                        value=existing_secret,
                        password=True,
                        placeholder=tr("resource.placeholder.secret"),
                        id="resource-secret",
                    )
                    yield Button(
                        tr("tmdb.key_modal.toggle_show", default="Show"),
                        id="resource-secret-reveal",
                    )
                yield Label(tr("resource.field.device_type"), classes="resource-field-label")
                yield Input(
                    value=_text(self.existing.get("device_type")),
                    placeholder=tr("resource.placeholder.device_type"),
                    id="resource-device-type",
                )
                yield Label(tr("resource.field.system_id"), classes="resource-field-label")
                yield Input(value=_text(self.existing.get("system_id")), id="resource-system-id")
                yield Label(tr("resource.field.security"), classes="resource-field-label")
                yield Input(
                    value=_text(self.existing.get("security_level")),
                    placeholder=tr("resource.placeholder.level"),
                    id="resource-security-level",
                )
                yield Label(tr("resource.field.service"), classes="resource-field-label")
                yield Input(
                    value=_text(self.existing.get("service")),
                    placeholder=tr("resource.placeholder.service"),
                    id="resource-cdm-service",
                )
                yield Label(tr("resource.field.service_cert"), classes="resource-field-label")
                yield Input(
                    value=_text(self.existing.get("service_certificate")),
                    id="resource-cdm-service-cert",
                )
                yield Label(tr("resource.field.map"), classes="resource-field-label")
                yield TextArea(
                    _map_text(self.existing.get("service_map")),
                    soft_wrap=False,
                    tab_behavior="focus",
                    id="resource-cdm-service-map",
                )
                yield VaultCheckbox(
                    tr("resource.cached_keys"),
                    value=_bool(
                        self.existing.get("get_cached_keys_if_exists")
                        if "get_cached_keys_if_exists" in self.existing
                        else self.existing.get("get_cached_keys", True),
                        True,
                    ),
                    id="resource-cdm-cached-keys",
                )
                yield Label(tr("resource.field.timeout"), classes="resource-field-label")
                yield Input(value=_text(self.existing.get("timeout") or "30"), id="resource-timeout")
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(phrase("Save"), variant="primary", id="resource-editor-save")
                yield Button(phrase("Cancel"), id="resource-editor-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-name", Input).focus()

    def _field(self, selector: str) -> str:
        return self.query_one(selector, Input).value.strip()

    def _fail(self, message: str, selector: str = "#resource-name") -> None:
        self.query_one("#resource-editor-error", Static).update(f"[$bad]{visual_markup(message)}[/]")
        self.query_one(selector).focus()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "resource-cdm-provider" and event.value == "keyxtractor":
            address = self.query_one("#resource-address", Input)
            if not address.value.strip():
                address.value = DEFAULT_KEYXTRACTOR_HOST
            scheme = self.query_one("#resource-cdm-scheme", Input)
            if not scheme.value.strip():
                system = str(self.query_one("#resource-cdm-system", Select).value)
                scheme.value = "SL2" if system == "playready" else "ChromeCDM"

    def action_save(self) -> None:
        name = self._field("#resource-name")
        provider = str(self.query_one("#resource-cdm-provider", Select).value)
        selected_system = str(self.query_one("#resource-cdm-system", Select).value)
        device_name = self._field("#resource-device-name")
        address = self._field("#resource-address").rstrip("/")
        if provider == "keyxtractor" and not address:
            address = DEFAULT_KEYXTRACTOR_HOST
        secret = self._field("#resource-secret")
        if not _NAME_RE.match(name):
            self._fail(tr("resource.need_name_cdm"))
            return
        if provider == "serve" and not device_name:
            self._fail(tr("resource.need_device"), "#resource-device-name")
            return
        if not _valid_url(address):
            self._fail(tr("resource.need_url"), "#resource-address")
            return
        if not secret:
            self._fail(tr("resource.need_secret_cdm"), "#resource-secret")
            return
        try:
            system_id = _optional_int(self._field("#resource-system-id"), tr("resource.label.system_id"))
            level = _optional_int(self._field("#resource-security-level"), tr("resource.label.security"))
            timeout = _optional_float(self._field("#resource-timeout"), tr("resource.label.timeout"))
        except ValueError as exc:
            self._fail(str(exc))
            return
        mapping: dict[str, str] = {}
        if provider == "keyxtractor":
            try:
                mapping = _pairs(self.query_one("#resource-cdm-service-map", TextArea).text)
            except ValueError as exc:
                self._fail(str(exc), "#resource-cdm-service-map")
                return
            scheme_text = self._field("#resource-cdm-scheme")
            if scheme_text:
                info = resolve_scheme_info(scheme_text)
                if info is None:
                    self._fail(tr("resource.invalid_scheme"), "#resource-cdm-scheme")
                    return
            else:
                if selected_system == "playready":
                    info = ("SL3", "playready", 3000) if (level or 0) >= 3000 else ("SL2", "playready", 2000)
                elif level == 1:
                    info = ("L1", "widevine", 1)
                elif level == 2:
                    info = ("L2", "widevine", 2)
                else:
                    info = ("ChromeCDM", "widevine", 3)
            canonical_scheme, resolved_system, default_level = info
            if level is None:
                level = default_level
        else:
            canonical_scheme = ""
            resolved_system = selected_system
        result = {key: value for key, value in self.existing.items() if key not in self._KNOWN}
        result.update(
            {
                "name": name,
                "system": resolved_system,
                "host": address,
                "secret": secret,
                # Availability is toggled by the manager row, so the form has
                # one unambiguous enable/disable control rather than two.
                "enabled": _bool(self.existing.get("enabled"), True),
            }
        )
        if provider == "keyxtractor":
            result["type"] = "keyxtractor"
            result["scheme"] = canonical_scheme
            if device_name:
                result["device_name"] = device_name
            service = self._field("#resource-cdm-service")
            if service:
                result["service"] = service
            cert = self._field("#resource-cdm-service-cert")
            if cert:
                result["service_certificate"] = cert
            if mapping:
                result["service_map"] = mapping
            cached_checked = self.query_one("#resource-cdm-cached-keys", Checkbox).value
            if not cached_checked:
                result["get_cached_keys"] = False
        else:
            result["device_name"] = device_name
        device_type = self._field("#resource-device-type")
        if device_type:
            result["device_type"] = device_type
        if system_id is not None:
            result["system_id"] = system_id
        if level is not None:
            result["security_level"] = level
        if timeout is not None:
            result["timeout"] = timeout
        self.dismiss(result)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "resource-editor-save":
            self.action_save()
        elif event.button.id == "resource-secret-reveal":
            field = self.query_one("#resource-secret", Input)
            field.password = not field.password
            event.button.label = (
                tr("tmdb.key_modal.toggle_hide", default="Hide")
                if not field.password
                else tr("tmdb.key_modal.toggle_show", default="Show")
            )
        else:
            self.action_cancel()


class _RemoteVaultEditor(ModalScreen[dict[str, Any] | None]):
    """Add or edit one HTTP/API vault with masked token entry and Show/Hide toggle."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
    ]

    _KNOWN = {
        "type", "name", "host", "uri", "password", "api_key", "token", "secret", "key", "service",
        "username", "api_mode", "searchable", "search_keys", "supported_services", "service_map",
        "no_push", "timeout", "enabled",
    }

    def __init__(self, existing: dict[str, Any] | None = None):
        super().__init__()
        self.existing = dict(existing or {})
        self.editing = bool(existing)

    def compose(self) -> ComposeResult:
        raw_type = vaults.vault_kind(self.existing) if self.existing else "http"
        vault_type = raw_type if raw_type in {"api", "keyvault"} else "http"
        title = tr("resource.edit_vault") if self.editing else tr("resource.add_vault")
        services = self.existing.get("supported_services") or []
        services_text = ", ".join(str(value) for value in services) if isinstance(services, list) else _text(services)
        with Vertical(id="resource-editor-card"):
            with Horizontal(classes="modal-head"):
                yield Label(title, id="resource-editor-title")
                yield CloseMark(id="resource-editor-close")
            yield Label(tr("resource.vault_help"), id="resource-editor-help")
            with VerticalScroll(id="resource-editor-fields"):
                yield Label(tr("resource.field.name"), classes="resource-field-label")
                yield Input(value=_text(self.existing.get("name")), id="resource-name")
                yield Label(tr("resource.field.backend"), classes="resource-field-label")
                yield Select(
                    [
                        (tr("resource.backend.http"), "http"),
                        (tr("resource.backend.api"), "api"),
                        (tr("resource.backend.keyvault"), "keyvault"),
                    ],
                    value=vault_type,
                    allow_blank=False,
                    compact=True,
                    id="resource-vault-type",
                )
                yield Label(tr("resource.field.address"), classes="resource-field-label")
                yield Input(
                    value=_text(
                        self.existing.get("host")
                        or self.existing.get("uri")
                        or (vaults.DEFAULT_KEYVAULT_URL if vault_type == "keyvault" else "")
                    ),
                    placeholder=tr("resource.placeholder.vault_url"),
                    id="resource-address",
                )
                existing_secret = _text(
                    self.existing.get("password")
                    or self.existing.get("api_key")
                    or self.existing.get("key")
                    or self.existing.get("token")
                    or self.existing.get("secret")
                )
                yield Label(
                    tr("resource.field.secret_vault"),
                    classes="resource-field-label",
                )
                with Horizontal(id="resource-secret-row"):
                    yield Input(
                        value=existing_secret,
                        password=True,
                        placeholder=tr("resource.placeholder.token"),
                        id="resource-secret",
                    )
                    yield Button(
                        tr("tmdb.key_modal.toggle_show", default="Show"),
                        id="resource-secret-reveal",
                    )
                yield Label(tr("resource.field.api_mode"), classes="resource-field-label")
                yield Select(
                    [(tr("resource.api.json"), "json"), (tr("resource.api.query"), "query")],
                    value=_text(self.existing.get("api_mode")) or "json",
                    allow_blank=False,
                    compact=True,
                    id="resource-api-mode",
                )
                yield Label(tr("resource.field.username"), classes="resource-field-label")
                yield Input(value=_text(self.existing.get("username")), id="resource-username")
                yield VaultCheckbox(
                    tr("resource.searchable"),
                    value=_bool(self.existing.get("searchable") or self.existing.get("search_keys"), False),
                    id="resource-searchable",
                )
                yield Label(tr("resource.field.services"), classes="resource-field-label")
                yield Input(
                    value=services_text,
                    placeholder=tr("resource.placeholder.services"),
                    id="resource-supported-services",
                )
                yield Label(tr("resource.field.map"), classes="resource-field-label")
                yield TextArea(_map_text(self.existing.get("service_map")), soft_wrap=False, tab_behavior="focus", id="resource-service-map")
                yield Label(tr("resource.field.timeout"), classes="resource-field-label")
                yield Input(value=_text(self.existing.get("timeout") or "15"), id="resource-timeout")
                yield VaultCheckbox(
                    tr("resource.read_only"),
                    value=_bool(self.existing.get("no_push"), False) or vault_type == "keyvault",
                    id="resource-read-only",
                )
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(phrase("Save"), variant="primary", id="resource-editor-save")
                yield Button(phrase("Cancel"), id="resource-editor-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-name", Input).focus()

    def _field(self, selector: str) -> str:
        return self.query_one(selector, Input).value.strip()

    def _fail(self, message: str, selector: str = "#resource-name") -> None:
        self.query_one("#resource-editor-error", Static).update(f"[$bad]{visual_markup(message)}[/]")
        self.query_one(selector).focus()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "resource-vault-type" and event.value == "keyvault":
            address = self.query_one("#resource-address", Input)
            if not address.value.strip():
                address.value = vaults.DEFAULT_KEYVAULT_URL
            self.query_one("#resource-read-only", Checkbox).value = True

    def action_save(self) -> None:
        name = self._field("#resource-name")
        kind = str(self.query_one("#resource-vault-type", Select).value)
        # Keep the URL exactly as entered for HTTP vaults.  Some servers (the
        # DRMLab endpoint is one) route ``/vault`` and ``/vault/`` differently;
        # stripping the slash turns a valid JSON endpoint into HTTP 405.  The
        # legacy path-style API normalises its URI in ApiVault, so retain its
        # previous slash-insensitive behaviour there.
        address = self._field("#resource-address")
        if kind == "api":
            address = address.rstrip("/")
        elif kind == "keyvault" and not address:
            address = vaults.DEFAULT_KEYVAULT_URL
        mode = str(self.query_one("#resource-api-mode", Select).value)
        secret = self._field("#resource-secret")
        if not _NAME_RE.match(name):
            self._fail(tr("resource.need_name_vault"))
            return
        if not _valid_url(address):
            self._fail(tr("resource.need_url"), "#resource-address")
            return
        if not secret:
            self._fail(tr("resource.need_secret_vault"), "#resource-secret")
            return
        username = self._field("#resource-username")
        if kind == "http" and mode == "query" and not username:
            self._fail(tr("resource.need_username"), "#resource-username")
            return
        searchable = self.query_one("#resource-searchable", Checkbox).value
        services = _service_list(self._field("#resource-supported-services"))
        if searchable and kind not in {"http", "keyvault"}:
            self._fail(tr("resource.search_http_only"))
            return
        if searchable and not services:
            self._fail(tr("resource.need_services"), "#resource-supported-services")
            return
        try:
            mapping = _pairs(self.query_one("#resource-service-map", TextArea).text)
        except ValueError as exc:
            self._fail(str(exc), "#resource-service-map")
            return
        try:
            timeout = _optional_float(self._field("#resource-timeout"), tr("resource.label.timeout"))
        except ValueError as exc:
            self._fail(str(exc), "#resource-timeout")
            return
        result = {key: value for key, value in self.existing.items() if key not in self._KNOWN}
        result.update(
            {
                "type": "api" if kind == "api" else "keyvault" if kind == "keyvault" else "HTTP",
                "name": name,
                # The list's Toggle action is the single enable/disable control.
                "enabled": _bool(self.existing.get("enabled"), True),
                "no_push": True if kind == "keyvault" else self.query_one("#resource-read-only", Checkbox).value,
            }
        )
        if kind == "api":
            result.update({"uri": address, "token": secret})
        elif kind == "keyvault":
            result.update({"host": address, "api_key": secret})
            if searchable:
                result["searchable"] = True
                result["supported_services"] = services
            elif services:
                result["supported_services"] = services
        else:
            result.update({"host": address, "password": secret, "api_mode": mode})
            if username:
                result["username"] = username
            if searchable:
                result["searchable"] = True
                result["supported_services"] = services
            elif services:
                # A service list can still restrict normal playback lookup even
                # when home search is off, so retain it rather than throwing it
                # away just because the search toggle is not checked.
                result["supported_services"] = services
        if mapping:
            result["service_map"] = mapping
        if timeout is not None:
            result["timeout"] = timeout
        self.dismiss(result)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "resource-editor-save":
            self.action_save()
        elif event.button.id == "resource-secret-reveal":
            field = self.query_one("#resource-secret", Input)
            field.password = not field.password
            event.button.label = (
                tr("tmdb.key_modal.toggle_hide", default="Hide")
                if not field.password
                else tr("tmdb.key_modal.toggle_show", default="Show")
            )
        else:
            self.action_cancel()


def _changed_server(entry: dict[str, Any], address: str, token: str) -> tuple[bool, bool]:
    """Return (new server, new account); a rename alone changes neither."""
    old_address = _text(entry.get("endpoint") or entry.get("url") or entry.get("host")).rstrip("/")
    old_token = _text(entry.get("token") or entry.get("api_key") or entry.get("secret"))
    return bool(entry and address != old_address), bool(entry and token != old_token)


class _RemoteServiceServerEditor(ModalScreen[dict[str, Any] | None]):
    """Add or edit one custom third-party URSP v1 remote service server."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
    ]

    _KNOWN = {
        "id", "name", "endpoint", "url", "token", "api_key", "secret", "timeout",
        "allow_http", "trust_declared_hosts", "enabled", "disabled_services",
        "cookie_read_allowed", "approved_hosts", "approved_permissions",
    }

    def __init__(self, existing: dict[str, Any] | None = None):
        super().__init__()
        self.existing = dict(existing or {})
        self.editing = bool(existing)

    def compose(self) -> ComposeResult:
        title = (
            tr("resource.edit_service", default="Edit remote service server")
            if self.editing
            else tr("resource.add_service", default="Add remote service server")
        )
        existing_secret = _text(self.existing.get("token") or self.existing.get("api_key"))
        with Vertical(id="resource-editor-card"):
            with Horizontal(classes="modal-head"):
                yield Label(title, id="resource-editor-title")
                yield CloseMark(id="resource-editor-close")
            yield Label(
                tr(
                    "resource.service_help",
                    default="Connect any self-hosted server implementing UniDL Remote Service Protocol (URSP v1). Provider traffic still runs through your local network.",
                ),
                id="resource-editor-help",
            )
            with VerticalScroll(id="resource-editor-fields"):
                yield Label(tr("resource.field.name"), classes="resource-field-label")
                yield Input(value=_text(self.existing.get("name")), id="resource-name")
                yield Label(
                    tr("resource.field.service_endpoint", default="URSP v1 Endpoint URL"),
                    classes="resource-field-label",
                )
                yield Input(
                    value=_text(self.existing.get("endpoint") or self.existing.get("url")),
                    placeholder="https://services.example.com",
                    id="resource-address",
                )
                yield Label(
                    tr("resource.field.service_token", default="Bearer token / API key (optional)"),
                    classes="resource-field-label",
                )
                with Horizontal(id="resource-secret-row"):
                    yield Input(
                        value=existing_secret,
                        password=True,
                        placeholder=tr("resource.placeholder.token"),
                        id="resource-secret",
                    )
                    yield Button(
                        tr("tmdb.key_modal.toggle_show", default="Show"),
                        id="resource-secret-reveal",
                    )
                yield Label(tr("resource.field.timeout"), classes="resource-field-label")
                yield Input(value=_text(self.existing.get("timeout") or "30"), id="resource-timeout")
                yield VaultCheckbox(
                    tr(
                        "resource.service_allow_http",
                        default="Allow plain HTTP (LAN / localhost self-hosted only)",
                    ),
                    value=_bool(self.existing.get("allow_http"), False),
                    id="resource-allow-http",
                )
                yield VaultCheckbox(
                    tr(
                        "resource.service_trust_hosts",
                        default="Trust declared hosts from this server (cookie reads still require opt-in)",
                    ),
                    value=_bool(self.existing.get("trust_declared_hosts"), True),
                    id="resource-trust-hosts",
                )
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(phrase("Save"), variant="primary", id="resource-editor-save")
                yield Button(phrase("Cancel"), id="resource-editor-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-name", Input).focus()

    def _field(self, selector: str) -> str:
        return self.query_one(selector, Input).value.strip()

    def _fail(self, message: str, selector: str = "#resource-name") -> None:
        self.query_one("#resource-editor-error", Static).update(f"[$bad]{visual_markup(message)}[/]")
        self.query_one(selector).focus()

    def action_save(self) -> None:
        name = self._field("#resource-name")
        address = self._field("#resource-address").rstrip("/")
        token = self._field("#resource-secret")
        allow_http = self.query_one("#resource-allow-http", Checkbox).value
        trust_hosts = self.query_one("#resource-trust-hosts", Checkbox).value
        if not _NAME_RE.match(name):
            self._fail(tr("resource.need_name_service", default="Enter a name for this remote service server."))
            return
        if not _valid_url(address):
            self._fail(tr("resource.need_url"), "#resource-address")
            return
        parsed = urlparse(address)
        if parsed.scheme != "https" and not allow_http:
            self._fail(
                tr(
                    "resource.need_https_service",
                    default="HTTPS is required unless 'Allow plain HTTP' is enabled for a LAN/localhost server.",
                ),
                "#resource-address",
            )
            return
        try:
            timeout = _optional_float(self._field("#resource-timeout"), tr("resource.field.timeout"))
        except ValueError as exc:
            self._fail(str(exc), "#resource-timeout")
            return

        preserved = {k: v for k, v in self.existing.items() if k not in self._KNOWN}
        moved, changed_key = _changed_server(self.existing, address, token)
        if moved and token and not changed_key:
            self._fail(tr("remote_unidl.new_key"), "#resource-secret")
            return
        if moved or changed_key:
            for key in ("approved_hosts", "approved_permissions", "cookie_read_allowed", "trust_declared_hosts"):
                preserved.pop(key, None)
        slug = _text(self.existing.get("id")) or "srv_" + secrets.token_hex(10)
        result: dict[str, Any] = {
            **preserved,
            "id": slug,
            "name": name,
            "endpoint": address,
            "enabled": _bool(self.existing.get("enabled"), True),
        }
        if token:
            result["token"] = token
        if allow_http:
            result["allow_http"] = True
        result["trust_declared_hosts"] = bool(trust_hosts and not moved and not changed_key)
        if moved or changed_key:
            result["service_instance"] = secrets.token_hex(12)
        if timeout is not None:
            result["timeout"] = timeout
        for extra_key in ("disabled_services", "cookie_read_allowed", "approved_hosts", "approved_permissions"):
            if not (moved or changed_key) and self.existing.get(extra_key):
                result[extra_key] = list(self.existing[extra_key])
        self.dismiss(result)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "resource-editor-save":
            self.action_save()
        elif event.button.id == "resource-secret-reveal":
            field = self.query_one("#resource-secret", Input)
            field.password = not field.password
            event.button.label = (
                tr("tmdb.key_modal.toggle_hide", default="Hide")
                if not field.password
                else tr("tmdb.key_modal.toggle_show", default="Show")
            )
        else:
            self.action_cancel()


class _CustomDrmServerEditor(ModalScreen[dict[str, Any] | None]):
    """Create or edit a third-party Custom Remote DRM (URDP v1) server."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
    ]

    _KNOWN = {
        "id", "name", "endpoint", "url", "token", "api_key", "secret",
        "systems", "enabled", "allow_http", "timeout",
    }

    def __init__(self, existing: dict[str, Any] | None = None):
        super().__init__()
        self.existing = dict(existing or {})
        self.editing = bool(existing)

    def compose(self) -> ComposeResult:
        title = (
            tr("resource.edit_custom_drm", default="Edit custom remote DRM server")
            if self.editing
            else tr("resource.add_custom_drm", default="Add custom remote DRM server")
        )
        existing_secret = _text(
            self.existing.get("token") or self.existing.get("api_key") or self.existing.get("secret")
        )
        raw_systems = self.existing.get("systems")
        if isinstance(raw_systems, (list, tuple)):
            systems_text = ", ".join(str(s).strip() for s in raw_systems if str(s).strip())
        else:
            systems_text = _text(raw_systems)
        with Vertical(id="resource-editor-card"):
            with Horizontal(classes="modal-head"):
                yield Label(title, id="resource-editor-title")
                yield CloseMark(id="resource-editor-close")
            yield Label(
                tr(
                    "resource.custom_drm_help",
                    default="Connect any self-hosted server implementing UniDL Remote DRM Protocol (URDP v1) for FairPlay, Nagra, or other custom DRM engines.",
                ),
                id="resource-editor-help",
            )
            with VerticalScroll(id="resource-editor-fields"):
                yield Label(tr("resource.field.name"), classes="resource-field-label")
                yield Input(value=_text(self.existing.get("name")), id="resource-name")
                yield Label(
                    tr("resource.field.custom_drm_endpoint", default="URDP v1 Endpoint URL"),
                    classes="resource-field-label",
                )
                yield Input(
                    value=_text(self.existing.get("endpoint") or self.existing.get("url")),
                    placeholder="https://drm.example.com",
                    id="resource-address",
                )
                yield Label(
                    tr("resource.field.service_token", default="Bearer token / API key (optional)"),
                    classes="resource-field-label",
                )
                with Horizontal(id="resource-secret-row"):
                    yield Input(
                        value=existing_secret,
                        password=True,
                        placeholder=tr("resource.placeholder.token"),
                        id="resource-secret",
                    )
                    yield Button(
                        tr("tmdb.key_modal.toggle_show", default="Show"),
                        id="resource-secret-reveal",
                    )
                yield Label(
                    tr("resource.field.custom_drm_systems", default="DRM systems (optional, comma-separated)"),
                    classes="resource-field-label",
                )
                yield Input(
                    value=systems_text,
                    placeholder="fairplay, nagra",
                    id="resource-drm-systems",
                )
                yield Label(tr("resource.field.timeout"), classes="resource-field-label")
                yield Input(value=_text(self.existing.get("timeout") or "25"), id="resource-timeout")
                yield VaultCheckbox(
                    tr(
                        "resource.service_allow_http",
                        default="Allow plain HTTP (LAN / localhost self-hosted only)",
                    ),
                    value=_bool(self.existing.get("allow_http"), False),
                    id="resource-allow-http",
                )
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(phrase("Save"), variant="primary", id="resource-editor-save")
                yield Button(phrase("Cancel"), id="resource-editor-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-name", Input).focus()

    def _field(self, selector: str) -> str:
        return self.query_one(selector, Input).value.strip()

    def _fail(self, message: str, selector: str = "#resource-name") -> None:
        self.query_one("#resource-editor-error", Static).update(f"[$bad]{visual_markup(message)}[/]")
        self.query_one(selector).focus()

    def action_save(self) -> None:
        name = self._field("#resource-name")
        address = self._field("#resource-address").rstrip("/")
        token = self._field("#resource-secret")
        systems_raw = self._field("#resource-drm-systems")
        allow_http = self.query_one("#resource-allow-http", Checkbox).value
        if not _NAME_RE.match(name):
            self._fail(tr("resource.need_name_custom_drm", default="Enter a name for this custom remote DRM server."))
            return
        if not _valid_url(address):
            self._fail(tr("resource.need_url"), "#resource-address")
            return
        parsed = urlparse(address)
        if parsed.scheme != "https" and not allow_http:
            self._fail(
                tr(
                    "resource.need_https_service",
                    default="HTTPS is required unless 'Allow plain HTTP' is enabled for a LAN/localhost server.",
                ),
                "#resource-address",
            )
            return
        try:
            timeout = _optional_float(self._field("#resource-timeout"), tr("resource.field.timeout"))
        except ValueError as exc:
            self._fail(str(exc), "#resource-timeout")
            return

        systems = [s.strip().lower() for s in re.split(r"[,;\s]+", systems_raw) if s.strip()]
        preserved = {k: v for k, v in self.existing.items() if k not in self._KNOWN}
        moved, changed_key = _changed_server(self.existing, address, token)
        if moved and token and not changed_key:
            self._fail(tr("remote_unidl.new_key"), "#resource-secret")
            return
        if moved or changed_key:
            for key in ("approved_hosts", "approved_permissions", "cookie_read_allowed", "trust_declared_hosts"):
                preserved.pop(key, None)
        slug = _text(self.existing.get("id")) or "srv_" + secrets.token_hex(10)
        result: dict[str, Any] = {
            **preserved,
            "id": slug,
            "name": name,
            "endpoint": address,
            "enabled": _bool(self.existing.get("enabled"), True),
        }
        if token:
            result["token"] = token
        if systems:
            result["systems"] = list(dict.fromkeys(systems))
        if allow_http:
            result["allow_http"] = True
        if timeout is not None:
            result["timeout"] = timeout
        self.dismiss(result)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "resource-editor-save":
            self.action_save()
        elif event.button.id == "resource-secret-reveal":
            field = self.query_one("#resource-secret", Input)
            field.password = not field.password
            event.button.label = (
                tr("tmdb.key_modal.toggle_hide", default="Hide")
                if not field.password
                else tr("tmdb.key_modal.toggle_show", default="Show")
            )
        else:
            self.action_cancel()


VAULT_POLICY_FIELDS = (
    ("local_vault", "resource.policy.local", "resource-policy-local"),
    ("remote_vault", "resource.policy.remote", "resource-policy-remote"),
    ("remote_vault_home_search", "resource.policy.home_search", "resource-policy-home-search"),
    ("remote_vault_manual_add", "resource.policy.manual_add", "resource-policy-manual-add"),
    ("remote_vault_auto_store", "resource.policy.auto_store", "resource-policy-auto-store"),
    ("remote_vault_auto_lookup", "resource.policy.auto_lookup", "resource-policy-auto-lookup"),
    ("vault_read_targets", "resource.policy.read", "resource-policy-read-button"),
    ("vault_write_targets", "resource.policy.write", "resource-policy-write-button"),
    ("vault_search_targets", "resource.policy.search", "resource-policy-search-button"),
)


class VaultPolicyScreen(ModalScreen[bool]):
    """The old vault switches/target pickers, made one coherent policy panel."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "apply", "Apply", show=False, priority=True),
    ]

    def __init__(self, globals_scope: Settings):
        super().__init__()
        self.globals = globals_scope
        self.values = {
            "local_vault": bool(globals_scope.get("local_vault", True)),
            "remote_vault": bool(globals_scope.get("remote_vault", False)),
            # Keep these opt-ins independent. Their defaults preserve the old
            # remote_vault behavior for existing configurations while allowing a
            # user to disable one network operation without disabling the others.
            "remote_vault_home_search": bool(
                globals_scope.get("remote_vault_home_search", True)
            ),
            "remote_vault_manual_add": bool(
                globals_scope.get("remote_vault_manual_add", True)
            ),
            "remote_vault_auto_store": bool(
                globals_scope.get("remote_vault_auto_store", True)
            ),
            "remote_vault_auto_lookup": bool(
                globals_scope.get("remote_vault_auto_lookup", True)
            ),
            "vault_read_targets": str(globals_scope.get("vault_read_targets", "") or ""),
            "vault_write_targets": str(globals_scope.get("vault_write_targets", "") or ""),
            "vault_search_targets": str(globals_scope.get("vault_search_targets", "") or ""),
        }

    def compose(self) -> ComposeResult:
        with Vertical(id="resource-policy-card"):
            with Horizontal(classes="modal-head"):
                yield Label(tr("resource.policy.title"), id="resource-policy-title")
                yield CloseMark(id="resource-policy-close")
            yield Label(tr("resource.policy.help"), id="resource-policy-help")
            with VerticalScroll(id="resource-policy-scroll"):
                yield Static(tr("resource.policy.gates"), classes="resource-policy-section")
                with Horizontal(id="resource-policy-gates"):
                    with Vertical(classes="resource-policy-gate"):
                        yield VaultCheckbox(
                            tr("resource.policy.local"),
                            value=self.values["local_vault"],
                            id="resource-policy-local",
                        )
                    with Vertical(classes="resource-policy-gate"):
                        yield VaultCheckbox(
                            tr("resource.policy.remote"),
                            value=self.values["remote_vault"],
                            id="resource-policy-remote",
                        )
                yield Static(tr("resource.policy.remote_operations"), classes="resource-policy-section")
                yield Static(tr("resource.policy.remote_operations_help"), id="resource-policy-remote-operations-help")
                # Keep one operation per row.  The labels are intentionally
                # descriptive, and two half-width columns make them disappear on
                # normal terminal widths when a checkbox's label cannot wrap.
                with Vertical(id="resource-policy-remote-operations"):
                    yield VaultCheckbox(
                        tr("resource.policy.home_search"),
                        value=self.values["remote_vault_home_search"],
                        id="resource-policy-home-search",
                    )
                    yield VaultCheckbox(
                        tr("resource.policy.manual_add"),
                        value=self.values["remote_vault_manual_add"],
                        id="resource-policy-manual-add",
                    )
                    yield VaultCheckbox(
                        tr("resource.policy.auto_store"),
                        value=self.values["remote_vault_auto_store"],
                        id="resource-policy-auto-store",
                    )
                    yield VaultCheckbox(
                        tr("resource.policy.auto_lookup"),
                        value=self.values["remote_vault_auto_lookup"],
                        id="resource-policy-auto-lookup",
                    )
                yield Static(tr("resource.policy.destinations"), classes="resource-policy-section")
                with Horizontal(classes="resource-policy-row"):
                    with Vertical(classes="resource-policy-target-copy"):
                        yield Label(tr("resource.policy.read"), classes="resource-policy-target-title")
                        yield Static("", id="resource-policy-read")
                    yield Button(phrase("Select"), id="resource-policy-read-button")
                with Horizontal(classes="resource-policy-row"):
                    with Vertical(classes="resource-policy-target-copy"):
                        yield Label(tr("resource.policy.write"), classes="resource-policy-target-title")
                        yield Static("", id="resource-policy-write")
                    yield Button(phrase("Select"), id="resource-policy-write-button")
                with Horizontal(classes="resource-policy-row"):
                    with Vertical(classes="resource-policy-target-copy"):
                        yield Label(tr("resource.policy.search"), classes="resource-policy-target-title")
                        yield Static("", id="resource-policy-search")
                    yield Button(phrase("Select"), id="resource-policy-search-button")
            with Horizontal(id="resource-policy-actions"):
                yield Button(phrase("Apply"), variant="primary", id="resource-policy-apply")
                yield Button(phrase("Cancel"), id="resource-policy-cancel")

    def on_mount(self) -> None:
        self._refresh_labels()
        self.query_one("#resource-policy-local", Checkbox).focus()

    def focus_setting(self, key: str) -> None:
        widget_id = next((widget for setting, _label, widget in VAULT_POLICY_FIELDS if setting == key), "")
        if widget_id:
            self.query_one(f"#{widget_id}").focus()

    def _descriptors(self, kind: str):
        descriptors = vaults.configured_vaults(self.app.config)
        if kind == "write":
            return [descriptor for descriptor in descriptors if descriptor.writable]
        if kind == "search":
            return [descriptor for descriptor in descriptors if descriptor.searchable]
        return descriptors

    def _summary(self, key: str, kind: str) -> str:
        descriptors = self._descriptors(kind)
        selected = vaults.parse_targets(self.values[key])
        if selected is None:
            return tr("resource.policy.all", count=sum(descriptor.enabled for descriptor in descriptors))
        if not selected:
            return tr("resource.policy.disabled")
        names = [descriptor.name for descriptor in descriptors if descriptor.name.casefold() in {name.casefold() for name in selected}]
        extra = tr("resource.policy.more", count=len(names) - 2) if len(names) > 2 else ""
        return " + ".join(names[:2]) + extra or tr("resource.policy.disabled")

    def _refresh_labels(self) -> None:
        self.query_one("#resource-policy-read", Static).update(visual_markup(self._summary("vault_read_targets", "read")))
        self.query_one("#resource-policy-write", Static).update(visual_markup(self._summary("vault_write_targets", "write")))
        self.query_one("#resource-policy-search", Static).update(visual_markup(self._summary("vault_search_targets", "search")))

    def _pick(self, key: str, kind: str) -> None:
        def done(result: VaultTargetResult | None) -> None:
            if result is not None:
                self.values[key] = vaults.serialize_targets(result.selected)
                self._refresh_labels()

        self.app.push_screen(
            VaultTargetScreen(
                self._descriptors(kind),
                vaults.parse_targets(self.values[key]),
                title={
                    "read": tr("resource.pick.read"),
                    "write": tr("resource.pick.write"),
                    "search": tr("resource.pick.search"),
                }[kind],
                writable_only=kind == "write",
            ),
            done,
        )

    def action_apply(self) -> None:
        self.values["local_vault"] = self.query_one("#resource-policy-local", Checkbox).value
        self.values["remote_vault"] = self.query_one("#resource-policy-remote", Checkbox).value
        self.values["remote_vault_home_search"] = self.query_one(
            "#resource-policy-home-search", Checkbox
        ).value
        self.values["remote_vault_manual_add"] = self.query_one(
            "#resource-policy-manual-add", Checkbox
        ).value
        self.values["remote_vault_auto_store"] = self.query_one(
            "#resource-policy-auto-store", Checkbox
        ).value
        self.values["remote_vault_auto_lookup"] = self.query_one(
            "#resource-policy-auto-lookup", Checkbox
        ).value
        for key, value in self.values.items():
            self.globals.set(key, value)
        self.dismiss(True)

    def action_close(self) -> None:
        """Commit policy changes when the top-right close mark is used.

        The close mark is an explicit way to finish editing this settings
        panel, not the same as Escape/Cancel.  Persist the checkbox values so
        reopening the policy screen reflects what the user selected.
        """
        self.action_apply()

    def action_cancel(self) -> None:
        self.dismiss(False)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button = event.button.id or ""
        if button == "resource-policy-read-button":
            self._pick("vault_read_targets", "read")
        elif button == "resource-policy-write-button":
            self._pick("vault_write_targets", "write")
        elif button == "resource-policy-search-button":
            self._pick("vault_search_targets", "search")
        elif button == "resource-policy-apply":
            self.action_apply()
        else:
            self.action_cancel()


class VaultDiscoveryFinished(Message, bubble=False):
    def __init__(self, candidates: list[vaults.VaultDescriptor], error: str | None = None):
        super().__init__()
        self.candidates = candidates
        self.error = error


class CustomDrmTestFinished(Message, bubble=False):
    def __init__(self, name: str, systems: list[str], error: str | None = None):
        super().__init__()
        self.name = name
        self.systems = systems
        self.error = error


class ResourceManagerScreen(Screen[None]):
    """Manage remote CDMs plus local/remote vault backends from global settings."""

    BINDINGS = [
        Binding("ctrl+b", "app.global_back", "Back", show=False),
        Binding("escape", "app.global_quit", "Quit", show=False),
        Binding("enter", "noop", "Use / edit", show=True),
        Binding("ctrl+n", "add", "Add remote", show=True),
        Binding("i", "add_local", "Import local DBs", show=True),
        Binding("ctrl+o", "add_local", "Import local DBs", show=False),
        Binding("ctrl+e", "edit", "Edit", show=True),
        Binding("ctrl+d", "toggle", "Enable / disable", show=True),
        Binding("ctrl+x", "delete", "Delete", show=True),
        Binding("p", "policy", "Vault policy", show=True),
    ]

    def action_noop(self) -> None:
        """Footer-only hint; Enter is handled by the focused list or button."""

    def __init__(self) -> None:
        super().__init__()
        self._tab = "cdm"
        self._rows: list[ResourceRow | None] = []
        self._scanning_local_vaults = False

    def compose(self) -> ComposeResult:
        yield Chrome(show_search=False, show_settings=False)
        yield Static(tr("resource.title"), id="masthead")
        yield Tabs(
            Tab(tr("resource.tab.cdm"), id="resource-tab-cdm"),
            Tab(tr("resource.tab.vault"), id="resource-tab-vault"),
            Tab(tr("resource.tab.service", default="Services"), id="resource-tab-service"),
            Tab(tr("resource.tab.custom_drm", default="Custom DRMs"), id="resource-tab-drm"),
            id="resource-tabs",
        )
        yield Static("", id="resource-manager-help")
        with Horizontal(id="statusline"):
            yield Static("", id="crumbs-pill", classes="pill")
        with Vertical(id="resource-manager-body"):
            yield ResourceOptionList(id="resource-list")
            with HorizontalScroll(id="resource-manager-actions"):
                yield Button(tr("resource.use_cdm"), id="resource-use")
                yield Button(tr("resource.add_remote"), id="resource-add")
                yield Button(tr("resource.import_local"), id="resource-add-local")
                yield Button(tr("resource.edit"), id="resource-edit")
                yield Button(tr("resource.toggle"), id="resource-toggle")
                yield Button(tr("resource.delete"), id="resource-delete")
                yield Button(tr("resource.policy_button"), id="resource-policy")
        yield KeyBar(
            ("enter", "use / edit"),
            ("^n", "add remote"),
            ("i", "import local DBs"),
            ("^e", "edit"),
            ("^d", "enable / disable"),
            ("^x", "delete"),
            ("p", "vault policy"),
            ("^b", "back"),
            ("esc", "quit"),
        )

    def on_mount(self) -> None:
        self.rebuild()
        self.query_one("#resource-list", OptionList).focus()

    def focus_setting(self, key: str) -> None:
        if key in {"vault", "policy"}:
            tab = "vault"
        elif key in {"service", "service-remote", "remote_services"}:
            tab = "service"
        elif key in {"drm", "drm-remote", "custom_drm", "custom_drm_servers"}:
            tab = "drm"
        else:
            tab = "cdm"
        self._tab = tab
        self.query_one("#resource-tabs", Tabs).active = f"resource-tab-{tab}"
        self.rebuild()
        if key == "policy":
            self.query_one("#resource-policy", Button).focus()
            return
        options = self.query_one("#resource-list", OptionList)
        index = next((index for index, row in enumerate(self._rows)
                      if row is not None and row.kind == key), None)
        if index is not None:
            options.highlighted = index
            options.scroll_to_highlight()
        options.focus()

    def relocalize(self) -> None:
        refresh_locale_widgets(self)
        self.query_one("#masthead", Static).update(tr("resource.title"))
        self.query_one("#resource-tab-cdm", Tab).label = tr("resource.tab.cdm")
        self.query_one("#resource-tab-vault", Tab).label = tr("resource.tab.vault")
        self.query_one("#resource-tab-service", Tab).label = tr("resource.tab.service", default="Services")
        self.query_one("#resource-tab-drm", Tab).label = tr("resource.tab.custom_drm", default="Custom DRMs")
        self.query_one("#resource-add", Button).label = tr("resource.add_remote")
        self.query_one("#resource-add-local", Button).label = tr("resource.import_local")
        self.query_one("#resource-edit", Button).label = tr("resource.edit")
        self.query_one("#resource-toggle", Button).label = tr("resource.toggle")
        self.query_one("#resource-delete", Button).label = tr("resource.delete")
        self.query_one("#resource-policy", Button).label = tr("resource.policy_button")
        self.rebuild()

    # --------------------------------------------------------------- data rows
    def _remote_cdms(self) -> list[dict[str, Any]]:
        raw = self.app.config.raw
        return _normalised_entries(raw.get("remote_cdm") if "remote_cdm" in raw else raw.get("remote_cdms"))

    def _vault_entries(self) -> list[dict[str, Any]]:
        raw = self.app.config.raw
        return _normalised_entries(raw.get("key_vaults") if "key_vaults" in raw else raw.get("vaults"))

    def _service_server_entries(self) -> list[dict[str, Any]]:
        return _normalised_entries(self.app.config.remote_service_servers())

    def _custom_drm_entries(self) -> list[dict[str, Any]]:
        return _normalised_entries(self.app.config.custom_drm_servers())

    def _custom_drm_rows(self) -> list[ResourceRow | None]:
        entries = self._custom_drm_entries()
        rows: list[ResourceRow | None] = [None]
        if not entries:
            rows.append(
                ResourceRow(
                    "drm-empty",
                    tr("resource.row.no_custom_drm", default="No custom URDP v1 servers configured"),
                    tr("resource.row.no_custom_drm_detail", default="Press ^n or Add remote to add a self-hosted DRM server"),
                    True,
                )
            )
            return rows
        for idx, entry in enumerate(entries):
            name = _text(entry.get("name")) or f"DRM Server {idx + 1}"
            endpoint = _text(entry.get("endpoint") or entry.get("url"))
            host = urlparse(endpoint).netloc or endpoint
            raw_systems = entry.get("systems")
            if isinstance(raw_systems, (list, tuple)):
                sys_list = [str(s).strip().lower() for s in raw_systems if str(s).strip()]
            elif isinstance(raw_systems, str) and raw_systems.strip():
                sys_list = [s.strip().lower() for s in re.split(r"[,;\s]+", raw_systems) if s.strip()]
            else:
                sys_list = []
            sys_summary = ", ".join(sys_list) if sys_list else tr("resource.custom_drm_any", default="auto")
            bits = ["URDP v1", host, sys_summary]
            if _bool(entry.get("allow_http"), False):
                bits.append("HTTP")
            rows.append(
                ResourceRow(
                    "drm-remote",
                    name,
                    " · ".join(bit for bit in bits if bit),
                    _bool(entry.get("enabled"), True),
                    entry,
                )
            )
        return rows

    def _service_rows(self) -> list[ResourceRow | None]:
        from ..core.remote_service import configured_custom_servers

        entries = self._service_server_entries()
        servers = configured_custom_servers(self.app.config)
        manager = getattr(self.app, "remote_service_manager", None)
        rows: list[ResourceRow | None] = [None]
        if not entries:
            rows.append(
                ResourceRow(
                    "service-empty",
                    tr("resource.row.no_remote_services", default="No custom URSP v1 servers configured"),
                    tr("resource.row.no_remote_services_detail", default="Press ^n or Add remote to add a self-hosted server"),
                    True,
                )
            )
            return rows
        for idx, entry in enumerate(entries):
            name = _text(entry.get("name")) or f"Server {idx + 1}"
            endpoint = _text(entry.get("endpoint") or entry.get("url"))
            host = urlparse(endpoint).netloc if _valid_url(endpoint) else tr("resource.need_url")
            server = servers.get(idx)
            cached_count = (
                len(manager.cache.get_source(server.effective_cache_key)[0])
                if manager is not None and server is not None
                else 0
            )
            bits = [
                "URSP v1",
                host,
                tr("resource.service_cached_count", count=cached_count, default=f"{cached_count} cached"),
            ]
            if _bool(entry.get("allow_http"), False):
                bits.append("HTTP")
            rows.append(
                ResourceRow(
                    "service-remote",
                    name,
                    " · ".join(bit for bit in bits if bit),
                    _bool(entry.get("enabled"), True),
                    entry,
                    source_key=server.effective_cache_key if server else None,
                )
            )
        return rows

    def refresh_remote_services_ui(self, *, rebuild: bool = False) -> None:
        if not self.is_attached or not self.is_mounted:
            return
        if self._tab == "service":
            self.rebuild()

    def _cdm_rows(self) -> list[ResourceRow | None]:
        current = self.app.config.device_name_for("") or tr("resource.automatic")
        descriptor = drm_system(str(self.app.globals.get("drm_system") or ""))
        if descriptor is not None and not descriptor.requires_device:
            current = descriptor.option_label()
        rows: list[ResourceRow | None] = [
            None,
            ResourceRow(
                "drm-system",
                tr("resource.row.drm"),
                self.app.globals.label_for("drm_system"),
                True,
            ),
            ResourceRow(
                "cdm-rules",
                tr("resource.row.rules"),
                cdmrules.summary(cdmrules.parse(self.app.globals.get("cdm_rules"))),
                True,
            ),
            ResourceRow("cdm-choice", current, tr("resource.row.choose"), True),
        ]
        local_count = sum(not device.is_remote for device in self.app.devices())
        rows.append(
            ResourceRow(
                "cdm-local",
                tr("resource.row.local_files"),
                tr("resource.row.local_detail", count=local_count, path=self.app.config.paths.cdm),
                True,
            )
        )
        remote = self._remote_cdms()
        if remote:
            rows.append(None)
            for entry in remote:
                name = _text(entry.get("name") or entry.get("device_name") or "remote cdm")
                parsed = parse_entry(entry)
                system = parsed.system if parsed is not None else (_text(entry.get("system")) or tr("resource.automatic_system"))
                scheme = f"KeyXtractor ({parsed.resolved_scheme})" if parsed is not None and parsed.is_keyxtractor else ""
                level = _text(entry.get("security_level")) or (
                    str(parsed.security_level) if parsed is not None and parsed.security_level is not None else ""
                )
                host = urlparse(_text(entry.get("host")) or (parsed.host if parsed is not None else "")).netloc or _text(entry.get("host")) or (parsed.host if parsed is not None else "")
                detail = " · ".join(
                    bit for bit in (system, scheme, tr("resource.level", level=level) if level else "", host) if bit
                )
                rows.append(ResourceRow("cdm-remote", name, detail, _bool(entry.get("enabled"), True), entry))
        return rows

    def _vault_rows(self) -> list[ResourceRow | None]:
        entries = self._vault_entries()
        if not entries:
            entries = [{"type": "sqlite", "name": "local"}]
        local: list[ResourceRow] = []
        remote: list[ResourceRow] = []
        for entry in entries:
            kind = vaults.vault_kind(entry)
            name = _text(entry.get("name")) or kind
            enabled = _bool(entry.get("enabled"), True)
            is_remote = vaults.is_remote_kind(kind)
            if is_remote:
                address = _text(entry.get("host") or entry.get("uri")) or (
                    vaults.DEFAULT_KEYVAULT_URL if kind == "keyvault" else ""
                )
                host = urlparse(address).netloc or address
                label = "KEYVAULT" if kind == "keyvault" else kind.upper()
                flags = [label, host]
                if _bool(entry.get("searchable") or entry.get("search_keys"), False):
                    flags.append(tr("targets.flag.search"))
                if _bool(entry.get("no_push"), False) or kind == "keyvault":
                    flags.append(tr("targets.flag.readonly"))
                remote.append(ResourceRow("vault-remote", name, " · ".join(flag for flag in flags if flag), enabled, entry))
            else:
                path = _text(entry.get("path")) or str(self.app.config.paths.keys_db)
                extra = f" · {tr('targets.flag.readonly')}" if _bool(entry.get("no_push"), False) else ""
                local.append(
                    ResourceRow(
                        "vault-local",
                        name,
                        f"SQLite · {Path(path).name}{extra}",
                        enabled,
                        entry,
                    )
                )
        # Mounting or repainting this tab must not touch the filesystem.
        # Unconfigured DBs are discovered only via the explicit Import action.
        rows: list[ResourceRow | None] = []
        if local:
            rows.append(None)
            rows.extend(local)
        if remote:
            rows.append(None)
            rows.extend(remote)
        return rows

    # ------------------------------------------------------------------ render
    def rebuild(self) -> None:
        option_list = self.query_one("#resource-list", OptionList)
        previous = self._selected()
        wanted = previous.identity if previous is not None else None
        option_list.clear_options()
        if self._tab == "cdm":
            self._rows = self._cdm_rows()
            section = tr("resource.section.cdm")
        elif self._tab == "service":
            self._rows = self._service_rows()
            section = tr("resource.section.remote_services", default="Remote service servers")
        elif self._tab == "drm":
            self._rows = self._custom_drm_rows()
            section = tr("resource.section.custom_drm", default="Custom Remote DRM servers")
        else:
            self._rows = self._vault_rows()
            section = tr("resource.section.vault")
        cdm_help = f"[$muted]{tr('resource.help.cdm')}[/]"
        vault_help = f"[$muted]{tr('resource.help.vault')}[/]"
        service_help = (
            f"[$muted]{tr('resource.help.service', default='Third-party URSP v1 servers configured in unidl.yaml. Official Remote UniDL services are managed in Settings → Remote UniDL.')}[/]"
        )
        drm_help = (
            f"[$muted]{tr('resource.help.custom_drm', default='Third-party URDP v1 servers for FairPlay, Nagra, or custom DRM engines. Official Remote UniDL Cloud DRM is managed in Settings → Remote UniDL.')}[/]"
        )
        active_help = {
            "cdm": cdm_help,
            "vault": vault_help,
            "service": service_help,
            "drm": drm_help,
        }.get(self._tab, cdm_help)
        self.query_one("#resource-manager-help", Static).update(
            stable_help(active_help, (cdm_help, vault_help, service_help, drm_help))
        )
        entry_count = sum(row is not None and row.kind not in {"service-empty", "drm-empty"} for row in self._rows)
        self.query_one("#crumbs-pill", Static).update(
            f"[$dim]{tr('resource.entries', section=section, count=entry_count)}[/]"
        )

        if self._tab == "cdm":
            headers = [tr("resource.section.drm")]
            if any(row is not None and row.kind == "cdm-remote" for row in self._rows):
                headers.append(tr("resource.section.remote_cdms"))
        elif self._tab == "service":
            headers = [tr("resource.section.remote_services", default="Custom URSP v1 servers")]
        elif self._tab == "drm":
            headers = [tr("resource.section.custom_drm", default="Custom URDP v1 servers")]
        else:
            headers = []
            if any(row is not None and row.kind == "vault-local" for row in self._rows):
                headers.append(tr("resource.section.local_vaults"))
            if any(row is not None and row.kind == "vault-remote" for row in self._rows):
                headers.append(tr("resource.section.remote_vaults"))
        for idx, row in enumerate(self._rows):
            if row is None:
                title = headers.pop(0) if headers else section
                option_list.add_option(
                    Option(
                        section_header_markup(title, uppercase=False, leading_blank=idx > 0),
                        disabled=True,
                    )
                )
                continue
            option_list.add_option(Option(self._row_markup(row)))
        self._highlight(wanted)
        self._refresh_actions()

    def _row_markup(self, row: ResourceRow) -> SettingRow:
        if row.kind in {"drm-system", "cdm-rules", "service-empty", "drm-empty"}:
            enabled = ""
        else:
            enabled = f"[$ok]{tr('resource.enabled')}[/]" if row.enabled else f"[$warn]{tr('resource.disabled')}[/]"
        active = f"  [$accent]{tr('resource.active')}[/]" if row.kind == "cdm-choice" else ""
        return setting_row(
            self.query_one("#resource-list", OptionList), row.name,
            f"[$dim]{escape_markup(row.detail)}[/]  {enabled}{active}",
            label_width(item.name for item in self._rows if item is not None),
            indent=4,
        )

    def _highlight(self, wanted: tuple[str, str] | None) -> None:
        option_list = self.query_one("#resource-list", OptionList)
        selected = next(
            (index for index, row in enumerate(self._rows) if row is not None and row.identity == wanted),
            None,
        )
        if selected is None:
            selected = next((index for index, row in enumerate(self._rows) if row is not None), 0)
        option_list.highlighted = selected

    def _selected(self) -> ResourceRow | None:
        index = self.query_one("#resource-list", OptionList).highlighted
        if index is None or index >= len(self._rows):
            return None
        return self._rows[index]

    def _refresh_actions(self) -> None:
        vault_tab = self._tab == "vault"
        service_tab = self._tab == "service"
        drm_tab = self._tab == "drm"
        selected = self._selected()
        use = self.query_one("#resource-use", Button)
        use.label = {
            "drm-system": tr("resource.change_drm"),
            "cdm-rules": tr("resource.edit_rules"),
            "service-remote": tr("resource.sync_service", default="Sync now"),
            "service-empty": tr("resource.add_remote"),
            "drm-remote": tr("resource.test_custom_drm", default="Test server"),
            "drm-empty": tr("resource.add_remote"),
        }.get(selected.kind if selected is not None else "", tr("resource.use_cdm"))
        use.display = not vault_tab
        use.disabled = bool(service_tab and selected and selected.kind == "service-remote" and not selected.source_key)
        self.query_one("#resource-policy", Button).display = vault_tab
        self.query_one("#resource-add", Button).display = True
        import_local = self.query_one("#resource-add-local", Button)
        import_local.display = vault_tab
        import_local.disabled = self._scanning_local_vaults
        import_local.label = tr("resource.scanning_local" if self._scanning_local_vaults else "resource.import_local")
        self.query_one("#resource-toggle", Button).display = True
        self.query_one("#resource-edit", Button).disabled = (
            selected is None or selected.kind not in {"cdm-remote", "vault-remote", "service-remote", "drm-remote"}
        )
        self.query_one("#resource-toggle", Button).disabled = (
            selected is None
            or selected.kind in {"drm-system", "cdm-rules", "cdm-choice", "cdm-local", "service-empty", "drm-empty"}
        )
        self.query_one("#resource-delete", Button).disabled = (
            selected is None or selected.kind not in {"cdm-remote", "vault-remote", "service-remote", "drm-remote"}
        )
        bar = self.query(KeyBar)
        if bar:
            if vault_tab:
                pairs = (
                    ("enter", "enable / disable"),
                    ("^n", "add remote"),
                    ("i", "import local DBs"),
                    ("^e", "edit"),
                    ("^x", "delete"),
                    ("p", "vault policy"),
                    ("^b", "back"),
                    ("esc", "quit"),
                )
            elif service_tab:
                pairs = (
                    ("enter", "sync / add"),
                    ("^n", "add remote"),
                    ("^e", "edit"),
                    ("^d", "enable / disable"),
                    ("^x", "delete"),
                    ("^b", "back"),
                    ("esc", "quit"),
                )
            elif drm_tab:
                pairs = (
                    ("enter", "test / add"),
                    ("^n", "add remote"),
                    ("^e", "edit"),
                    ("^d", "enable / disable"),
                    ("^x", "delete"),
                    ("^b", "back"),
                    ("esc", "quit"),
                )
            else:
                pairs = (
                    ("enter", "use / edit"),
                    ("^n", "add remote"),
                    ("^e", "edit"),
                    ("^d", "enable / disable"),
                    ("^x", "delete"),
                    ("^b", "back"),
                    ("esc", "quit"),
                )
            bar.first(KeyBar).render_pairs(*pairs)

    # ---------------------------------------------------------------- events
    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        event.stop()
        self._tab = str(event.tab.id or "resource-tab-cdm").removeprefix("resource-tab-")
        self.rebuild()

    def on_option_list_option_highlighted(self, _event: OptionList.OptionHighlighted) -> None:
        self._refresh_actions()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Activate a resource selected with keyboard Enter."""
        event.stop()
        self.action_activate()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        action = (event.button.id or "").removeprefix("resource-")
        {
            "use": self.action_activate,
            "add": self.action_add,
            "add-local": self.action_add_local,
            "edit": self.action_edit,
            "toggle": self.action_toggle,
            "delete": self.action_delete,
            "policy": self.action_policy,
        }.get(action, lambda: None)()

    def action_drm_system(self) -> None:
        """Change the global DRM preference beside the device/vault choices."""
        from .settings_screen import _ChoiceEditor

        spec = self.app.globals.spec_by_key.get("drm_system")
        if spec is None:
            return

        def chosen(value: str | None) -> None:
            if value is None:
                return
            self.app.globals.set("drm_system", value)
            descriptor = drm_system(value)
            if (descriptor is None or descriptor.requires_device) and self.app.active_device_system() != value:
                match = next((device for device in self.app.devices() if device.system == value), None)
                if match is not None:
                    self.app.set_device(match.name)
                    self.notify(tr("resource.notify.drm_cdm", system=value, device=match.name), timeout=4)
                else:
                    self.notify(tr("resource.notify.drm_none", system=value), severity="warning", timeout=6)
            self.rebuild()

        self.app.push_screen(_ChoiceEditor(spec, self.app.globals.get("drm_system")), chosen)

    def action_cdm_rules(self) -> None:
        from .cdm_rules_screen import CdmRulesScreen

        self.app.push_screen(
            CdmRulesScreen(str(self.app.globals.get("cdm_rules") or "")),
            lambda value: self._save_cdm_rules(value),
        )

    def _save_cdm_rules(self, value: str | None) -> None:
        if value is not None:
            self.app.globals.set("cdm_rules", value)
            self.rebuild()

    def action_activate(self) -> None:
        row = self._selected()
        if row is None:
            return
        if self._tab == "vault":
            self.action_toggle()
            return
        if row.kind == "drm-system":
            self.action_drm_system()
        elif row.kind == "cdm-rules":
            self.action_cdm_rules()
        elif row.kind in {"cdm-choice", "cdm-local"}:
            self._choose_cdm()
        elif row.kind == "cdm-remote":
            self.action_edit()
        elif row.kind == "service-empty":
            self.action_add()
        elif row.kind == "service-remote":
            if not row.source_key:
                return
            self.app.trigger_remote_services_refresh(
                manual=True,
                source_key=row.source_key,
                on_done=lambda _summary: self.refresh_remote_services_ui(rebuild=True),
            )
        elif row.kind == "drm-empty":
            self.action_add()
        elif row.kind == "drm-remote" and row.entry is not None:
            self._test_custom_drm_server(row.entry)

    def _test_custom_drm_server(self, entry: dict[str, Any]) -> None:
        name = _text(entry.get("name")) or "Custom DRM"
        endpoint = _text(entry.get("endpoint") or entry.get("url"))
        token = _text(entry.get("token") or entry.get("api_key") or entry.get("secret"))
        allow_http = _bool(entry.get("allow_http"), False)
        try:
            timeout = float(entry.get("timeout") or 25.0)
        except (TypeError, ValueError):
            timeout = 25.0
        spec = CustomRemoteDrmSpec(
            id=_text(entry.get("id")) or "custom_drm",
            name=name,
            endpoint=endpoint,
            token=token,
            enabled=True,
            allow_http=allow_http,
            timeout=timeout,
            is_official=False,
        )
        self.notify(tr("resource.notify.testing_custom_drm", name=name, default=f"Testing {name}..."), timeout=3)

        def probe() -> None:
            try:
                client = CustomRemoteDrmClient(spec)
                systems = [info.system for info in client.list_systems() if info.enabled]
                msg = CustomDrmTestFinished(name, systems)
            except (CustomRemoteDrmError, ValueError, OSError) as exc:
                msg = CustomDrmTestFinished(name, [], str(exc) or type(exc).__name__)
            try:
                self.post_message(msg)
            except RuntimeError:
                pass

        Thread(target=probe, name="unidl-custom-drm-test", daemon=True).start()

    @on(CustomDrmTestFinished)
    def _custom_drm_test_finished(self, event: CustomDrmTestFinished) -> None:
        if not self.is_attached:
            return
        if event.error is not None:
            self.notify(
                tr("resource.notify.custom_drm_test_fail", name=event.name, error=event.error, default=f"{event.name}: {event.error}"),
                severity="error",
                timeout=8,
            )
            return
        found = ", ".join(event.systems) if event.systems else "none"
        self.notify(
            tr("resource.notify.custom_drm_test_ok", name=event.name, systems=found, default=f"{event.name} OK · systems: {found}"),
            timeout=6,
        )

    def _choose_cdm(self) -> None:
        from .cdm_screen import CdmScreen

        current = str(self.app.globals.get("cdm_device", "") or "")

        def chosen(name: str | None) -> None:
            if name is not None:
                self.app.set_device(name)
                # The manager's "Choose CDM" is the app-wide picker, so it must
                # have the same system-pairing behavior as the home-screen chip.
                # Otherwise picking a .prd while Widevine was active would leave
                # a globally mismatched DRM/CDM pair.  This does not touch any
                # service-specific cdm_widevine/cdm_playready setting.
                found = next((device for device in self.app.devices() if device.name == name), None)
                if found is not None and found.system != str(
                    self.app.globals.get("drm_system", "widevine")
                ):
                    self.app.globals.set("drm_system", found.system)
                    self.notify(
                        tr("resource.notify.switched", name=name, system=found.system),
                        timeout=5,
                    )
                self.rebuild()

        self.app.push_screen(
            CdmScreen(current=current, system=str(self.app.globals.get("drm_system", "widevine"))),
            chosen,
        )

    def action_add(self) -> None:
        if self._tab == "cdm":
            self.app.push_screen(_RemoteCdmEditor(), self._save_remote_cdm)
        elif self._tab == "service":
            self.app.push_screen(_RemoteServiceServerEditor(), self._save_remote_service_server)
        elif self._tab == "drm":
            self.app.push_screen(_CustomDrmServerEditor(), self._save_custom_drm_server)
        else:
            self.app.push_screen(_RemoteVaultEditor(), self._save_remote_vault)

    def action_add_local(self) -> None:
        """Find unconfigured SQLite vaults without blocking the UI or shutdown."""
        if self._tab != "vault":
            self.notify(tr("resource.notify.open_vaults"), timeout=4)
            return
        if self._scanning_local_vaults:
            return
        config = copy(self.app.config)
        scan_lock = self.app.local_vault_scan_lock
        if not scan_lock.acquire(blocking=False):
            self.notify(tr("resource.notify.scan_busy"), timeout=4)
            return
        self._scanning_local_vaults = True

        def scan() -> None:
            try:
                message = VaultDiscoveryFinished(vaults.discovered_local_vaults(config))
            except Exception as exc:
                message = VaultDiscoveryFinished([], str(exc) or type(exc).__name__)
            finally:
                scan_lock.release()
            try:
                self.post_message(message)
            except RuntimeError:
                pass  # The UI event loop closed while the disk read finished.

        # A network drive can block in the OS even after a task is cancelled.
        # A daemon thread keeps that read out of the loop's shutdown wait.
        try:
            Thread(target=scan, name="unidl-local-vault-discovery", daemon=True).start()
        except RuntimeError as exc:
            scan_lock.release()
            self._vault_discovery_finished(VaultDiscoveryFinished([], str(exc) or type(exc).__name__))
        else:
            self._refresh_actions()

    @on(VaultDiscoveryFinished)
    def _vault_discovery_finished(self, event: VaultDiscoveryFinished) -> None:
        self._scanning_local_vaults = False
        if not self.is_attached:
            return
        self._refresh_actions()
        if self._tab != "vault" or self.app.screen is not self:
            return
        if event.error is not None:
            self.notify(tr("resource.notify.import_fail", error=event.error), severity="error", timeout=8)
            return
        candidates = event.candidates
        if not candidates:
            self.notify(
                tr("resource.notify.no_sqlite", path=self.app.config.paths.home / "db"),
                timeout=6,
            )
            return

        def done(result: VaultTargetResult | None) -> None:
            if result is None:
                return
            if result.selected is None:
                selected = candidates
            else:
                wanted = {name.casefold() for name in result.selected}
                selected = [candidate for candidate in candidates if candidate.name.casefold() in wanted]
            self._import_local_candidates(selected)

        self.app.push_screen(
            VaultTargetScreen(
                candidates,
                (),
                title=tr("resource.import_title"),
                writable_only=False,
            ),
            done,
        )

    def action_edit(self) -> None:
        row = self._selected()
        if row is None or row.entry is None:
            self.notify(tr("resource.notify.local_edit"), timeout=5)
            return
        if row.kind == "cdm-remote":
            self.app.push_screen(_RemoteCdmEditor(row.entry), lambda value: self._save_remote_cdm(value, row.name))
        elif row.kind == "vault-remote":
            self.app.push_screen(_RemoteVaultEditor(row.entry), lambda value: self._save_remote_vault(value, row.name))
        elif row.kind == "service-remote":
            self.app.push_screen(
                _RemoteServiceServerEditor(row.entry),
                lambda value: self._save_remote_service_server(value, row.name),
            )
        elif row.kind == "drm-remote":
            self.app.push_screen(
                _CustomDrmServerEditor(row.entry),
                lambda value: self._save_custom_drm_server(value, row.name),
            )

    def action_toggle(self) -> None:
        row = self._selected()
        if row is None or row.kind in {"drm-system", "cdm-rules", "cdm-choice", "cdm-local", "service-empty", "drm-empty"}:
            self.notify(tr("resource.notify.local_toggle"), timeout=5)
            return
        if row.kind == "cdm-remote":
            entries = self._remote_cdms()
        elif row.kind == "service-remote":
            entries = self._service_server_entries()
        elif row.kind == "drm-remote":
            entries = self._custom_drm_entries()
        else:
            entries = self._vault_entries()
        if not entries and row.kind == "vault-local":
            entries = [{"type": "sqlite", "name": "local"}]
        index = self._entry_index(entries, row.name)
        if index is None:
            self.notify(tr("resource.notify.missing"), severity="warning", timeout=5)
            self.rebuild()
            return
        entries[index]["enabled"] = not _bool(entries[index].get("enabled"), True)
        try:
            if row.kind == "cdm-remote":
                self.app.config.save_remote_cdms(entries)
                if not entries[index]["enabled"] and _text(
                    self.app.globals.get("cdm_device", "")
                ).casefold() == row.name.casefold():
                    # A disabled endpoint is intentionally not selectable; do
                    # not leave the status line pointing at it until restart.
                    self.app.set_device("")
            elif row.kind == "service-remote":
                self.app.config.save_remote_service_servers(entries)
            elif row.kind == "drm-remote":
                self.app.config.save_custom_drm_servers(entries)
            else:
                self.app.config.save_vault_specs(entries)
            self.app.refresh_resources()
        except (OSError, ValueError) as exc:
            self.notify(tr("resource.notify.update_fail", name=row.name, error=exc), severity="error", timeout=7)
            return
        state = tr("resource.enabled") if entries[index]["enabled"] else tr("resource.disabled")
        self.notify(tr("resource.notify.state", name=row.name, state=state), timeout=3)
        self.rebuild()

    def action_delete(self) -> None:
        row = self._selected()
        if row is None or row.kind not in {"cdm-remote", "vault-remote", "service-remote", "drm-remote"}:
            self.notify(tr("resource.notify.delete_local"), timeout=5)
            return

        def confirmed(ok: bool) -> None:
            if ok:
                self._delete_row(row)

        noun = {
            "cdm-remote": tr("resource.noun.cdm"),
            "vault-remote": tr("resource.noun.vault"),
            "service-remote": tr("resource.noun.service", default="remote service server"),
            "drm-remote": tr("resource.noun.custom_drm", default="custom remote DRM server"),
        }[row.kind]
        self.app.push_screen(
            _DeleteConfirm(noun, row.name),
            confirmed,
        )

    def action_policy(self) -> None:
        if self._tab != "vault":
            self.notify(tr("resource.notify.open_policy"), timeout=4)
            return
        self.app.push_screen(VaultPolicyScreen(self.app.globals), lambda _changed: self.rebuild())

    # --------------------------------------------------------------- mutation
    def _import_local_candidates(self, candidates: list[vaults.VaultDescriptor]) -> None:
        """Persist selected discovery rows as explicit local vault entries."""
        if not candidates:
            self.notify(tr("resource.notify.none_selected"), timeout=4)
            return
        entries = self._vault_entries()
        if not entries:
            entries.append(
                {
                    "type": "sqlite",
                    "name": "local",
                    "path": str(self.app.config.paths.keys_db),
                    "enabled": True,
                }
            )
        existing_paths: set[Path] = set()
        for entry in entries:
            if str(entry.get("type") or "sqlite").strip().lower() not in {"", "sqlite", "local"}:
                continue
            raw_path = entry.get("path") or self.app.config.paths.keys_db
            path = Path(str(raw_path)).expanduser()
            if not path.is_absolute() and getattr(self.app.config, "source", None) is not None:
                path = Path(self.app.config.source).parent / path
            try:
                existing_paths.add(path.resolve())
            except OSError:
                existing_paths.add(Path(os.path.abspath(path)))
        added = 0
        for candidate in candidates:
            name = candidate.name
            path = candidate.path
            if not name or path is None:
                continue
            path = path.expanduser()
            if not path.is_absolute() and getattr(self.app.config, "source", None) is not None:
                path = Path(self.app.config.source).parent / path
            try:
                resolved_path = path.resolve()
            except OSError:
                resolved_path = Path(os.path.abspath(path))
            if resolved_path in existing_paths:
                continue
            try:
                self._check_name(entries, name)
            except ValueError as exc:
                self.notify(str(exc), severity="warning", timeout=6)
                continue
            entries.append(
                {
                    "type": "sqlite",
                    "name": name,
                    "path": str(resolved_path),
                    "enabled": True,
                }
            )
            existing_paths.add(resolved_path)
            added += 1
        if not added:
            self.notify(tr("resource.notify.already"), timeout=5)
            return
        try:
            self.app.config.save_vault_specs(entries)
            self.app.refresh_resources()
        except (OSError, ValueError) as exc:
            self.notify(tr("resource.notify.import_fail", error=exc), severity="error", timeout=8)
            return
        ident = "resource.notify.imported" if added == 1 else "resource.notify.imported_plural"
        self.notify(tr(ident, count=added), timeout=4)
        self.rebuild()

    @staticmethod
    def _entry_index(entries: list[dict[str, Any]], name: str) -> int | None:
        wanted = name.casefold()
        return next((index for index, entry in enumerate(entries) if _text(entry.get("name")).casefold() == wanted), None)

    @staticmethod
    def _check_name(entries: list[dict[str, Any]], name: str, old_name: str = "") -> None:
        wanted = name.casefold()
        old = old_name.casefold()
        if any(_text(entry.get("name")).casefold() == wanted and wanted != old for entry in entries):
            raise ValueError(tr("resource.notify.exists", name=name))

    def _save_remote_cdm(self, value: dict[str, Any] | None, old_name: str = "") -> None:
        if value is None:
            return
        entries = self._remote_cdms()
        try:
            self._check_name(entries, _text(value.get("name")), old_name)
            index = self._entry_index(entries, old_name) if old_name else None
            if index is None:
                entries.append(value)
            else:
                entries[index] = value
            self.app.config.save_remote_cdms(entries)
            if old_name and old_name.casefold() != _text(value.get("name")).casefold():
                self._rename_cdm_references(old_name, _text(value.get("name")))
            self.app.refresh_resources()
        except (OSError, ValueError) as exc:
            self.notify(tr("resource.notify.save_cdm_fail", error=exc), severity="error", timeout=8)
            return
        self.notify(tr("resource.notify.saved_cdm", name=_text(value.get("name"))), timeout=4)
        self.rebuild()

    def _save_remote_vault(self, value: dict[str, Any] | None, old_name: str = "") -> None:
        if value is None:
            return
        entries = self._vault_entries()
        try:
            # An omitted key_vaults section means one implicit local database.
            # Adding the first remote entry must make that implicit backend
            # explicit, otherwise the new YAML list would accidentally replace
            # it and a freshly configured remote vault would remove local cache.
            if not entries:
                entries.append({"type": "sqlite", "name": "local"})
            self._check_name(entries, _text(value.get("name")), old_name)
            index = self._entry_index(entries, old_name) if old_name else None
            if index is None:
                entries.append(value)
            else:
                entries[index] = value
            self.app.config.save_vault_specs(entries)
            if old_name and old_name.casefold() != _text(value.get("name")).casefold():
                self._rename_vault_targets(old_name, _text(value.get("name")))
            self.app.refresh_resources()
        except (OSError, ValueError) as exc:
            self.notify(tr("resource.notify.save_vault_fail", error=exc), severity="error", timeout=8)
            return
        self.notify(tr("resource.notify.saved_vault", name=_text(value.get("name"))), timeout=4)
        self.rebuild()

    def _save_remote_service_server(self, value: dict[str, Any] | None, old_name: str = "") -> None:
        if value is None:
            return
        entries = self._service_server_entries()
        try:
            self._check_name(entries, _text(value.get("name")), old_name)
            index = self._entry_index(entries, old_name) if old_name else None
            if index is None:
                entries.append(value)
            else:
                entries[index] = value
            self.app.config.save_remote_service_servers(entries)
            self.app.refresh_resources()
        except (OSError, ValueError) as exc:
            self.notify(
                tr("resource.notify.save_service_fail", error=exc, default=f"Could not save server: {exc}"),
                severity="error",
                timeout=8,
            )
            return
        self.notify(
            tr("resource.notify.saved_service", name=_text(value.get("name")), default=f"Saved {_text(value.get('name'))}"),
            timeout=4,
        )
        self.rebuild()

    def _save_custom_drm_server(self, value: dict[str, Any] | None, old_name: str = "") -> None:
        if value is None:
            return
        entries = self._custom_drm_entries()
        try:
            self._check_name(entries, _text(value.get("name")), old_name)
            index = self._entry_index(entries, old_name) if old_name else None
            if index is None:
                entries.append(value)
            else:
                entries[index] = value
            self.app.config.save_custom_drm_servers(entries)
            self.app.refresh_resources()
        except (OSError, ValueError) as exc:
            self.notify(
                tr("resource.notify.save_custom_drm_fail", error=exc, default=f"Could not save DRM server: {exc}"),
                severity="error",
                timeout=8,
            )
            return
        self.notify(
            tr("resource.notify.saved_custom_drm", name=_text(value.get("name")), default=f"Saved {_text(value.get('name'))}"),
            timeout=4,
        )
        self.rebuild()

    def _delete_row(self, row: ResourceRow) -> None:
        if row.kind == "cdm-remote":
            entries = self._remote_cdms()
        elif row.kind == "service-remote":
            entries = self._service_server_entries()
        elif row.kind == "drm-remote":
            entries = self._custom_drm_entries()
        else:
            entries = self._vault_entries()
        index = self._entry_index(entries, row.name)
        if index is None:
            self.notify(tr("resource.notify.missing"), severity="warning", timeout=5)
            self.rebuild()
            return
        entries.pop(index)
        try:
            if row.kind == "cdm-remote":
                self.app.config.save_remote_cdms(entries)
                self._rename_cdm_references(row.name, "")
            elif row.kind == "service-remote":
                self.app.config.save_remote_service_servers(entries)
            elif row.kind == "drm-remote":
                self.app.config.save_custom_drm_servers(entries)
            else:
                self.app.config.save_vault_specs(entries)
                self._rename_vault_targets(row.name, "")
            self.app.refresh_resources()
        except (OSError, ValueError) as exc:
            self.notify(tr("resource.notify.delete_fail", name=row.name, error=exc), severity="error", timeout=8)
            return
        self.notify(tr("resource.notify.removed", name=row.name), timeout=4)
        self.rebuild()

    def _rename_cdm_references(self, old_name: str, new_name: str) -> None:
        """Keep every CDM selection surface in step with an endpoint rename.

        ``cdm.default`` and ``cdm.by_service`` live in YAML, the active picker
        lives in the global settings scope, and service-specific CDM choices live
        in ``settings.json``.  The last category is deliberately independent of
        the global choice, so it must be migrated rather than cleared merely
        because the endpoint was edited from the shared manager.
        """
        raw = self.app.config.raw
        cdm = dict(raw.get("cdm") or {})
        changed = False
        if _text(cdm.get("default")).casefold() == old_name.casefold():
            if new_name:
                cdm["default"] = new_name
            else:
                cdm.pop("default", None)
            changed = True
        by_service = cdm.get("by_service")
        if isinstance(by_service, dict):
            copied = dict(by_service)
            for service, device in tuple(copied.items()):
                if _text(device).casefold() == old_name.casefold():
                    if new_name:
                        copied[service] = new_name
                    else:
                        copied.pop(service, None)
                    changed = True
            cdm["by_service"] = copied
        current = _text(self.app.globals.get("cdm_device", ""))
        if current.casefold() == old_name.casefold():
            self.app.set_device(new_name)
        updated = self.app.settings_store.rename_cdm_device_references(old_name, new_name)
        if self.app.settings_store.problem:
            self.notify(
                tr("resource.notify.choice_fail", error=self.app.settings_store.problem),
                severity="warning",
                timeout=9,
            )
        elif updated:
            if not new_name:
                ident = "resource.notify.choice_cleared" if updated == 1 else "resource.notify.choice_cleared_plural"
            else:
                ident = "resource.notify.choice_updated" if updated == 1 else "resource.notify.choice_updated_plural"
            self.notify(tr(ident, count=updated), timeout=3)
        if changed:
            self.app.config.save_managed_section("cdm", cdm)

    def _rename_vault_targets(self, old_name: str, new_name: str) -> None:
        for key in ("vault_read_targets", "vault_write_targets", "vault_search_targets"):
            selected = vaults.parse_targets(self.app.globals.get(key, ""))
            if selected is None:
                continue
            changed = False
            rewritten: list[str] = []
            for name in selected:
                if name.casefold() == old_name.casefold():
                    changed = True
                    if new_name:
                        rewritten.append(new_name)
                else:
                    rewritten.append(name)
            if changed:
                self.app.globals.set(key, vaults.serialize_targets(tuple(rewritten)))
        self.app.settings_store.rename_vault_target_references(old_name, new_name)
        if self.app.settings_store.problem:
            self.notify(
                tr("resource.notify.choice_fail", error=self.app.settings_store.problem),
                severity="warning",
                timeout=9,
            )

    def go_back(self) -> bool:
        self.dismiss(None)
        return True


def _valid_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        _ = parsed.port
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)
    except ValueError:
        return False


def _optional_int(value: str, label: str) -> int | None:
    if not value:
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(tr("resource.int_required", label=label)) from exc


def _optional_float(value: str, label: str) -> float | None:
    if not value:
        return None
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ValueError(tr("resource.number_required", label=label)) from exc
    if parsed <= 0:
        raise ValueError(tr("resource.number_positive", label=label))
    return parsed


__all__ = ["ResourceManagerScreen", "VaultPolicyScreen"]
