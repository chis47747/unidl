"""Dedicated Settings screen for the official Remote UniDL Cloud API.

Enforces a strict API-key activation gate: until at least one Remote UniDL API
key is verified against ``/v1/ping``, the CDM / Vaults / Services / API Keys
configuration tabs remain locked and hidden.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field, replace
from datetime import datetime

from textual import events, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Label, OptionList, Static, Tab, Tabs
from textual.widgets.option_list import Option

from ..core.cloud_connect import (
    CloudConnectError,
    CloudServerStatus,
    normalize_cloud_server_url,
    probe_cloud_server,
)
from ..core.i18n import phrase, tr
from ..core.remote_account import (
    AccountApiKeyItem,
    OAuthExchangeResult,
    RemoteAccountClient,
    RemoteAccountError,
    RemoteAccountSnapshot,
    RemoteAccountStore,
    StoredAccountSession,
)
from ..core.remote_unidl import (
    CDM_TIER_BY_KEY,
    CDM_TIER_SPECS,
    DEFAULT_REMOTE_UNIDL_ENDPOINT,
    DEFAULT_REMOTE_UNIDL_PORTAL,
    LOW_QUOTA_WARN_PCTS,
    SERVICE_PRIORITIES,
    SERVICE_REFRESH_INTERVALS,
    VAULT_PRIORITIES,
    RemoteUniDLConfig,
    RemoteUniDLKeyProfile,
    active_key_profile,
    apply_ping_status,
    enabled_key_count,
    find_key_profile,
    matching_devices_for_tier,
    remove_key_profile,
    required_scope_for_tier,
    set_active_key,
    sync_active_fields,
    update_key_meta,
    upsert_key_profile,
)
from .bidi import escape_markup, visual_markup
from .chrome import Chrome, CloseMark, KeyBar, refresh_locale_widgets
from .confirm_sensitive import ConfirmSensitive
from .input import ClipboardInput as Input
from .remote_account_modals import (
    BrowserAuthModal,
    ChangePasswordModal,
    CreateCloudKeyModal,
    DisableMfaModal,
    EnableMfaModal,
    NewCloudKeyRevealModal,
    RedeemInviteModal,
)
from .settings_layout import label_width, section_header_markup, setting_row

_VALID_TABS = ("overview", "cdm", "vaults", "services", "keys", "account")


@dataclass(frozen=True, slots=True)
class _RemoteRow:
    key: str
    label: str
    value: str
    help_text: str
    disabled: bool = False


@dataclass(frozen=True, slots=True)
class _ApiKeyModalResult:
    key_id: str | None
    label: str
    endpoint: str
    api_key: str = field(repr=False)
    enabled: bool
    make_active: bool
    status: CloudServerStatus | None


class _TimeoutModal(ModalScreen[float | None]):
    """Small numeric timeout editor matching UniDL's resource modal chrome."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
    ]

    def __init__(self, title: str, current: float):
        super().__init__()
        self._title = title
        self._current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="remote-unidl-modal-card"):
            with Horizontal(classes="modal-head"):
                yield Static(self._title, id="resource-editor-title")
                yield CloseMark()
            yield Static(tr("remote_unidl.timeout_help"), id="resource-editor-help")
            with VerticalScroll(id="remote-unidl-modal-fields"):
                yield Label(tr("remote_unidl.timeout_field"), classes="resource-field-label -first")
                yield Input(value=f"{self._current:g}", id="remote-unidl-timeout-input")
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(phrase("Save"), variant="primary", id="remote-unidl-timeout-save")
                yield Button(phrase("Cancel"), id="remote-unidl-timeout-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-editor-error", Static).display = False
        self.query_one("#remote-unidl-timeout-input", Input).focus()

    def _set_error(self, message: str) -> None:
        err = self.query_one("#resource-editor-error", Static)
        err.display = bool(message)
        err.update(f"[$bad]{visual_markup(message)}[/]" if message else "")

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self.action_save()

    def action_save(self) -> None:
        raw = self.query_one("#remote-unidl-timeout-input", Input).value.strip()
        try:
            value = float(raw)
        except ValueError:
            self._set_error(tr("remote_unidl.timeout_invalid"))
            return
        if not math.isfinite(value) or not 1.0 <= value <= 300.0:
            self._set_error(tr("remote_unidl.timeout_invalid"))
            return
        self.dismiss(value)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "remote-unidl-timeout-save":
            self.action_save()
        else:
            self.action_cancel()


class _ApiKeyEditorModal(ModalScreen[_ApiKeyModalResult | None]):
    """Add or edit a Remote UniDL API key profile (with optional custom HTTPS endpoint)."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
    ]

    def __init__(
        self,
        *,
        existing: RemoteUniDLKeyProfile | None = None,
        is_currently_active: bool = False,
        default_label: str = "",
    ) -> None:
        super().__init__()
        self._existing = existing
        self._default_label = default_label
        self._make_active = True if existing is None else is_currently_active
        self._show_endpoint = bool(existing is not None and existing.is_custom_endpoint)
        self._busy = False

    def compose(self) -> ComposeResult:
        is_edit = self._existing is not None
        title = (
            tr("remote_unidl.keys.modal_edit_title")
            if is_edit
            else tr("remote_unidl.keys.modal_add_title")
        )
        help_text = (
            tr("remote_unidl.new_key")
            if is_edit
            else tr("remote_unidl.keys.modal_add_help", endpoint=DEFAULT_REMOTE_UNIDL_ENDPOINT)
        )
        initial_label = self._existing.label if is_edit and self._existing else self._default_label
        initial_key = self._existing.api_key if is_edit and self._existing else ""
        initial_ep = (
            self._existing.endpoint
            if is_edit and self._existing and self._existing.endpoint
            else DEFAULT_REMOTE_UNIDL_ENDPOINT
        )
        key_ph = (
            tr("remote_unidl.keys.keep_existing_ph")
            if is_edit
            else "udl_live_..."
        )
        with Vertical(id="remote-unidl-modal-card", classes="-key-editor"):
            with Horizontal(classes="modal-head"):
                yield Static(title, id="resource-editor-title")
                yield CloseMark()
            yield Static(help_text, id="resource-editor-help")
            with VerticalScroll(id="remote-unidl-modal-fields"):
                yield Label(tr("remote_unidl.keys.field_label"), classes="resource-field-label -first")
                yield Input(
                    value=initial_label,
                    placeholder=tr("remote_unidl.keys.label_ph"),
                    id="remote-unidl-modal-label",
                )
                yield Label(tr("remote_unidl.gate.key_label"), classes="resource-field-label")
                with Horizontal(id="remote-unidl-modal-secret-row"):
                    yield Input(
                        value=initial_key,
                        password=True,
                        placeholder=key_ph,
                        id="remote-unidl-modal-key",
                    )
                    yield Button(
                        tr("tmdb.key_modal.toggle_show", default="Show"),
                        id="remote-unidl-modal-reveal",
                    )
                with Horizontal(id="remote-unidl-modal-toggle-row"):
                    yield Button(
                        self._active_btn_label(),
                        id="remote-unidl-modal-active",
                    )
                    yield Button(
                        self._endpoint_toggle_label(),
                        id="remote-unidl-modal-endpoint-toggle",
                    )
                with Vertical(id="remote-unidl-modal-advanced"):
                    yield Label(
                        tr("remote_unidl.keys.field_endpoint"),
                        classes="resource-field-label",
                    )
                    yield Input(
                        value=initial_ep,
                        placeholder=DEFAULT_REMOTE_UNIDL_ENDPOINT,
                        id="remote-unidl-modal-endpoint",
                    )
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(
                    tr("remote_unidl.keys.verify_save"),
                    variant="primary",
                    id="remote-unidl-modal-save",
                )
                yield Button(phrase("Cancel"), id="remote-unidl-modal-cancel")

    def _active_btn_label(self) -> str:
        state = tr("remote_unidl.state.on") if self._make_active else tr("remote_unidl.state.off")
        return tr("remote_unidl.keys.make_active_btn", state=state)

    def _endpoint_toggle_label(self) -> str:
        return (
            tr("remote_unidl.keys.hide_endpoint")
            if self._show_endpoint
            else tr("remote_unidl.keys.custom_endpoint_btn")
        )

    def _sync_modal_flex(self) -> None:
        if not self.is_mounted:
            return
        card = self.query_one("#remote-unidl-modal-card", Vertical)
        err_shown = self.query_one("#resource-editor-error", Static).display
        needed = (25 if self._show_endpoint else 21) + (2 if err_shown else 0)
        card.set_class(self.app.size.height <= needed + 2, "-flex")

    def on_mount(self) -> None:
        self.query_one("#resource-editor-error", Static).display = False
        self.query_one("#remote-unidl-modal-advanced", Vertical).display = self._show_endpoint
        self._sync_modal_flex()
        if self._existing is None:
            self.query_one("#remote-unidl-modal-key", Input).focus()
        else:
            self.query_one("#remote-unidl-modal-label", Input).focus()

    def on_resize(self, _event: events.Resize) -> None:
        self._sync_modal_flex()

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self.action_save()

    def _set_error(self, message: str, *, is_info: bool = False) -> None:
        tone = "$dim" if is_info else "$bad"
        err = self.query_one("#resource-editor-error", Static)
        err.display = bool(message)
        err.update(f"[{tone}]{visual_markup(message)}[/]" if message else "")
        self._sync_modal_flex()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.query_one("#remote-unidl-modal-save", Button).disabled = busy
        for widget in self.query(Input):
            widget.disabled = busy
        for button_id in ("#remote-unidl-modal-active", "#remote-unidl-modal-endpoint-toggle"):
            self.query_one(button_id, Button).disabled = busy

    def action_save(self) -> None:
        if self._busy:
            return
        label = self.query_one("#remote-unidl-modal-label", Input).value.strip()[:64]
        raw_key = self.query_one("#remote-unidl-modal-key", Input).value.strip()
        raw_ep = (
            self.query_one("#remote-unidl-modal-endpoint", Input).value.strip()
            if self._show_endpoint
            else (
                self._existing.endpoint
                if self._existing is not None and self._existing.endpoint
                else DEFAULT_REMOTE_UNIDL_ENDPOINT
            )
        )
        if not raw_ep:
            raw_ep = DEFAULT_REMOTE_UNIDL_ENDPOINT
        try:
            endpoint = normalize_cloud_server_url(raw_ep, require_https=True)
        except CloudConnectError as exc:
            self._set_error(str(exc))
            return

        existing_key = self._existing.api_key.strip() if self._existing is not None else ""
        key_unchanged = bool(self._existing is not None and (not raw_key or raw_key == existing_key))
        if self._existing and endpoint != self._existing.endpoint and key_unchanged:
            self._set_error(tr("remote_unidl.new_key"))
            return
        effective_key = existing_key if key_unchanged else raw_key
        if not effective_key:
            self._set_error(tr("remote_unidl.gate.need_key"))
            return

        saved = self.app.config.remote_unidl_config().keys
        if self._existing and any(
            k.id != self._existing.id and k.api_key == effective_key and k.endpoint == endpoint for k in saved
        ):
            self._set_error(tr("remote_unidl.duplicate_key"))
            return
        if any(k.api_key == effective_key and k.endpoint != endpoint for k in saved):
            self._set_error(tr("remote_unidl.new_key"))
            return

        # Fast path: editing only label / active flag without touching secret or endpoint.
        if (
            self._existing is not None
            and key_unchanged
            and endpoint == self._existing.endpoint
        ):
            self.dismiss(
                _ApiKeyModalResult(
                    key_id=self._existing.id,
                    label=label or self._existing.label,
                    endpoint=endpoint,
                    api_key=effective_key,
                    enabled=True if self._make_active else self._existing.enabled,
                    make_active=self._make_active,
                    status=None,
                )
            )
            return

        self._set_busy(True)
        self._set_error(tr("remote_unidl.gate.verifying"), is_info=True)
        key_id = self._existing.id if self._existing is not None else None
        enabled = True if self._make_active else (self._existing.enabled if self._existing else True)

        self._verify(endpoint, effective_key, label, key_id, enabled, self._make_active)

    @work(exclusive=True, description="Verify Remote UniDL account")
    async def _verify(self, endpoint, token, label, key_id, enabled, make_active) -> None:
        try:
            status = await asyncio.to_thread(probe_cloud_server, endpoint, token, require_https=True)
        except CloudConnectError as exc:
            self._set_error(str(exc))
        except Exception:
            self._set_error(tr("remote_unidl.state.unavailable"))
        else:
            if self.is_mounted and self.app.screen is self:
                self.dismiss(_ApiKeyModalResult(key_id, label, endpoint, token, enabled, make_active, status))
        finally:
            if self.is_mounted:
                self._set_busy(False)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        btn = event.button.id or ""
        if btn == "remote-unidl-modal-save":
            self.action_save()
        elif btn == "remote-unidl-modal-cancel":
            self.action_cancel()
        elif btn == "remote-unidl-modal-reveal":
            field = self.query_one("#remote-unidl-modal-key", Input)
            field.password = not field.password
            event.button.label = (
                tr("tmdb.key_modal.toggle_hide", default="Hide")
                if not field.password
                else tr("tmdb.key_modal.toggle_show", default="Show")
            )
        elif btn == "remote-unidl-modal-active":
            self._make_active = not self._make_active
            event.button.label = self._active_btn_label()
        elif btn == "remote-unidl-modal-endpoint-toggle":
            self._show_endpoint = not self._show_endpoint
            self.query_one("#remote-unidl-modal-advanced", Vertical).display = self._show_endpoint
            event.button.label = self._endpoint_toggle_label()
            self._sync_modal_flex()
            if self._show_endpoint:
                ep = self.query_one("#remote-unidl-modal-endpoint", Input)
                ep.focus()
                ep.scroll_visible(animate=False)


class RemoteUniDLScreen(Screen[None]):
    """Dedicated Remote UniDL API settings with activation gate and multi-key manager."""

    BINDINGS = [
        Binding("ctrl+b", "app.global_back", "Back", show=False),
        Binding("escape", "app.global_quit", "Quit", show=False),
        Binding("0", "tab_overview", "Overview", show=False),
        Binding("1", "tab_cdm", "CDM", show=False),
        Binding("2", "tab_vaults", "Vaults", show=False),
        Binding("3", "tab_services", "Services", show=False),
        Binding("4", "tab_keys", "API Keys", show=False),
        Binding("5", "tab_account", "Account", show=False),
        Binding("k", "tab_keys", "API Keys", show=False),
        Binding("a", "add_key", "Add key", show=False),
        Binding("e", "edit_key", "Edit key", show=False),
        Binding("space", "toggle_key_enabled", "Toggle key", show=False),
        Binding("x", "delete_key", "Delete key", show=False),
        Binding("r", "refresh_account", "Refresh", show=False),
        Binding("d", "disconnect", "Disconnect", show=False),
    ]

    def __init__(self, initial_tab: str = "overview") -> None:
        super().__init__()
        self._tab = initial_tab if initial_tab in _VALID_TABS else "overview"
        self._rows: list[_RemoteRow | None] = []
        self._busy = False
        self._gate_show_endpoint = False
        self._generation = 0
        self._manage_saved = False
        self._manage_account = False
        self._account_snapshot: RemoteAccountSnapshot | None = None
        self._account_loading = False
        self._account_request_generation = 0
        self._account_error = ""

    def _cfg(self) -> RemoteUniDLConfig:
        return self.app.config.remote_unidl_config()

    def _account_store(self) -> RemoteAccountStore:
        return RemoteAccountStore(self.app.config.paths.tokens)

    def _stored_account(self) -> StoredAccountSession | None:
        return self._account_store().load()

    def _gate_visible(self) -> bool:
        cfg = self._cfg()
        if self._manage_account:
            return False
        return not cfg.keys or (cfg.disconnected and not self._manage_saved)

    def _managing_saved_only(self) -> bool:
        return bool(self._manage_saved and self._cfg().disconnected and not self._manage_account)

    def _managing_account_only(self) -> bool:
        cfg = self._cfg()
        return bool(self._manage_account and (not cfg.keys or cfg.disconnected))

    def compose(self) -> ComposeResult:
        yield Chrome(show_search=False, show_settings=False)
        yield Static(tr("remote_unidl.title"), id="masthead")

        # --- Activation Gate (strictly blocks sub-tabs until an API key is verified) ---
        with Vertical(id="remote-unidl-gate"):
            with VerticalScroll(id="remote-unidl-form", can_focus=False):
                yield Static(tr("remote_unidl.gate.heading"), id="remote-unidl-gate-title")
                yield Static(
                    tr(
                        "remote_unidl.gate.body",
                        endpoint=DEFAULT_REMOTE_UNIDL_ENDPOINT,
                        portal=DEFAULT_REMOTE_UNIDL_PORTAL,
                    ),
                    id="remote-unidl-gate-help",
                )
                yield Static(
                    f"[$dim]{escape_markup(tr('remote_unidl.gate.endpoint_label'))}:[/] "
                    f"[$accent]{escape_markup(DEFAULT_REMOTE_UNIDL_ENDPOINT)}[/]",
                    id="remote-unidl-gate-endpoint",
                )
                yield Label(
                    tr("remote_unidl.gate.key_label"),
                    id="remote-unidl-key-label",
                    classes="resource-field-label",
                )
                with Horizontal(id="remote-unidl-secret-row"):
                    yield Input(
                        value="",
                        password=True,
                        placeholder="udl_live_...",
                        id="remote-unidl-api-key",
                    )
                    yield Button(
                        tr("tmdb.key_modal.toggle_show", default="Show"),
                        id="remote-unidl-reveal",
                    )
                with Vertical(id="remote-unidl-gate-advanced"):
                    yield Label(
                        tr("remote_unidl.keys.field_label"),
                        id="remote-unidl-gate-label-lbl",
                        classes="resource-field-label",
                    )
                    yield Input(
                        value="",
                        placeholder=tr("remote_unidl.keys.label_ph"),
                        id="remote-unidl-gate-label",
                    )
                    yield Label(
                        tr("remote_unidl.keys.field_endpoint"),
                        id="remote-unidl-gate-endpoint-lbl",
                        classes="resource-field-label",
                    )
                    yield Input(
                        value=DEFAULT_REMOTE_UNIDL_ENDPOINT,
                        placeholder=DEFAULT_REMOTE_UNIDL_ENDPOINT,
                        id="remote-unidl-gate-endpoint-input",
                    )
            yield Static("", id="remote-unidl-gate-status")
            with HorizontalScroll(id="remote-unidl-gate-actions", classes="remote-unidl-gate-buttons"):
                yield Button(tr("remote_unidl.tab.keys"), id="remote-unidl-saved")
                yield Button(
                    tr("remote_unidl.gate.activate"),
                    id="remote-unidl-activate",
                )
                yield Button(
                    tr("remote_unidl.keys.custom_endpoint_btn"),
                    id="remote-unidl-gate-adv-btn",
                )
            with HorizontalScroll(id="remote-unidl-portal-actions", classes="remote-unidl-gate-buttons"):
                yield Button(
                    tr(
                        "remote_unidl.gate.signin_discord",
                        default="Sign in with Discord / Account",
                    ),
                    variant="primary",
                    id="remote-unidl-gate-signin",
                )
                yield Button(
                    tr("remote_unidl.tab.account", default="Account"),
                    id="remote-unidl-gate-account",
                )
                yield Button(tr("remote_unidl.portal"), id="remote-unidl-gate-portal")
                yield Button(
                    phrase("Back"),
                    id="remote-unidl-gate-cancel",
                )

        # --- Unlocked 6-Tab Settings (Overview / CDM / Vaults / Services / API Keys / Account) ---
        with Vertical(id="remote-unidl-unlocked"):
            yield Tabs(
                Tab(tr("remote_unidl.tab.overview"), id="remote-unidl-tab-overview"),
                Tab(tr("remote_unidl.tab.cdm"), id="remote-unidl-tab-cdm"),
                Tab(tr("remote_unidl.tab.vaults"), id="remote-unidl-tab-vaults"),
                Tab(tr("remote_unidl.tab.services"), id="remote-unidl-tab-services"),
                Tab(tr("remote_unidl.tab.keys"), id="remote-unidl-tab-keys"),
                Tab(tr("remote_unidl.tab.account", default="Account"), id="remote-unidl-tab-account"),
                id="remote-unidl-tabs",
            )
            with VerticalScroll(id="settings-group-help-scroll", can_focus=False):
                yield Static("", id="settings-group-help")
            yield Static("", id="remote-unidl-status-banner")
            yield OptionList(id="remote-unidl-list")
            with HorizontalScroll(id="remote-unidl-actions"):
                yield Button(
                    tr("remote_unidl.acct.signin_btn", default="Sign in (Browser)"),
                    variant="primary",
                    id="remote-unidl-acct-signin",
                )
                yield Button(
                    tr("remote_unidl.acct.create_key_btn", default="Create Cloud Key"),
                    id="remote-unidl-acct-create-key",
                )
                yield Button(
                    tr("remote_unidl.acct.redeem_btn", default="Redeem Invite"),
                    id="remote-unidl-acct-redeem",
                )
                yield Button(
                    tr("remote_unidl.acct.logout_btn", default="Sign Out Account"),
                    id="remote-unidl-acct-logout",
                )
                yield Button(tr("remote_unidl.keys.action_add"), id="remote-unidl-add-key")
                yield Button(tr("remote_unidl.keys.action_edit"), id="remote-unidl-edit-key")
                yield Button(tr("remote_unidl.keys.action_toggle"), id="remote-unidl-toggle-key")
                yield Button(tr("remote_unidl.action.refresh"), id="remote-unidl-refresh")
                yield Button(tr("remote_unidl.keys.action_delete"), id="remote-unidl-delete-key")
                yield Button(tr("remote_unidl.tab.keys"), id="remote-unidl-manage-keys")
                yield Button(tr("remote_unidl.portal"), id="remote-unidl-portal")
                yield Button(tr("remote_unidl.revoke"), id="remote-unidl-revoke")
                yield Button(tr("remote_unidl.action.disconnect"), id="remote-unidl-disconnect")

        yield KeyBar(
            ("enter", tr("remote_unidl.key.activate")),
            ("^b", "back"),
            ("esc", "quit"),
        )

    def on_mount(self) -> None:
        self.query_one("#remote-unidl-gate-status", Static).display = False
        self._sync_view()
        cfg = self._cfg()
        if cfg.is_active and cfg.key_auto_refresh_on_open:
            self.action_refresh_account()

    def focus_setting(self, key: str) -> None:
        if self._gate_visible():
            self.query_one("#remote-unidl-api-key", Input).focus()
            return
        if self._managing_saved_only():
            self._tab = "keys"
            self._sync_view()
            return
        if key in {"vaults", "vault"}:
            self._tab = "vaults"
        elif key in {"services", "service"}:
            self._tab = "services"
        elif key in {"keys", "key", "api_keys"}:
            self._tab = "keys"
        elif key in {"account", "acct"}:
            self._tab = "account"
        elif key == "cdm":
            self._tab = "cdm"
        else:
            self._tab = "overview"
        self._sync_view()

    def relocalize(self) -> None:
        refresh_locale_widgets(self)
        self.query_one("#remote-unidl-tab-overview", Tab).label = tr("remote_unidl.tab.overview")
        self.query_one("#remote-unidl-saved", Button).label = tr("remote_unidl.tab.keys")
        self.query_one("#remote-unidl-revoke", Button).label = tr("remote_unidl.revoke")
        for item in ("gate-portal", "portal"):
            self.query_one("#remote-unidl-" + item, Button).label = tr("remote_unidl.portal")
        self.query_one("#masthead", Static).update(tr("remote_unidl.title"))
        self.query_one("#remote-unidl-gate-title", Static).update(tr("remote_unidl.gate.heading"))
        self.query_one("#remote-unidl-gate-help", Static).update(
            tr(
                "remote_unidl.gate.body",
                endpoint=DEFAULT_REMOTE_UNIDL_ENDPOINT,
                portal=DEFAULT_REMOTE_UNIDL_PORTAL,
            )
        )
        self.query_one("#remote-unidl-key-label", Label).update(tr("remote_unidl.gate.key_label"))
        self.query_one("#remote-unidl-gate-label-lbl", Label).update(
            tr("remote_unidl.keys.field_label")
        )
        self.query_one("#remote-unidl-gate-endpoint-lbl", Label).update(
            tr("remote_unidl.keys.field_endpoint")
        )
        field = self.query_one("#remote-unidl-api-key", Input)
        self.query_one("#remote-unidl-reveal", Button).label = (
            tr("tmdb.key_modal.toggle_hide", default="Hide")
            if not field.password
            else tr("tmdb.key_modal.toggle_show", default="Show")
        )
        self.query_one("#remote-unidl-tab-cdm", Tab).label = tr("remote_unidl.tab.cdm")
        self.query_one("#remote-unidl-tab-vaults", Tab).label = tr("remote_unidl.tab.vaults")
        self.query_one("#remote-unidl-tab-services", Tab).label = tr("remote_unidl.tab.services")
        self.query_one("#remote-unidl-tab-keys", Tab).label = tr("remote_unidl.tab.keys")
        self.query_one("#remote-unidl-tab-account", Tab).label = tr(
            "remote_unidl.tab.account", default="Account"
        )
        self.query_one("#remote-unidl-gate-signin", Button).label = tr(
            "remote_unidl.gate.signin_discord", default="Sign in with Discord / Account"
        )
        self.query_one("#remote-unidl-gate-account", Button).label = tr(
            "remote_unidl.tab.account", default="Account"
        )
        self.query_one("#remote-unidl-acct-signin", Button).label = tr(
            "remote_unidl.acct.signin_btn", default="Sign in (Browser)"
        )
        self.query_one("#remote-unidl-acct-create-key", Button).label = tr(
            "remote_unidl.acct.create_key_btn", default="Create Cloud Key"
        )
        self.query_one("#remote-unidl-acct-redeem", Button).label = tr(
            "remote_unidl.acct.redeem_btn", default="Redeem Invite"
        )
        self.query_one("#remote-unidl-acct-logout", Button).label = tr(
            "remote_unidl.acct.logout_btn", default="Sign Out Account"
        )
        self.query_one("#remote-unidl-add-key", Button).label = tr("remote_unidl.keys.action_add")
        self.query_one("#remote-unidl-edit-key", Button).label = tr("remote_unidl.keys.action_edit")
        self.query_one("#remote-unidl-toggle-key", Button).label = tr(
            "remote_unidl.keys.action_toggle"
        )
        self.query_one("#remote-unidl-refresh", Button).label = tr("remote_unidl.action.refresh")
        self.query_one("#remote-unidl-delete-key", Button).label = tr(
            "remote_unidl.keys.action_delete"
        )
        self.query_one("#remote-unidl-manage-keys", Button).label = tr("remote_unidl.tab.keys")
        self.query_one("#remote-unidl-disconnect", Button).label = tr(
            "remote_unidl.action.disconnect"
        )
        self.query_one("#remote-unidl-activate", Button).label = tr("remote_unidl.gate.activate")
        self.query_one("#remote-unidl-gate-adv-btn", Button).label = (
            tr("remote_unidl.keys.hide_endpoint")
            if self._gate_show_endpoint
            else tr("remote_unidl.keys.custom_endpoint_btn")
        )
        self._sync_view()

    def _set_gate_status(self, markup: str = "") -> None:
        widget = self.query_one("#remote-unidl-gate-status", Static)
        widget.display = bool(markup)
        widget.update(markup)

    def _reset_gate(self) -> None:
        self._gate_show_endpoint = False
        secret = self.query_one("#remote-unidl-api-key", Input)
        secret.password = True
        secret.value = ""
        self.query_one("#remote-unidl-reveal", Button).label = tr("tmdb.key_modal.toggle_show", default="Show")
        self.query_one("#remote-unidl-gate-label", Input).value = ""
        self.query_one("#remote-unidl-gate-endpoint-input", Input).value = DEFAULT_REMOTE_UNIDL_ENDPOINT
        self._set_gate_status("")

    def _show_server_form(self) -> None:
        advanced = self._gate_show_endpoint
        self.query_one("#remote-unidl-gate").set_class(not advanced, "-simple")
        self.query_one("#remote-unidl-gate-help").display = not advanced
        self.query_one("#remote-unidl-gate-endpoint").display = not advanced
        self.query_one("#remote-unidl-gate-advanced").display = advanced
        self.query_one("#remote-unidl-gate-adv-btn", Button).label = (
            tr("remote_unidl.keys.hide_endpoint") if advanced else tr("remote_unidl.keys.custom_endpoint_btn")
        )

    def _sync_view(self) -> None:
        locked = self._gate_visible()
        self.query_one("#remote-unidl-gate", Vertical).display = locked
        self.query_one("#remote-unidl-unlocked", Vertical).display = not locked
        bar = self.query(KeyBar)
        if locked:
            self.query_one("#remote-unidl-saved", Button).display = bool(self._cfg().keys)
            self.query_one("#remote-unidl-gate-account", Button).display = (
                self._stored_account() is not None
            )
            self._show_server_form()
            self.query_one("#remote-unidl-form", VerticalScroll).scroll_home(animate=False)
            self.query_one("#remote-unidl-gate-cancel", Button).label = phrase("Back")
            if bar:
                bar.first(KeyBar).render_pairs(
                    ("enter", tr("remote_unidl.key.activate")),
                    ("^b", "back"),
                    ("esc", "quit"),
                )
            self.query_one("#remote-unidl-api-key", Input).focus()
            return

        saved_only = self._managing_saved_only()
        acct_only = self._managing_account_only()
        if saved_only:
            self._tab = "keys"
        elif acct_only and self._tab not in {"account", "keys"}:
            self._tab = "account"
        for tab_name in ("overview", "cdm", "vaults", "services"):
            self.query_one(f"#remote-unidl-tab-{tab_name}", Tab).display = not (
                saved_only or acct_only
            )
        self.query_one("#remote-unidl-tab-keys", Tab).display = (
            not acct_only or bool(self._cfg().keys)
        )
        self.query_one("#remote-unidl-tab-account", Tab).display = not saved_only
        tabs = self.query_one("#remote-unidl-tabs", Tabs)
        target_tab = f"remote-unidl-tab-{self._tab}"
        if tabs.active != target_tab:
            tabs.active = target_tab
        if self._tab == "account":
            self._ensure_account_loaded()
        self._rebuild_unlocked()
        self._sync_action_bar_and_keybar()
        self.query_one("#remote-unidl-list", OptionList).focus()

    def _sync_action_bar_and_keybar(self) -> None:
        on_keys = self._tab == "keys"
        on_account = self._tab == "account"
        saved_only = self._managing_saved_only()
        acct_only = self._managing_account_only()
        selected_key = self._highlighted_key_profile() if on_keys else None
        has_key = selected_key is not None
        signed_in = self._stored_account() is not None
        snap = self._account_snapshot

        self.query_one("#remote-unidl-acct-signin", Button).display = on_account and not signed_in
        self.query_one("#remote-unidl-acct-create-key", Button).display = on_account and signed_in
        self.query_one("#remote-unidl-acct-create-key", Button).disabled = (
            snap is None or (snap.is_trial and not snap.trial_claimed) or snap.active_key_count >= snap.max_api_keys
        )
        self.query_one("#remote-unidl-acct-redeem", Button).display = on_account and signed_in
        self.query_one("#remote-unidl-acct-logout", Button).display = on_account and signed_in

        self.query_one("#remote-unidl-add-key", Button).display = on_keys
        self.query_one("#remote-unidl-edit-key", Button).display = on_keys
        self.query_one("#remote-unidl-toggle-key", Button).display = on_keys
        self.query_one("#remote-unidl-delete-key", Button).display = on_keys
        self.query_one("#remote-unidl-manage-keys", Button).display = not on_keys and not on_account
        self.query_one("#remote-unidl-portal", Button).display = self._tab in {"overview", "account"}
        self.query_one("#remote-unidl-revoke", Button).display = on_keys
        self.query_one("#remote-unidl-revoke", Button).disabled = not selected_key or selected_key.is_custom_endpoint
        self.query_one("#remote-unidl-disconnect", Button).display = not saved_only and not acct_only
        self.query_one("#remote-unidl-refresh", Button).display = not (on_account and not signed_in)

        self.query_one("#remote-unidl-edit-key", Button).disabled = not has_key
        self.query_one("#remote-unidl-toggle-key", Button).disabled = not has_key
        self.query_one("#remote-unidl-delete-key", Button).disabled = not has_key

        bar = self.query(KeyBar)
        if not bar:
            return
        if on_account:
            pairs: list[tuple[str, str]] = [("enter", tr("remote_unidl.acct.key_select", default="select"))]
            if signed_in:
                pairs.append(("r", tr("remote_unidl.key.refresh")))
            if not acct_only:
                pairs.append(("0-5", "tabs"))
            pairs.append(("^b", "back"))
            bar.first(KeyBar).render_pairs(*pairs)
        elif on_keys:
            pairs = [
                ("enter", tr("remote_unidl.keys.key_use_edit")),
                ("a", tr("remote_unidl.keys.key_add")),
                ("e", tr("remote_unidl.keys.key_edit")),
                ("space", tr("remote_unidl.keys.key_toggle")),
                ("r", tr("remote_unidl.key.refresh")),
                ("x", tr("remote_unidl.keys.key_delete")),
            ]
            if not saved_only:
                pairs.append(("0-5", "tabs"))
            pairs.append(("^b", "back"))
            bar.first(KeyBar).render_pairs(*pairs)
        else:
            bar.first(KeyBar).render_pairs(
                ("enter", "use / edit"),
                ("0-5", "tabs"),
                ("r", tr("remote_unidl.key.refresh")),
                ("k", tr("remote_unidl.tab.keys")),
                ("d", tr("remote_unidl.key.disconnect")),
                ("^b", "back"),
                ("esc", "quit"),
            )

    # --------------------------------------------------------- activation & probe
    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        for widget in self.query("#remote-unidl-form Input"):
            widget.disabled = busy
        for btn_id in ("#remote-unidl-activate", "#remote-unidl-refresh", "#remote-unidl-gate-adv-btn"):
            found = self.query(btn_id)
            if found:
                found.first(Button).disabled = busy

    def _start_activation(
        self,
        api_key: str,
        *,
        endpoint: str | None = None,
        label: str = "",
        key_id: str | None = None,
        stay_unlocked: bool = False,
        reconnect: bool = False,
    ) -> None:
        if self._busy:
            return
        token = api_key.strip()
        if not token:
            self._set_gate_status(f"[$bad]{visual_markup(tr('remote_unidl.gate.need_key'))}[/]")
            return
        cfg = self._cfg()
        raw_endpoint = DEFAULT_REMOTE_UNIDL_ENDPOINT if endpoint is None else endpoint.strip()
        try:
            clean_endpoint = normalize_cloud_server_url(raw_endpoint, require_https=True)
        except CloudConnectError as exc:
            if stay_unlocked:
                self.notify(str(exc), severity="error", timeout=6)
            else:
                self._set_gate_status(f"[$bad]{visual_markup(str(exc))}[/]")
            return

        if any(k.api_key == token and k.endpoint != clean_endpoint for k in cfg.keys):
            self._show_error(tr("remote_unidl.new_key"), stay_unlocked)
            return
        self._generation += 1
        self._set_busy(True)
        if not stay_unlocked:
            self._set_gate_status(f"[$dim]{visual_markup(tr('remote_unidl.gate.verifying'))}[/]")
        else:
            self.query_one("#remote-unidl-status-banner", Static).update(tr("remote_unidl.gate.verifying"))
        self._verify(self._generation, clean_endpoint, token, label, key_id, reconnect)

    def _show_error(self, message: str, unlocked: bool) -> None:
        if unlocked:
            self.notify(message, severity="error", timeout=6)
        else:
            self._set_gate_status(f"[$bad]{visual_markup(message)}[/]")

    @work(exclusive=True, group="remote-api-probe", description="Verify Remote UniDL account")
    async def _verify(
        self, generation: int, endpoint: str, token: str, label: str,
        key_id: str | None, reconnect: bool,
    ) -> None:
        # Only the network operation runs off-thread. Never let a stale result
        # re-create a deleted profile, reconnect or change the user's selection.
        before = find_key_profile(self._cfg(), key_id) if key_id else None
        base_sync = before.services_synced_at if before else None
        try:
            status = await asyncio.to_thread(probe_cloud_server, endpoint, token)
            error = None
        except CloudConnectError as exc:
            error = exc
        except Exception:
            error = CloudConnectError(tr("remote_unidl.state.unavailable"))
        finally:
            if generation == self._generation and self.is_mounted:
                self._set_busy(False)
                if self.app.screen is not self:
                    if self._gate_visible():
                        self._set_gate_status("")
                    else:
                        self._rebuild_unlocked()
        if generation != self._generation or not self.is_mounted or self.app.screen is not self:
            return
        cfg = self._cfg()
        target = find_key_profile(cfg, key_id) if key_id else None
        if key_id and (target is None or target.endpoint != endpoint or target.api_key != token):
            return
        if error is not None:
            if target is not None:
                # A later network/limit error does not re-authorize a rejected key.
                if target.verification not in {"expired", "denied"} or error.state in {"expired", "denied"}:
                    target.verification = error.state
                sync_active_fields(cfg)
                self._save_and_rebuild(cfg)
            self._show_error(str(error), bool(key_id))
            return
        if target and target.services_synced_at != base_sync:
            # A concurrent catalog refresh or revocation won. Quota and other
            # account details are still useful, but the old service list isn't.
            status = replace(status, services=(), services_present=False, services_endpoint="")
        apply_ping_status(cfg, status, token, label=label, key_id=key_id)
        if reconnect and target:
            set_active_key(cfg, target.id)
        if not key_id or reconnect:
            self._manage_saved = False
            self._manage_account = False
            self._tab = "overview"
        if self._save_and_rebuild(cfg):
            self.notify(
                tr("remote_unidl.notify.refreshed" if key_id and not reconnect else "remote_unidl.notify.activated",
                   remaining=status.daily_remaining, limit=status.daily_limit, devices=len(status.devices)),
                timeout=4,
            )

    def _invalidate_probe(self) -> None:
        self._generation += 1
        if self._busy:
            self._set_busy(False)
            if self._gate_visible():
                self._set_gate_status("")
            else:
                self._rebuild_unlocked()

    # --------------------------------------------------------- unlocked rows
    def _bool_pill(self, enabled: bool) -> str:
        if enabled:
            return f"[$ok]● {escape_markup(tr('remote_unidl.state.on'))}[/]"
        return f"[$dim]○ {escape_markup(tr('remote_unidl.state.off'))}[/]"

    def _priority_label(self, value: str) -> str:
        return tr(f"remote_unidl.vault.priority.{value}", default=value)

    def _low_quota_label(self, pct: int) -> str:
        if pct <= 0:
            return tr("remote_unidl.state.off")
        return tr("remote_unidl.keys.low_quota_pct", pct=pct)

    def _key_row(self, cfg: RemoteUniDLConfig, profile: RemoteUniDLKeyProfile) -> _RemoteRow:
        is_active = profile.id == cfg.active_key_id and profile.enabled
        if is_active and not cfg.is_active:
            state_plain = self._status(cfg)
            status_badge = f"[$warn]○ {escape_markup(state_plain)}[/]"
        elif is_active:
            status_badge = f"[$ok]● {escape_markup(tr('remote_unidl.keys.state_active'))}[/]"
            state_plain = tr("remote_unidl.keys.state_active")
        elif profile.enabled:
            status_badge = f"[$dim]○ {escape_markup(tr('remote_unidl.keys.state_standby'))}[/]"
            state_plain = tr("remote_unidl.keys.state_standby")
        else:
            status_badge = f"[$warn]⊘ {escape_markup(tr('remote_unidl.keys.state_disabled'))}[/]"
            state_plain = tr("remote_unidl.keys.state_disabled")

        meta_parts: list[str] = [profile.masked_key()]
        if profile.daily_limit > 0:
            meta_parts.append(f"{profile.daily_remaining}/{profile.daily_limit}")
        scope_tag = profile.scope_summary()
        if scope_tag:
            meta_parts.append(scope_tag)
        if profile.is_custom_endpoint:
            meta_parts.append(profile.endpoint_host)

        value = f"{status_badge}  [$dim]{escape_markup(' · '.join(meta_parts))}[/]"

        scopes_text = ", ".join(profile.scopes) if profile.scopes else "—"
        quota_text = (
            f"{profile.daily_remaining} / {profile.daily_limit}"
            if profile.daily_limit > 0
            else "—"
        )
        help_text = tr(
            "remote_unidl.keys.profile_help",
            state=state_plain,
            endpoint=profile.endpoint,
            key=profile.masked_key(),
            scopes=scopes_text,
            devices=len(profile.discovered_devices),
            quota=quota_text,
        )
        return _RemoteRow(
            f"key:profile:{profile.id}",
            profile.label,
            value,
            help_text,
            disabled=False,
        )

    def _overview_rows(self, cfg: RemoteUniDLConfig) -> list[tuple[str | None, _RemoteRow | None]]:
        profile = active_key_profile(cfg)
        rows: list[tuple[str | None, _RemoteRow | None]] = [(tr("remote_unidl.account"), None)]

        def info(key: str, value: str, help_text: str = "") -> None:
            rows.append((None, _RemoteRow(
                "info:" + key, tr("remote_unidl." + key), escape_markup(value), help_text or value
            )))

        status = self._status(cfg)
        info("status", status, tr("remote_unidl.action.refresh"))
        stored_acct = self._stored_account()
        if stored_acct is not None:
            acct_label = stored_acct.display_name or DEFAULT_REMOTE_UNIDL_PORTAL
            tier_tag = f" · {stored_acct.tier.upper()}" if stored_acct.tier else ""
            acct_val = f"[$ok]● {escape_markup(acct_label + tier_tag)}[/]"
        else:
            acct_val = f"[$dim]{escape_markup(tr('remote_unidl.acct.not_signed_in_short', default='Not signed in · press Enter'))}[/]"
        rows.append(
            (
                None,
                _RemoteRow(
                    "info:account_portal",
                    tr("remote_unidl.tab.account", default="Account"),
                    acct_val,
                    tr(
                        "remote_unidl.acct.overview_help",
                        default="Manage your official app.unidl.net account: cloud API keys, invite upgrades, Discord binding, password, and 2FA.",
                    ),
                ),
            )
        )
        if profile:
            kind = "custom" if profile.is_custom_endpoint else "official"
            info("server", tr("remote_unidl." + kind) + " · " + profile.endpoint)
            info("active", f"{profile.label} · {profile.masked_key()}", tr("remote_unidl.tab.keys"))
            limit = str(profile.daily_limit) if profile.daily_limit > 0 else "—"
            info("usage", f"{profile.daily_used} / {limit}")
            info("remaining", str(profile.daily_remaining) if profile.daily_limit > 0 else "—")
            checked = datetime.fromtimestamp(profile.verified_at).strftime("%Y-%m-%d %H:%M") if profile.verified_at else "—"
            info("verified", checked)
        rows.append((tr("remote_unidl.privacy"), None))
        submit_val = self._bool_pill(cfg.vault_auto_submit and cfg.can_vault_write and cfg.vault_enabled)
        if not cfg.can_vault_write:
            submit_val += f"  [$dim]({escape_markup(tr('remote_unidl.vault.readonly_scope'))})[/]"
        elif not cfg.vault_enabled:
            submit_val += (
                f"  [$dim]({escape_markup(tr('remote_unidl.tab.vaults'))}: "
                f"{escape_markup(tr('remote_unidl.state.off'))})[/]"
            )
        rows.append((None, _RemoteRow(
            "vault_auto_submit", tr("remote_unidl.vault.auto_submit"),
            submit_val,
            tr("remote_unidl.vault.auto_submit_help"),
        )))
        info("diagnostics", tr("remote_unidl.state.off"), tr("remote_unidl.diagnostics_help"))
        return rows

    @staticmethod
    def _status(cfg: RemoteUniDLConfig) -> str:
        state = cfg.connection_state
        return tr(f"remote_unidl.state.{state}", default=tr("remote_unidl.state.saved"))

    def _build_rows(self, cfg: RemoteUniDLConfig) -> list[tuple[str | None, _RemoteRow | None]]:
        if self._tab == "overview":
            return self._overview_rows(cfg)
        if self._tab == "cdm":
            rows: list[tuple[str | None, _RemoteRow | None]] = [
                (tr("remote_unidl.section.general"), None),
                (
                    None,
                    _RemoteRow(
                        "cdm_enabled",
                        tr("remote_unidl.cdm.enable"),
                        self._bool_pill(cfg.cdm_enabled),
                        tr("remote_unidl.cdm.enable_help"),
                    ),
                ),
                (
                    None,
                    _RemoteRow(
                        "cdm_timeout",
                        tr("remote_unidl.cdm.timeout"),
                        f"[$accent]{cfg.cdm_timeout:g}s[/]",
                        tr("remote_unidl.cdm.timeout_help"),
                    ),
                ),
                (tr("remote_unidl.section.widevine"), None),
            ]
            for spec in CDM_TIER_SPECS:
                if spec.system != "widevine":
                    continue
                rows.append((None, self._tier_row(cfg, spec)))
            rows.append((tr("remote_unidl.section.playready"), None))
            for spec in CDM_TIER_SPECS:
                if spec.system != "playready":
                    continue
                rows.append((None, self._tier_row(cfg, spec)))
            rows.append(
                (
                    tr("remote_unidl.section.custom_drm", default="Custom Remote DRM (URDP v1)"),
                    None,
                )
            )
            rows.append(
                (
                    None,
                    _RemoteRow(
                        "custom_drm_enabled",
                        tr("remote_unidl.custom_drm.enable", default="Enable Cloud Custom DRM"),
                        self._bool_pill(cfg.custom_drm_enabled),
                        tr(
                            "remote_unidl.custom_drm.enable_help",
                            default="Allow Remote Services and authorized tiers to invoke cloud Custom DRM engines (FairPlay, reserved Nagra) with zero local protocol logic or certificate caching.",
                        ),
                    ),
                )
            )
            discovered_drms = list(cfg.discovered_drm_systems or ())
            if not discovered_drms:
                discovered_drms = [
                    {
                        "system": "fairplay",
                        "display_name": "FairPlay (FPS)",
                        "available": True,
                        "enabled": True,
                        "via_remote_service": True,
                        "direct_api": False,
                    },
                    {
                        "system": "nagra",
                        "display_name": "Nagra PRM",
                        "available": False,
                        "enabled": False,
                        "via_remote_service": False,
                        "direct_api": False,
                    },
                ]
            for drm_item in discovered_drms:
                sys_id = str(drm_item.get("system") or "").strip().lower()
                if not sys_id:
                    continue
                disp = str(drm_item.get("display_name") or sys_id.upper()).strip()
                avail = bool(drm_item.get("available", False))
                srv_on = bool(drm_item.get("enabled", False))
                via_svc = bool(drm_item.get("via_remote_service", False))
                direct_ok = bool(drm_item.get("direct_api", False))
                if not avail:
                    val = f"[$dim]{escape_markup(tr('remote_unidl.custom_drm.reserved', default='Reserved · coming soon'))}[/]"
                    help_msg = tr(
                        "remote_unidl.custom_drm.reserved_help",
                        name=disp,
                        default=f"{disp} interface is reserved for future cloud integration.",
                    )
                elif not srv_on:
                    val = f"[$warn]{escape_markup(tr('remote_unidl.custom_drm.server_off', default='Disabled on server'))}[/]"
                    help_msg = tr(
                        "remote_unidl.custom_drm.server_off_help",
                        name=disp,
                        default=f"{disp} is currently disabled by the server administrator.",
                    )
                else:
                    local_on = cfg.custom_drm_system_enabled(sys_id)
                    if via_svc and direct_ok:
                        access = tr("remote_unidl.custom_drm.access_full", default="Remote Service + Direct API")
                    elif via_svc:
                        access = tr("remote_unidl.custom_drm.access_svc", default="Remote Service")
                    else:
                        access = tr("remote_unidl.custom_drm.access_tier_locked", default="Tier upgrade required")
                    val = f"{self._bool_pill(local_on)}  [$dim]{escape_markup(access)}[/]"
                    help_msg = tr(
                        "remote_unidl.custom_drm.system_help",
                        name=disp,
                        access=access,
                        default=f"Cloud {disp} ({access}). Press Enter to toggle locally. Keys bypass local Vault by default, stay portable in Exports, and sync with Cloud Remote Vault.",
                    )
                rows.append(
                    (
                        None,
                        _RemoteRow(
                            f"custom_drm:{sys_id}",
                            disp,
                            val,
                            help_msg,
                            disabled=False,
                        ),
                    )
                )
            return rows

        if self._tab == "vaults":
            submit_val = self._bool_pill(cfg.vault_auto_submit and cfg.can_vault_write)
            if not cfg.can_vault_write:
                submit_val += f"  [$dim]({escape_markup(tr('remote_unidl.vault.readonly_scope'))})[/]"
            return [
                (tr("remote_unidl.section.general"), None),
                (
                    None,
                    _RemoteRow(
                        "vault_enabled",
                        tr("remote_unidl.vault.enable"),
                        self._bool_pill(cfg.vault_enabled),
                        tr("remote_unidl.vault.enable_help"),
                    ),
                ),
                (tr("remote_unidl.section.vault_behavior"), None),
                (
                    None,
                    _RemoteRow(
                        "vault_auto_lookup",
                        tr("remote_unidl.vault.auto_lookup"),
                        self._bool_pill(cfg.vault_auto_lookup),
                        tr("remote_unidl.vault.auto_lookup_help"),
                    ),
                ),
                (
                    None,
                    _RemoteRow(
                        "vault_auto_submit",
                        tr("remote_unidl.vault.auto_submit"),
                        submit_val,
                        tr("remote_unidl.vault.auto_submit_help"),
                    ),
                ),
                (
                    None,
                    _RemoteRow(
                        "vault_backfill_local",
                        tr("remote_unidl.vault.backfill_local"),
                        self._bool_pill(cfg.vault_backfill_local),
                        tr("remote_unidl.vault.backfill_local_help"),
                    ),
                ),
                (
                    None,
                    _RemoteRow(
                        "vault_priority",
                        tr("remote_unidl.vault.priority"),
                        f"[$accent]{escape_markup(self._priority_label(cfg.vault_priority))}[/]",
                        tr("remote_unidl.vault.priority_help"),
                    ),
                ),
                (
                    None,
                    _RemoteRow(
                        "vault_timeout",
                        tr("remote_unidl.vault.timeout"),
                        f"[$accent]{cfg.vault_timeout:g}s[/]",
                        tr("remote_unidl.vault.timeout_help"),
                    ),
                ),
            ]

        if self._tab == "keys":
            rows = [(tr("remote_unidl.section.saved_keys", count=len(cfg.keys)), None)]
            for profile in cfg.keys:
                rows.append((None, self._key_row(cfg, profile)))
            rows.append(
                (
                    None,
                    _RemoteRow(
                        "key:add",
                        f"+ {tr('remote_unidl.keys.action_add')}",
                        f"[$accent]{escape_markup(tr('remote_unidl.keys.add_hint'))}[/]",
                        tr("remote_unidl.keys.add_help"),
                    ),
                )
            )
            rows.extend(
                [
                    (tr("remote_unidl.section.key_settings"), None),
                    (
                        None,
                        _RemoteRow(
                            "key_setting:low_quota_warn",
                            tr("remote_unidl.keys.low_quota_warn"),
                            f"[$accent]{escape_markup(self._low_quota_label(cfg.key_low_quota_warn_pct))}[/]",
                            tr("remote_unidl.keys.low_quota_warn_help"),
                        ),
                    ),
                    (
                        None,
                        _RemoteRow(
                            "key_setting:auto_refresh",
                            tr("remote_unidl.keys.auto_refresh"),
                            self._bool_pill(cfg.key_auto_refresh_on_open),
                            tr("remote_unidl.keys.auto_refresh_help"),
                        ),
                    ),
                ]
            )
            return rows

        if self._tab == "account":
            return self._account_rows()

        return self._services_rows(cfg)

    def _account_rows(self) -> list[tuple[str | None, _RemoteRow | None]]:
        stored = self._stored_account()
        if stored is None:
            return [
                (tr("remote_unidl.acct.section_portal", default="Official Remote UniDL Account"), None),
                (
                    None,
                    _RemoteRow(
                        "acct:signin",
                        tr("remote_unidl.gate.signin_discord", default="Sign in with Discord / Account"),
                        f"[$accent]{escape_markup(tr('remote_unidl.acct.open_browser_val', default='Open browser -> app.unidl.net'))}[/]",
                        tr(
                            "remote_unidl.acct.signed_out_help",
                            default="Sign in or register via your browser (Discord OAuth or existing email/password + 2FA). Once signed in, you can create/revoke cloud API keys, redeem invite codes, bind Discord, and manage password & 2FA here. Admin panel stays web-only.",
                        ),
                    ),
                ),
            ]

        snap = self._account_snapshot
        if snap is None:
            if self._account_loading:
                status_val = f"[$accent]{escape_markup(tr('remote_unidl.acct.loading', default='Loading account from app.unidl.net...'))}[/]"
            elif self._account_error:
                status_val = f"[$bad]{escape_markup(self._account_error)}[/]"
            else:
                status_val = f"[$dim]{escape_markup(tr('remote_unidl.action.refresh'))}[/]"
            return [
                (tr("remote_unidl.acct.section_portal", default="Official Remote UniDL Account"), None),
                (
                    None,
                    _RemoteRow(
                        "acct:refresh",
                        stored.display_name or DEFAULT_REMOTE_UNIDL_PORTAL,
                        status_val,
                        tr(
                            "remote_unidl.acct.loading_help",
                            default="Press Enter or R to load your latest cloud account details from app.unidl.net.",
                        ),
                    ),
                ),
                (
                    None,
                    _RemoteRow(
                        "acct:logout",
                        tr("remote_unidl.acct.logout_btn", default="Sign Out Account"),
                        f"[$dim]{escape_markup(tr('remote_unidl.acct.logout_this_val', default='This device'))}[/]",
                        tr(
                            "remote_unidl.acct.logout_help",
                            default="Revoke this device's TUI account session token and remove it locally.",
                        ),
                    ),
                ),
            ]

        tier_tone = "$warn" if snap.tier == "trial" else "$ok"
        rows: list[tuple[str | None, _RemoteRow | None]] = [
            (tr("remote_unidl.acct.section_overview", default="Account Overview"), None),
            (
                None,
                _RemoteRow(
                    "acct:refresh",
                    tr("remote_unidl.acct.identity", default="Signed in as"),
                    f"[{tier_tone}]● {escape_markup(snap.tier.upper())}[/]  {escape_markup(snap.display_name)}",
                    tr(
                        "remote_unidl.acct.identity_help",
                        portal=snap.portal_url,
                        default=f"Official account on {snap.portal_url}. Press Enter or R to refresh.",
                    ),
                ),
            ),
            (
                None,
                _RemoteRow(
                    "acct:quota_info",
                    tr("remote_unidl.acct.quota", default="Daily quota & RPM"),
                    f"[$accent]{snap.today_usage} / {snap.daily_quota}[/]  [$dim]· {snap.rpm_limit} req/min[/]",
                    tr(
                        "remote_unidl.acct.quota_help",
                        remaining=snap.daily_remaining,
                        default=f"Remaining today: {snap.daily_remaining} requests. Quotas reset daily at 00:00 UTC.",
                    ),
                    disabled=True,
                ),
            ),
            (
                None,
                _RemoteRow(
                    "acct:scopes_info",
                    tr("remote_unidl.acct.scopes", default="Authorized scopes"),
                    f"[$dim]{escape_markup(', '.join(snap.scopes) if snap.scopes else '—')}[/]",
                    tr(
                        "remote_unidl.acct.scopes_help",
                        default="Permissions granted to your API keys on this account.",
                    ),
                    disabled=True,
                ),
            ),
        ]

        if snap.discord_bound:
            dc_label = f"@{snap.discord_username}" if snap.discord_username else snap.discord_user_id
            rows.append(
                (
                    None,
                    _RemoteRow(
                        "acct:discord_info",
                        tr("remote_unidl.acct.discord", default="Discord account"),
                        f"[$ok]● {escape_markup(dc_label)}[/]",
                        tr(
                            "remote_unidl.acct.discord_bound_help",
                            uid=snap.discord_user_id,
                            default=f"Bound Discord ID: {snap.discord_user_id}.",
                        ),
                        disabled=True,
                    ),
                )
            )
        elif snap.discord_configured:
            rows.append(
                (
                    None,
                    _RemoteRow(
                        "acct:bind_discord",
                        tr("remote_unidl.acct.discord", default="Discord account"),
                        f"[$warn]○ {escape_markup(tr('remote_unidl.acct.bind_discord_val', default='Not bound · press Enter to bind'))}[/]",
                        tr(
                            "remote_unidl.acct.bind_discord_help",
                            default="Bind a Discord account via your browser to unlock invite code upgrades.",
                        ),
                    ),
                )
            )

        if snap.can_claim_trial:
            claim_hint = (
                tr("remote_unidl.acct.claim_trial_browser", default="Open browser (Turnstile)")
                if snap.turnstile_required
                else tr("remote_unidl.acct.claim_trial_now", default="Claim now")
            )
            rows.append(
                (
                    None,
                    _RemoteRow(
                        "acct:claim_trial",
                        tr("remote_unidl.acct.claim_trial_label", default="Claim Trial API Key"),
                        f"[$accent]{escape_markup(claim_hint)}[/]",
                        tr(
                            "remote_unidl.acct.claim_trial_help",
                            quota=snap.trial_daily_quota,
                            rpm=snap.trial_rpm_limit,
                            default=f"Claim your one-time trial API key ({snap.trial_daily_quota}/day, {snap.trial_rpm_limit} RPM) and auto-activate UniDL.",
                        ),
                    ),
                )
            )

        rows.append(
            (
                None,
                _RemoteRow(
                    "acct:redeem",
                    tr("remote_unidl.acct.redeem_title", default="Redeem Invite Code"),
                    f"[$accent]{escape_markup(tr('remote_unidl.acct.redeem_val', default='Upgrade tier & quota'))}[/]",
                    tr(
                        "remote_unidl.acct.redeem_help",
                        default="Enter an invite code to monotonically upgrade your tier, daily quota, and scopes.",
                    ),
                ),
            )
        )

        rows.append(
            (
                tr(
                    "remote_unidl.acct.section_cloud_keys",
                    active=snap.active_key_count,
                    max=snap.max_api_keys,
                    default=f"Cloud API Keys ({snap.active_key_count} / {snap.max_api_keys} active)",
                ),
                None,
            )
        )
        can_create_regular = (
            (not snap.is_trial or snap.trial_claimed)
            and snap.active_key_count < snap.max_api_keys
        )
        if can_create_regular:
            rows.append(
                (
                    None,
                    _RemoteRow(
                        "acct:create_key",
                        f"+ {tr('remote_unidl.acct.create_key_title', default='Create Cloud API Key')}",
                        f"[$accent]{escape_markup(tr('remote_unidl.acct.create_key_hint', default='Mint & activate on this device'))}[/]",
                        tr(
                            "remote_unidl.acct.create_key_help",
                            default="Creates a new API key on your account. You can activate it locally in one click.",
                        ),
                    ),
                )
            )
        elif snap.active_key_count >= snap.max_api_keys:
            rows.append(
                (
                    None,
                    _RemoteRow(
                        "acct:keys_full",
                        tr("remote_unidl.acct.keys_limit_label", default="Active key limit reached"),
                        f"[$warn]{snap.active_key_count} / {snap.max_api_keys}[/]",
                        tr(
                            "remote_unidl.acct.keys_limit_help",
                            default="Revoke an active cloud key below before creating a new one.",
                        ),
                        disabled=True,
                    ),
                )
            )

        if not snap.api_keys:
            rows.append(
                (
                    None,
                    _RemoteRow(
                        "acct:keys_empty",
                        tr("remote_unidl.acct.no_cloud_keys", default="No cloud API keys yet"),
                        "[$dim]—[/]",
                        tr(
                            "remote_unidl.acct.no_cloud_keys_help",
                            default="Create or claim an API key above to activate Remote UniDL.",
                        ),
                        disabled=True,
                    ),
                )
            )
        else:
            for item in snap.api_keys:
                rows.append((None, self._cloud_key_row(item)))

        rows.append((tr("remote_unidl.acct.section_security", default="Security & Session"), None))
        rows.append(
            (
                None,
                _RemoteRow(
                    "acct:mfa",
                    tr("remote_unidl.acct.mfa_label", default="Two-factor authentication (2FA)"),
                    self._bool_pill(snap.totp_enabled),
                    tr(
                        "remote_unidl.acct.mfa_help",
                        default="Press Enter to enable TOTP 2FA (with QR code & secret) or disable it.",
                    ),
                ),
            )
        )
        if not snap.is_discord_only:
            rows.append(
                (
                    None,
                    _RemoteRow(
                        "acct:password",
                        tr("remote_unidl.acct.pwd_title", default="Change Account Password"),
                        f"[$accent]{escape_markup(tr('remote_unidl.acct.pwd_val', default='Update password'))}[/]",
                        tr(
                            "remote_unidl.acct.pwd_help",
                            default="Change your account password. All other web and TUI sessions will be signed out.",
                        ),
                    ),
                )
            )
        rows.append(
            (
                None,
                _RemoteRow(
                    "acct:logout",
                    tr("remote_unidl.acct.logout_btn", default="Sign Out Account"),
                    f"[$dim]{escape_markup(tr('remote_unidl.acct.logout_this_val', default='This device'))}[/]",
                    tr(
                        "remote_unidl.acct.logout_help",
                        default="Revoke this device's TUI account session token on the server and remove it locally.",
                    ),
                ),
            )
        )
        rows.append(
            (
                None,
                _RemoteRow(
                    "acct:logout_all",
                    tr("remote_unidl.acct.logout_all_btn", default="Sign Out All Devices"),
                    f"[$warn]{escape_markup(tr('remote_unidl.acct.logout_all_val', default='Revoke all sessions'))}[/]",
                    tr(
                        "remote_unidl.acct.logout_all_help",
                        default="Immediately invalidate every web portal and TUI account session across all devices.",
                    ),
                ),
            )
        )
        return rows

    def _cloud_key_row(self, item: AccountApiKeyItem) -> _RemoteRow:
        if item.is_active:
            badge = f"[$ok]● {escape_markup(tr('remote_unidl.acct.key_active', default='Active'))}[/]"
            action_hint = tr(
                "remote_unidl.acct.key_revoke_hint",
                default="Press Enter to revoke this key on the server.",
            )
        else:
            badge = f"[$dim]⊘ {escape_markup(tr('remote_unidl.acct.key_revoked', default='Revoked'))}[/]"
            action_hint = tr(
                "remote_unidl.acct.key_already_revoked",
                default="This key is already revoked.",
            )
        used = item.last_used_at.replace("T", " ").replace("Z", " UTC") if item.last_used_at else tr("remote_unidl.acct.never_used", default="Never used")
        val = f"{badge}  [$dim]{escape_markup(item.key_prefix)}... · {escape_markup(used)}[/]"
        help_text = f"Prefix: {item.key_prefix}... · Last used: {used}\n{action_hint}"
        return _RemoteRow(
            f"acct:key:{item.id}",
            item.label or f"Key #{item.id}",
            val,
            help_text,
            disabled=not item.is_active,
        )

    @staticmethod
    def _service_refresh_label(minutes: int) -> str:
        if minutes <= 0:
            return tr("remote_unidl.services.refresh_off", default="Manual only")
        if minutes < 60:
            return tr("remote_unidl.services.refresh_min", minutes=minutes, default=f"Every {minutes} min")
        hours = minutes // 60
        return tr("remote_unidl.services.refresh_hour", hours=hours, default=f"Every {hours} h")

    @staticmethod
    def _service_priority_label(priority: str) -> str:
        return {
            "local_first": tr("remote_unidl.services.priority_local_first", default="Local first"),
            "remote_first": tr("remote_unidl.services.priority_remote_first", default="Remote first"),
            "ask": tr("remote_unidl.services.priority_ask", default="Always ask"),
        }.get(priority, priority)

    def _services_rows(self, cfg: RemoteUniDLConfig) -> list[tuple[str | None, _RemoteRow | None]]:
        manager = getattr(self.app, "remote_service_manager", None)
        descriptors = manager.descriptors_for_official() if manager is not None else []
        refreshing = bool(getattr(self.app, "_remote_services_refreshing", False))
        last_sync = getattr(manager, "official_synced_at", 0) or cfg.services_synced_at
        if refreshing:
            sync_val = f"[$accent]{escape_markup(tr('home.remote.syncing', default='Syncing…'))}[/]"
        elif last_sync > 0:
            synced_str = datetime.fromtimestamp(last_sync).strftime("%Y-%m-%d %H:%M")
            sync_val = (
                f"[$ok]{escape_markup(tr('remote_unidl.services.synced_count', count=len(descriptors), default=f'{len(descriptors)} synced'))}[/]"
                f"  [$dim]· {escape_markup(synced_str)}[/]"
            )
        else:
            sync_val = f"[$dim]{escape_markup(tr('remote_unidl.services.never_synced', default='Not synced yet · press Enter to refresh'))}[/]"

        rows: list[tuple[str | None, _RemoteRow | None]] = [
            (tr("remote_unidl.section.services"), None),
            (
                None,
                _RemoteRow(
                    "services_enabled",
                    tr("remote_unidl.services.enable", default="Enable Remote UniDL services"),
                    self._bool_pill(cfg.services_enabled),
                    tr(
                        "remote_unidl.services.enable_help",
                        default="Load cloud-hosted URSP v1 services authorized for the active API key. All provider requests still use your local network and proxy.",
                    ),
                ),
            ),
            (
                None,
                _RemoteRow(
                    "services_endpoint",
                    tr("remote_unidl.services.endpoint", default="Services endpoint"),
                    f"[$dim]{escape_markup(cfg.effective_services_endpoint)}[/]",
                    tr(
                        "remote_unidl.services.endpoint_help",
                        default="Discovered automatically from /v1/ping (defaults to https://svc.unidl.net). Third-party URSP servers are managed under Remote resources → Services.",
                    ),
                    disabled=True,
                ),
            ),
            (
                None,
                _RemoteRow(
                    "services_refresh_minutes",
                    tr("remote_unidl.services.refresh_interval", default="Auto-refresh catalog"),
                    f"[$accent]{escape_markup(self._service_refresh_label(cfg.services_refresh_minutes))}[/]",
                    tr(
                        "remote_unidl.services.refresh_interval_help",
                        default="How often UniDL checks in the background for newly added or updated remote services. Cached services load instantly without blocking Home.",
                    ),
                ),
            ),
            (
                None,
                _RemoteRow(
                    "services_refresh_now",
                    tr("remote_unidl.services.refresh_now", default="Refresh remote services now"),
                    sync_val,
                    tr(
                        "remote_unidl.services.refresh_now_help",
                        default="Sync the remote service list immediately to pick up newly added services or server-side adapter updates.",
                    ),
                ),
            ),
            (
                None,
                _RemoteRow(
                    "services_timeout",
                    tr("remote_unidl.services.timeout", default="Request timeout"),
                    f"[$accent]{cfg.services_timeout:g}s[/]",
                    tr(
                        "remote_unidl.services.timeout_help",
                        default="Network timeout in seconds for each remote service protocol round-trip.",
                    ),
                ),
            ),
            (
                tr("remote_unidl.section.services_routing", default="Routing & conflict priority"),
                None,
            ),
            (
                None,
                _RemoteRow(
                    "services_priority",
                    tr("remote_unidl.services.priority", default="When local & remote both match"),
                    f"[$accent]{escape_markup(self._service_priority_label(cfg.services_priority))}[/]",
                    tr(
                        "remote_unidl.services.priority_help",
                        default="Choose which service wins when pasting a URL or searching in Auto mode and both a local plugin and a remote service match.",
                    ),
                ),
            ),
            (
                tr("remote_unidl.section.services_authorized", default="Authorized remote services"),
                None,
            ),
        ]

        if not descriptors:
            rows.append(
                (
                    None,
                    _RemoteRow(
                        "services_empty",
                        tr("remote_unidl.services.none_label", default="No remote services cached"),
                        f"[$dim]{escape_markup(tr('remote_unidl.services.none_value', default='Select Refresh above'))}[/]",
                        tr(
                            "remote_unidl.services.none_help",
                            default="No URSP v1 remote services are currently cached for this API key. Press Enter on Refresh remote services now to sync.",
                        ),
                        disabled=True,
                    ),
                )
            )
            return rows

        for desc in descriptors:
            enabled = cfg.service_enabled(desc.id)
            hosts_preview = ", ".join(desc.allowed_hosts[:2])
            if len(desc.allowed_hosts) > 2:
                hosts_preview += f" +{len(desc.allowed_hosts) - 2}"
            perms_text = ", ".join(desc.permissions) if desc.permissions else "none"
            geo_text = f" · geo: {', '.join(desc.geofence)}" if desc.geofence else ""
            val = (
                f"{self._bool_pill(enabled)}  [$dim]· v{escape_markup(desc.version)}"
                + (f" · {escape_markup(hosts_preview)}" if hosts_preview else "")
                + "[/]"
            )
            help_text = tr(
                "remote_unidl.services.item_help",
                id=desc.id,
                version=desc.version,
                hosts=", ".join(desc.allowed_hosts) or "—",
                permissions=perms_text,
                default=f"ID: {desc.id} · v{desc.version}{geo_text}\nAllowed hosts: {', '.join(desc.allowed_hosts) or '—'} · Permissions: {perms_text}",
            )
            rows.append((None, _RemoteRow(f"svc_toggle:{desc.id}", desc.name, val, help_text)))
            if "read_cookies" in desc.permissions:
                cookie_on = cfg.cookie_read_enabled(desc.id)
                rows.append(
                    (
                        None,
                        _RemoteRow(
                            f"svc_cookie:{desc.id}",
                            tr(
                                "remote_unidl.services.cookie_consent",
                                name=desc.name,
                                default=f"  ↳ Allow cookie reads ({desc.name})",
                            ),
                            self._bool_pill(cookie_on),
                            tr(
                                "remote_unidl.services.cookie_consent_help",
                                name=desc.name,
                                default=f"Explicit opt-in: allow {desc.name} to read cookie values from its local cookie jar. Off by default for security.",
                            ),
                        ),
                    )
                )
        return rows

    def refresh_remote_services_ui(self, *, rebuild: bool = False) -> None:
        if not self.is_attached or not self.is_mounted or self._gate_visible():
            return
        if self._tab in {"services", "overview"}:
            self._rebuild_unlocked()

    def _tier_row(self, cfg: RemoteUniDLConfig, spec) -> _RemoteRow:
        label = tr(spec.label_key, default=spec.default_label)
        help_text = tr(spec.help_key, default=spec.default_help)
        if not spec.supported:
            return _RemoteRow(
                f"tier:{spec.key}",
                label,
                f"[$warn]{escape_markup(tr('remote_unidl.cdm.reserved_revoked'))}[/]",
                help_text,
                disabled=True,
            )
        enabled = cfg.tier_enabled(spec.key)
        matched = matching_devices_for_tier(cfg, spec.key)
        value = self._bool_pill(enabled)
        if matched:
            names = ", ".join(str(d["device_name"]) for d in matched[:2])
            value += f"  [$dim]· {escape_markup(names)}[/]"
        else:
            req_scope = required_scope_for_tier(spec.key)
            if req_scope and cfg.scopes and req_scope not in cfg.scopes:
                value += f"  [$dim]· {escape_markup(tr('remote_unidl.cdm.scope_missing', scope=req_scope))}[/]"
            else:
                value += f"  [$dim]· {escape_markup(tr('remote_unidl.cdm.no_device'))}[/]"
        return _RemoteRow(f"tier:{spec.key}", label, value, help_text, disabled=False)

    def _rebuild_unlocked(self) -> None:
        cfg = self._cfg()
        label_prefix = f"{cfg.active_key_label} · " if cfg.active_key_label else ""
        if cfg.daily_limit > 0:
            banner = tr(
                "remote_unidl.status_banner",
                endpoint=f"{label_prefix}{cfg.endpoint}",
                key=cfg.masked_key(),
                remaining=cfg.daily_remaining,
                limit=cfg.daily_limit,
            )
        else:
            banner = tr(
                "remote_unidl.status_banner_no_quota",
                endpoint=f"{label_prefix}{cfg.endpoint}",
                key=cfg.masked_key(),
            )
        profile = active_key_profile(cfg)
        healthy = cfg.is_active and profile and profile.verification == "connected"
        dot_tone = "$ok" if healthy and not cfg.is_low_quota() else "$warn"
        if self._tab == "account":
            stored = self._stored_account()
            if self._account_snapshot is not None:
                snap = self._account_snapshot
                acct_banner = f"{snap.display_name} · {snap.tier.upper()} · {snap.today_usage}/{snap.daily_quota}"
                dot_tone = "$ok"
            elif stored is not None:
                acct_banner = stored.display_name or DEFAULT_REMOTE_UNIDL_PORTAL
                dot_tone = "$accent" if self._account_loading else "$warn"
            else:
                acct_banner = tr("remote_unidl.acct.banner_signed_out", default="Not signed in to Remote UniDL Account")
                dot_tone = "$dim"
            self.query_one("#remote-unidl-status-banner", Static).update(
                f"[{dot_tone}]●[/] {visual_markup(acct_banner)}"
            )
        else:
            if self._tab == "overview":
                banner = tr("remote_unidl.tab.overview") + (f" · {cfg.daily_remaining} / {cfg.daily_limit}" if cfg.daily_limit > 0 else "")
            if not cfg.is_active:
                banner = tr("remote_unidl.tab.keys")
            banner = f"{self._status(cfg)} · {banner}"
            warn_suffix = (
                f"  [$warn]({escape_markup(tr('remote_unidl.keys.low_quota_badge'))})[/]"
                if cfg.is_low_quota()
                else ""
            )
            self.query_one("#remote-unidl-status-banner", Static).update(
                f"[{dot_tone}]●[/] {visual_markup(banner)}{warn_suffix}"
            )

        option_list = self.query_one("#remote-unidl-list", OptionList)
        prev_idx = option_list.highlighted
        option_list.clear_options()
        self._rows = []

        built = self._build_rows(cfg)
        all_labels = [row.label for _hdr, row in built if row is not None]
        width = label_width(all_labels) if all_labels else 28

        first_section = True
        for header, row in built:
            if header is not None:
                leading_blank = not first_section
                first_section = False
                option_list.add_option(
                    Option(
                        section_header_markup(header, leading_blank=leading_blank),
                        disabled=True,
                    )
                )
                self._rows.append(None)
                continue
            assert row is not None
            option_list.add_option(
                Option(setting_row(option_list, row.label, row.value, width, indent=4))
            )
            self._rows.append(row)

        selectable = [idx for idx, item in enumerate(self._rows) if item is not None]
        if selectable:
            if prev_idx is not None and prev_idx in selectable:
                option_list.highlighted = prev_idx
            else:
                option_list.highlighted = selectable[0]
        self._update_inspector()

    def _selected_row(self) -> _RemoteRow | None:
        option_list = self.query_one("#remote-unidl-list", OptionList)
        idx = option_list.highlighted
        if idx is None or idx >= len(self._rows):
            return None
        return self._rows[idx]

    def _highlighted_key_profile(self) -> RemoteUniDLKeyProfile | None:
        row = self._selected_row()
        if row is None or not row.key.startswith("key:profile:"):
            return None
        key_id = row.key.split("key:profile:", 1)[1]
        return find_key_profile(self._cfg(), key_id)

    def _update_inspector(self) -> None:
        row = self._selected_row()
        help_widget = self.query_one("#settings-group-help", Static)
        if row is None:
            help_widget.update(visual_markup(tr("remote_unidl.help_default")))
            return
        if row.key.startswith("key:profile:") and "\n" in row.help_text:
            summary, details = row.help_text.split("\n", 1)
            help_widget.update(
                f"[bold]{escape_markup(row.label)}[/]  [$dim]·  {visual_markup(summary)}[/]\n"
                f"[$dim]{visual_markup(details)}[/]"
            )
            return
        help_widget.update(
            f"[bold]{escape_markup(row.label)}[/]\n[$dim]{visual_markup(row.help_text)}[/]"
        )

    def _save_and_rebuild(self, cfg: RemoteUniDLConfig) -> bool:
        self._invalidate_probe()
        try:
            self.app.config.save_remote_unidl(cfg)
            self.app.refresh_resources()
        except (OSError, ValueError) as exc:
            self.notify(str(exc), severity="error", timeout=7)
            self._sync_view()
            return False
        self._reset_gate()
        self._sync_view()
        return True

    # --------------------------------------------------------- key modal callbacks
    def _open_key_editor(self, existing: RemoteUniDLKeyProfile | None) -> None:
        self._invalidate_probe()
        cfg = self._cfg()
        default_label = "" if existing is not None else f"Key {len(cfg.keys) + 1}"
        is_active = bool(existing is not None and existing.id == cfg.active_key_id)
        self.app.push_screen(
            _ApiKeyEditorModal(
                existing=existing,
                is_currently_active=is_active,
                default_label=default_label,
            ),
            self._apply_key_modal_result,
        )

    def _apply_key_modal_result(self, result: _ApiKeyModalResult | None) -> None:
        if result is None:
            return
        cfg = self._cfg()
        if result.status is not None:
            try:
                saved = upsert_key_profile(
                    cfg,
                    result.status,
                    result.api_key,
                    label=result.label,
                    key_id=result.key_id,
                    enabled=result.enabled,
                    make_active=result.make_active,
                )
            except ValueError as exc:
                self.notify(str(exc), severity="error", timeout=6)
                return
            if not cfg.disconnected:
                self._manage_saved = False
            if not self._save_and_rebuild(cfg):
                return
            self.notify(
                tr(
                    "remote_unidl.keys.notify_saved",
                    label=saved.label,
                    remaining=saved.daily_remaining,
                    limit=saved.daily_limit,
                ),
                timeout=4,
            )
        elif result.key_id:
            updated = update_key_meta(
                cfg,
                result.key_id,
                label=result.label,
                enabled=result.enabled,
            )
            if updated is not None and result.make_active:
                set_active_key(cfg, updated.id)
                self._manage_saved = False
            if updated is not None and self._save_and_rebuild(cfg):
                self.notify(
                    tr("remote_unidl.keys.notify_updated", label=updated.label),
                    timeout=3,
                )

    # ------------------------------------------------------------------ events
    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id in {
            "remote-unidl-api-key",
            "remote-unidl-gate-label",
            "remote-unidl-gate-endpoint-input",
        }:
            event.stop()
            self._submit_gate()

    def _submit_gate(self) -> None:
        key = self.query_one("#remote-unidl-api-key", Input).value
        label = self.query_one("#remote-unidl-gate-label", Input).value.strip()
        endpoint = (
            self.query_one("#remote-unidl-gate-endpoint-input", Input).value.strip()
            if self._gate_show_endpoint
            else None
        )
        self._start_activation(
            key,
            endpoint=endpoint,
            label=label,
            stay_unlocked=False,
        )

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        event.stop()
        if self._gate_visible():
            return
        tab = str(event.tab.id or "remote-unidl-tab-cdm").removeprefix("remote-unidl-tab-")
        if self._managing_saved_only() and tab != "keys":
            self._tab = "keys"
            tabs = self.query_one("#remote-unidl-tabs", Tabs)
            if tabs.active != "remote-unidl-tab-keys":
                tabs.active = "remote-unidl-tab-keys"
            return
        if self._managing_account_only() and tab not in {"account", "keys"}:
            self._tab = "account"
            tabs = self.query_one("#remote-unidl-tabs", Tabs)
            if tabs.active != "remote-unidl-tab-account":
                tabs.active = "remote-unidl-tab-account"
            return
        if tab in _VALID_TABS and tab != self._tab:
            self._tab = tab
            if tab == "account":
                self._ensure_account_loaded()
            self._rebuild_unlocked()
            self._sync_action_bar_and_keybar()

    def on_option_list_option_highlighted(self, _event: OptionList.OptionHighlighted) -> None:
        self._update_inspector()
        if not self._gate_visible() and self._tab == "keys":
            self._sync_action_bar_and_keybar()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if self._gate_visible():
            return
        row = self._selected_row()
        if row is None:
            return
        cfg = self._cfg()
        if row.key == "info:active":
            self.action_tab_keys()
            return
        if row.key == "info:account_portal":
            self.action_tab_account()
            return
        if row.key == "info:status":
            self.action_refresh_account()
            return
        if row.key == "acct:signin":
            self._open_browser_auth("login")
            return
        if row.key == "acct:refresh":
            self._refresh_portal_account(force=True)
            return
        if row.key == "acct:bind_discord":
            self._open_browser_auth("bind")
            return
        if row.key == "acct:claim_trial":
            self._trigger_claim_trial_key()
            return
        if row.key == "acct:create_key":
            self._open_create_cloud_key()
            return
        if row.key == "acct:redeem":
            self._open_redeem_invite()
            return
        if row.key == "acct:mfa":
            self._trigger_mfa_action()
            return
        if row.key == "acct:password":
            self._open_change_password()
            return
        if row.key == "acct:logout":
            self._confirm_account_logout(all_sessions=False)
            return
        if row.key == "acct:logout_all":
            self._confirm_account_logout(all_sessions=True)
            return
        if row.key.startswith("acct:key:"):
            self._confirm_revoke_cloud_key(row.key.split("acct:key:", 1)[1])
            return
        if row.key == "cdm_enabled":
            cfg.cdm_enabled = not cfg.cdm_enabled
            self._save_and_rebuild(cfg)
            return
        if row.key == "custom_drm_enabled":
            cfg.custom_drm_enabled = not cfg.custom_drm_enabled
            self._save_and_rebuild(cfg)
            return
        if row.key.startswith("custom_drm:"):
            sys_id = row.key.split(":", 1)[1]
            info = next(
                (
                    item
                    for item in (cfg.discovered_drm_systems or ())
                    if str(item.get("system") or "").strip().lower() == sys_id
                ),
                None,
            )
            if info is not None and not info.get("available"):
                self.notify(
                    tr(
                        "remote_unidl.notify.drm_reserved",
                        name=row.label,
                        default=f"{row.label} is a reserved Custom Remote DRM slot.",
                    ),
                    severity="warning",
                    timeout=5,
                )
                return
            cfg.set_custom_drm_system_enabled(sys_id, not cfg.custom_drm_system_enabled(sys_id))
            self._save_and_rebuild(cfg)
            return
        if row.key == "cdm_timeout":
            self._invalidate_probe()
            self.app.push_screen(
                _TimeoutModal(tr("remote_unidl.cdm.timeout"), cfg.cdm_timeout),
                self._apply_cdm_timeout,
            )
            return
        if row.key.startswith("tier:"):
            tier_key = row.key.split(":", 1)[1]
            spec = CDM_TIER_BY_KEY.get(tier_key)
            if spec is None or not spec.supported:
                self.notify(
                    tr("remote_unidl.notify.tier_reserved", tier=row.label),
                    severity="warning",
                    timeout=5,
                )
                return
            cfg.set_tier_enabled(tier_key, not cfg.tier_enabled(tier_key))
            self._save_and_rebuild(cfg)
            return
        if row.key == "vault_enabled":
            cfg.vault_enabled = not cfg.vault_enabled
            self._save_and_rebuild(cfg)
            return
        if row.key == "vault_auto_lookup":
            cfg.vault_auto_lookup = not cfg.vault_auto_lookup
            self._save_and_rebuild(cfg)
            return
        if row.key == "vault_auto_submit":
            if not cfg.can_vault_write:
                self.notify(tr("remote_unidl.notify.vault_readonly"), severity="warning", timeout=5)
                return
            if not cfg.vault_enabled and (not cfg.vault_auto_submit or self._tab == "overview"):
                self.notify(tr("remote_unidl.vault.enable_help"), severity="warning", timeout=5)
                return
            cfg.vault_auto_submit = not cfg.vault_auto_submit
            self._save_and_rebuild(cfg)
            return
        if row.key == "vault_backfill_local":
            cfg.vault_backfill_local = not cfg.vault_backfill_local
            self._save_and_rebuild(cfg)
            return
        if row.key == "vault_priority":
            idx = (
                VAULT_PRIORITIES.index(cfg.vault_priority)
                if cfg.vault_priority in VAULT_PRIORITIES
                else 0
            )
            cfg.vault_priority = VAULT_PRIORITIES[(idx + 1) % len(VAULT_PRIORITIES)]
            self._save_and_rebuild(cfg)
            return
        if row.key == "vault_timeout":
            self._invalidate_probe()
            self.app.push_screen(
                _TimeoutModal(tr("remote_unidl.vault.timeout"), cfg.vault_timeout),
                self._apply_vault_timeout,
            )
            return
        if row.key == "key:add":
            self._open_key_editor(None)
            return
        if row.key.startswith("key:profile:"):
            key_id = row.key.split("key:profile:", 1)[1]
            profile = find_key_profile(cfg, key_id)
            if profile is None:
                return
            if cfg.disconnected or profile.verification in {"expired", "denied"}:
                self._invalidate_probe()
                self._start_activation(
                    profile.api_key, endpoint=profile.endpoint, label=profile.label,
                    key_id=profile.id, stay_unlocked=True, reconnect=True,
                )
                return
            if profile.id == cfg.active_key_id and profile.enabled:
                self._open_key_editor(profile)
                return
            switched = set_active_key(cfg, key_id)
            if switched is not None and self._save_and_rebuild(cfg):
                self.notify(
                    tr("remote_unidl.keys.notify_switched", label=switched.label),
                    timeout=4,
                )
            return
        if row.key == "key_setting:low_quota_warn":
            cur = cfg.key_low_quota_warn_pct
            idx = LOW_QUOTA_WARN_PCTS.index(cur) if cur in LOW_QUOTA_WARN_PCTS else 0
            cfg.key_low_quota_warn_pct = LOW_QUOTA_WARN_PCTS[(idx + 1) % len(LOW_QUOTA_WARN_PCTS)]
            self._save_and_rebuild(cfg)
            return
        if row.key == "key_setting:auto_refresh":
            cfg.key_auto_refresh_on_open = not cfg.key_auto_refresh_on_open
            self._save_and_rebuild(cfg)
            return
        if row.key == "services_enabled":
            cfg.services_enabled = not cfg.services_enabled
            self._save_and_rebuild(cfg)
            return
        if row.key == "services_refresh_minutes":
            cur = cfg.services_refresh_minutes
            idx = (
                SERVICE_REFRESH_INTERVALS.index(cur)
                if cur in SERVICE_REFRESH_INTERVALS
                else SERVICE_REFRESH_INTERVALS.index(720)
            )
            cfg.services_refresh_minutes = SERVICE_REFRESH_INTERVALS[(idx + 1) % len(SERVICE_REFRESH_INTERVALS)]
            self._save_and_rebuild(cfg)
            return
        if row.key == "services_refresh_now":
            self.app.trigger_remote_services_refresh(
                manual=True,
                on_done=lambda _summary: self.refresh_remote_services_ui(rebuild=True),
            )
            self._rebuild_unlocked()
            return
        if row.key == "services_timeout":
            self._invalidate_probe()
            self.app.push_screen(
                _TimeoutModal(
                    tr("remote_unidl.services.timeout", default="Request timeout"),
                    cfg.services_timeout,
                ),
                self._apply_services_timeout,
            )
            return
        if row.key == "services_priority":
            idx = (
                SERVICE_PRIORITIES.index(cfg.services_priority)
                if cfg.services_priority in SERVICE_PRIORITIES
                else 0
            )
            cfg.services_priority = SERVICE_PRIORITIES[(idx + 1) % len(SERVICE_PRIORITIES)]
            self._save_and_rebuild(cfg)
            return
        if row.key.startswith("svc_toggle:"):
            svc_id = row.key.split("svc_toggle:", 1)[1]
            cfg.set_service_enabled(svc_id, not cfg.service_enabled(svc_id))
            self._save_and_rebuild(cfg)
            return
        if row.key.startswith("svc_cookie:"):
            svc_id = row.key.split("svc_cookie:", 1)[1]
            cfg.set_cookie_read_enabled(svc_id, not cfg.cookie_read_enabled(svc_id))
            self._save_and_rebuild(cfg)
            return

    def _apply_services_timeout(self, value: float | None) -> None:
        if value is None:
            return
        cfg = self._cfg()
        cfg.services_timeout = value
        self._save_and_rebuild(cfg)

    def _apply_cdm_timeout(self, value: float | None) -> None:
        if value is None:
            return
        cfg = self._cfg()
        cfg.cdm_timeout = value
        self._save_and_rebuild(cfg)

    def _apply_vault_timeout(self, value: float | None) -> None:
        if value is None:
            return
        cfg = self._cfg()
        cfg.vault_timeout = value
        self._save_and_rebuild(cfg)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        btn = event.button.id or ""
        if btn == "remote-unidl-activate":
            self._submit_gate()
        elif btn == "remote-unidl-gate-signin":
            self._open_browser_auth("login")
        elif btn == "remote-unidl-gate-account":
            self._invalidate_probe()
            self._reset_gate()
            self._manage_account = True
            self._tab = "account"
            self._sync_view()
        elif btn == "remote-unidl-acct-signin":
            self._open_browser_auth("login")
        elif btn == "remote-unidl-acct-create-key":
            self._open_create_cloud_key()
        elif btn == "remote-unidl-acct-redeem":
            self._open_redeem_invite()
        elif btn == "remote-unidl-acct-logout":
            self._confirm_account_logout(all_sessions=False)
        elif btn == "remote-unidl-reveal":
            field = self.query_one("#remote-unidl-api-key", Input)
            field.password = not field.password
            event.button.label = (
                tr("tmdb.key_modal.toggle_hide", default="Hide")
                if not field.password
                else tr("tmdb.key_modal.toggle_show", default="Show")
            )
        elif btn == "remote-unidl-gate-adv-btn":
            self._gate_show_endpoint = not self._gate_show_endpoint
            self._show_server_form()
            if self._gate_show_endpoint:
                self.query_one("#remote-unidl-gate-label", Input).focus()
        elif btn == "remote-unidl-saved":
            self._invalidate_probe()
            self._reset_gate()
            self._manage_saved = True
            self._tab = "keys"
            self._sync_view()
        elif btn in {"remote-unidl-portal", "remote-unidl-gate-portal", "remote-unidl-revoke"}:
            self.app.open_url(DEFAULT_REMOTE_UNIDL_PORTAL)
        elif btn == "remote-unidl-gate-cancel":
            self.go_back()
        elif btn == "remote-unidl-add-key":
            self.action_add_key()
        elif btn == "remote-unidl-edit-key":
            self.action_edit_key()
        elif btn == "remote-unidl-toggle-key":
            self.action_toggle_key_enabled()
        elif btn == "remote-unidl-delete-key":
            self.action_delete_key()
        elif btn == "remote-unidl-manage-keys":
            self.action_tab_keys()
        elif btn == "remote-unidl-refresh":
            self.action_refresh_account()
        elif btn == "remote-unidl-disconnect":
            self.action_disconnect()

    def on_key(self, event: events.Key) -> None:
        if isinstance(self.focused, Input):
            return
        if self._gate_visible():
            return
        if event.key in {"0", "1", "2", "3", "4", "5"}:
            event.stop()
            if self._managing_saved_only() and event.key != "4":
                return
            if self._managing_account_only() and event.key not in {"4", "5"}:
                return
            if self._managing_account_only() and event.key == "4" and not self._cfg().keys:
                return
            mapping = {
                "0": "overview",
                "1": "cdm",
                "2": "vaults",
                "3": "services",
                "4": "keys",
                "5": "account",
            }
            self._tab = mapping[event.key]
            self._sync_view()

    def action_tab_overview(self) -> None:
        if not self._gate_visible() and not self._managing_saved_only() and not self._managing_account_only():
            self._tab = "overview"
            self._sync_view()

    def action_tab_cdm(self) -> None:
        if not self._gate_visible() and not self._managing_saved_only() and not self._managing_account_only():
            self._tab = "cdm"
            self._sync_view()

    def action_tab_vaults(self) -> None:
        if not self._gate_visible() and not self._managing_saved_only() and not self._managing_account_only():
            self._tab = "vaults"
            self._sync_view()

    def action_tab_services(self) -> None:
        if not self._gate_visible() and not self._managing_saved_only() and not self._managing_account_only():
            self._tab = "services"
            self._sync_view()

    def action_tab_keys(self) -> None:
        if not self._gate_visible():
            if self._managing_account_only() and not self._cfg().keys:
                return
            self._tab = "keys"
            self._sync_view()

    def action_tab_account(self) -> None:
        if not self._gate_visible() and not self._managing_saved_only():
            self._tab = "account"
            self._sync_view()

    def action_add_key(self) -> None:
        if self._gate_visible():
            return
        self._tab = "keys"
        self._sync_view()
        self._open_key_editor(None)

    def action_edit_key(self) -> None:
        if self._gate_visible() or self._tab != "keys":
            return
        profile = self._highlighted_key_profile()
        if profile is not None:
            self._open_key_editor(profile)

    def action_toggle_key_enabled(self) -> None:
        if self._gate_visible() or self._tab != "keys":
            return
        profile = self._highlighted_key_profile()
        if profile is None:
            return
        cfg = self._cfg()
        if profile.enabled and enabled_key_count(cfg) <= 1:
            self.notify(
                tr("remote_unidl.keys.cannot_disable_last"),
                severity="warning",
                timeout=5,
            )
            return
        new_state = not profile.enabled
        update_key_meta(cfg, profile.id, enabled=new_state)
        if not self._save_and_rebuild(cfg):
            return
        state_word = tr("remote_unidl.state.on") if new_state else tr("remote_unidl.state.off")
        self.notify(
            tr("remote_unidl.keys.notify_toggled", label=profile.label, state=state_word),
            timeout=3,
        )

    def action_delete_key(self) -> None:
        if self._gate_visible() or self._tab != "keys":
            return
        profile = self._highlighted_key_profile()
        if profile is None:
            return
        self._invalidate_probe()

        def remove(confirmed: bool | None) -> None:
            if confirmed:
                cfg = self._cfg()
                if remove_key_profile(cfg, profile.id) and self._save_and_rebuild(cfg):
                    self.notify(tr("remote_unidl.keys.notify_deleted", label=profile.label), timeout=4)

        self.app.push_screen(
            ConfirmSensitive(tr("remote_unidl.keys.action_delete"),
                             tr("remote_unidl.remove_help", label=profile.label), phrase("Delete")), remove
        )

    def action_refresh_account(self) -> None:
        if self._gate_visible():
            return
        if self._tab == "account":
            self._refresh_portal_account(force=True)
            return
        cfg = self._cfg()
        target = self._highlighted_key_profile() if self._tab == "keys" else None
        if target is None:
            target = active_key_profile(cfg)
        if target is not None and target.api_key:
            self._start_activation(
                target.api_key,
                endpoint=target.endpoint,
                label=target.label,
                key_id=target.id,
                stay_unlocked=True,
            )

    def action_disconnect(self) -> None:
        if self._gate_visible() or self._managing_saved_only() or self._managing_account_only():
            return
        cfg = self._cfg()
        cfg.disconnected = True
        self._manage_saved = False
        self._manage_account = False
        sync_active_fields(cfg)
        if self._save_and_rebuild(cfg):
            self.notify(tr("remote_unidl.notify.disconnected"), timeout=4)

    def go_back(self) -> bool:
        self._invalidate_probe()
        if self._managing_saved_only():
            self._manage_saved = False
            self._sync_view()
            return True
        if self._managing_account_only():
            self._manage_account = False
            self._sync_view()
            return True
        self.dismiss(None)
        return True

    # --------------------------------------------------------- Official Account API flows
    def _account_is_current(self, stored: StoredAccountSession) -> bool:
        current = self._stored_account()
        return bool(
            current and current.account_token == stored.account_token
            and current.portal_url == stored.portal_url
        )

    def _invalidate_account_refresh(self) -> None:
        self._account_request_generation += 1
        self._account_loading = False

    def _ensure_account_loaded(self) -> None:
        if self._stored_account() is not None and self._account_snapshot is None and not self._account_loading:
            self._refresh_portal_account(force=False)

    def _handle_account_error(self, exc: RemoteAccountError) -> None:
        if exc.expired:
            self._account_store().clear()
            self._account_snapshot = None
            self._account_error = ""
            self.notify(
                tr(
                    "remote_unidl.acct.session_expired",
                    default="Account session expired or was revoked. Please sign in again.",
                ),
                severity="warning",
                timeout=6,
            )
            self._sync_view()
            return
        self._account_error = str(exc)
        self.notify(str(exc), severity="error", timeout=6)
        if not self._gate_visible() and self._tab == "account":
            self._rebuild_unlocked()
            self._sync_action_bar_and_keybar()

    def _open_browser_auth(self, action: str = "login") -> None:
        self._invalidate_probe()
        stored = self._stored_account()
        portal = stored.portal_url if stored and stored.portal_url else DEFAULT_REMOTE_UNIDL_PORTAL
        self.app.push_screen(
            BrowserAuthModal(action=action, portal_url=portal),
            self._apply_browser_auth_result,
        )

    def _apply_browser_auth_result(self, result: OAuthExchangeResult | None) -> None:
        if result is None:
            return
        try:
            self._account_store().save(
                result.account_token,
                portal_url=result.account.portal_url or DEFAULT_REMOTE_UNIDL_PORTAL,
                snapshot=result.account,
            )
        except OSError as exc:
            self.notify(str(exc), severity="error", timeout=6)
            return
        self._invalidate_account_refresh()
        self._account_snapshot = result.account
        self._account_error = ""
        self.notify(
            tr(
                "remote_unidl.acct.signed_in_notify",
                name=result.account.display_name,
                default=f"Signed in as {result.account.display_name}.",
            ),
            timeout=4,
        )

        # Seamless 1-click activation when a trial API key was claimed during browser consent.
        if result.newly_claimed_api_key:
            self._manage_account = False
            self._start_activation(
                result.newly_claimed_api_key,
                endpoint=DEFAULT_REMOTE_UNIDL_ENDPOINT,
                label=result.newly_claimed_label or "tui-trial",
                stay_unlocked=False,
                reconnect=True,
            )
            return

        cfg = self._cfg()
        if not cfg.is_active:
            self._manage_account = True
            self._tab = "account"
            self._sync_view()
            snap = result.account
            if (not snap.is_trial or snap.trial_claimed) and snap.active_key_count < snap.max_api_keys:
                self._open_create_cloud_key()
            return

        self._tab = "account"
        self._sync_view()

    @work(exclusive=True, group="portal-refresh", description="Fetch official Remote UniDL account")
    async def _refresh_portal_account(self, *, force: bool = False) -> None:
        stored = self._stored_account()
        if stored is None:
            self._invalidate_account_refresh()
            self._account_snapshot = None
            return
        if self._account_loading and not force:
            return
        self._account_request_generation += 1
        generation = self._account_request_generation
        self._account_loading = True
        self._account_error = ""
        error = None
        try:
            if self.is_mounted and not self._gate_visible() and self._tab == "account":
                self._rebuild_unlocked()
            client = RemoteAccountClient(stored.portal_url)
            snap = await asyncio.to_thread(client.get_me, stored.account_token)
        except RemoteAccountError as exc:
            error = exc
        except Exception:
            error = RemoteAccountError(tr("remote_unidl.state.unavailable"))
        finally:
            if generation == self._account_request_generation:
                self._account_loading = False

        if generation != self._account_request_generation or not self.is_mounted:
            return
        # Check failures as well: a late 401 must not sign out a newer account.
        if not self._account_is_current(stored):
            self._account_snapshot = None
            self._account_error = ""
        elif error is not None:
            self._handle_account_error(error)
            return
        else:
            self._account_snapshot = snap
            try:
                self._account_store().save(
                    stored.account_token,
                    portal_url=snap.portal_url or stored.portal_url,
                    snapshot=snap,
                )
            except OSError:
                pass
        if not self._gate_visible() and self._tab == "account":
            self._rebuild_unlocked()
            self._sync_action_bar_and_keybar()

    def _trigger_claim_trial_key(self) -> None:
        snap = self._account_snapshot
        if snap is None or not snap.can_claim_trial:
            return
        if snap.turnstile_required:
            self._open_browser_auth("claim")
            return
        self._run_claim_trial_key()

    @work(exclusive=True, description="Claim trial API key")
    async def _run_claim_trial_key(self) -> None:
        stored = self._stored_account()
        if stored is None:
            return
        client = RemoteAccountClient(stored.portal_url)
        try:
            api_key, snap = await asyncio.to_thread(
                client.claim_trial_key, stored.account_token, label="tui-trial"
            )
        except RemoteAccountError as exc:
            if not self._account_is_current(stored):
                return
            if exc.code == "turnstile_required":
                self._open_browser_auth("claim")
                return
            self._handle_account_error(exc)
            return
        if not self._account_is_current(stored):
            return
        self._invalidate_account_refresh()
        self._account_snapshot = snap
        self.notify(
            tr("remote_unidl.acct.trial_claimed_notify", default="Trial API key claimed! Activating..."),
            timeout=4,
        )
        self._manage_account = False
        self._start_activation(
            api_key,
            endpoint=DEFAULT_REMOTE_UNIDL_ENDPOINT,
            label="tui-trial",
            stay_unlocked=True,
            reconnect=True,
        )

    def _open_create_cloud_key(self) -> None:
        stored = self._stored_account()
        if stored is None:
            self._open_browser_auth("login")
            return
        self.app.push_screen(
            CreateCloudKeyModal(default_activate=True),
            self._apply_create_cloud_key,
        )

    def _apply_create_cloud_key(self, result: tuple[str, bool] | None) -> None:
        if result is None:
            return
        label, activate_here = result
        self._run_create_cloud_key(label, activate_here)

    @work(exclusive=True, description="Create cloud API key")
    async def _run_create_cloud_key(self, label: str, activate_here: bool) -> None:
        stored = self._stored_account()
        if stored is None:
            return
        client = RemoteAccountClient(stored.portal_url)
        try:
            api_key, key_item, snap = await asyncio.to_thread(
                client.create_key, stored.account_token, label=label
            )
        except RemoteAccountError as exc:
            if not self._account_is_current(stored):
                return
            self._handle_account_error(exc)
            return
        if not self._account_is_current(stored):
            return
        self._invalidate_account_refresh()
        self._account_snapshot = snap
        if self.is_mounted and not self._gate_visible():
            self._rebuild_unlocked()
            self._sync_action_bar_and_keybar()
        if activate_here:
            self.notify(
                tr(
                    "remote_unidl.acct.key_created_activating",
                    label=key_item.label,
                    default=f"Cloud key '{key_item.label}' created — activating on this device...",
                ),
                timeout=4,
            )
            self._manage_account = False
            self._start_activation(
                api_key,
                endpoint=DEFAULT_REMOTE_UNIDL_ENDPOINT,
                label=key_item.label,
                stay_unlocked=True,
                reconnect=True,
            )
            return

        def on_reveal_done(should_activate: bool | None) -> None:
            if should_activate and self._account_is_current(stored):
                self._manage_account = False
                self._start_activation(
                    api_key,
                    endpoint=DEFAULT_REMOTE_UNIDL_ENDPOINT,
                    label=key_item.label,
                    stay_unlocked=True,
                    reconnect=True,
                )

        self.app.push_screen(
            NewCloudKeyRevealModal(label=key_item.label, api_key=api_key),
            on_reveal_done,
        )

    def _confirm_revoke_cloud_key(self, raw_id: str) -> None:
        snap = self._account_snapshot
        if snap is None:
            return
        try:
            kid = int(raw_id)
        except ValueError:
            return
        item = next((k for k in snap.api_keys if k.id == kid), None)
        if item is None or not item.is_active:
            return

        def on_confirm(confirmed: bool | None) -> None:
            if confirmed:
                self._run_revoke_cloud_key(item)

        self.app.push_screen(
            ConfirmSensitive(
                tr("remote_unidl.acct.revoke_key_title", default="Revoke Cloud API Key"),
                tr(
                    "remote_unidl.acct.revoke_key_confirm",
                    label=item.label,
                    prefix=item.key_prefix,
                    default=f"Permanently revoke '{item.label}' ({item.key_prefix}...) on the server? Any device using it will immediately lose access.",
                ),
                tr("remote_unidl.acct.revoke_btn", default="Revoke"),
            ),
            on_confirm,
        )

    @work(exclusive=True, description="Revoke cloud API key")
    async def _run_revoke_cloud_key(self, item: AccountApiKeyItem) -> None:
        stored = self._stored_account()
        if stored is None:
            return
        client = RemoteAccountClient(stored.portal_url)
        try:
            snap = await asyncio.to_thread(client.revoke_key, stored.account_token, item.id)
        except RemoteAccountError as exc:
            if not self._account_is_current(stored):
                return
            self._handle_account_error(exc)
            return
        if not self._account_is_current(stored):
            return
        self._invalidate_account_refresh()
        self._account_snapshot = snap

        # Mark any matching locally saved official key profile as expired so local UI stays accurate.
        cfg = self._cfg()
        changed_local = False
        for profile in cfg.keys:
            if not profile.is_custom_endpoint and profile.key_prefix == item.key_prefix:
                profile.verification = "expired"
                changed_local = True
        if changed_local:
            sync_active_fields(cfg)
            self.app.config.save_remote_unidl(cfg)
            self.app.refresh_resources()

        self.notify(
            tr(
                "remote_unidl.acct.key_revoked_notify",
                label=item.label,
                default=f"Revoked cloud key '{item.label}'.",
            ),
            timeout=4,
        )
        if self.is_mounted and not self._gate_visible():
            self._rebuild_unlocked()
            self._sync_action_bar_and_keybar()

    def _open_redeem_invite(self) -> None:
        if self._stored_account() is None:
            self._open_browser_auth("login")
            return
        self.app.push_screen(RedeemInviteModal(), self._apply_redeem_invite)

    def _apply_redeem_invite(self, code: str | None) -> None:
        if code:
            self._run_redeem_invite(code)

    @work(exclusive=True, description="Redeem invite code")
    async def _run_redeem_invite(self, invite_code: str) -> None:
        stored = self._stored_account()
        if stored is None:
            return
        client = RemoteAccountClient(stored.portal_url)
        try:
            msg, snap = await asyncio.to_thread(
                client.redeem_invite, stored.account_token, invite_code
            )
        except RemoteAccountError as exc:
            if not self._account_is_current(stored):
                return
            self._handle_account_error(exc)
            return
        if not self._account_is_current(stored):
            return
        self._invalidate_account_refresh()
        self._account_snapshot = snap
        try:
            self._account_store().save(
                stored.account_token,
                portal_url=snap.portal_url or stored.portal_url,
                snapshot=snap,
            )
        except OSError:
            pass
        self.notify(msg, timeout=6)
        if self.is_mounted and not self._gate_visible():
            self._rebuild_unlocked()
            self._sync_action_bar_and_keybar()
        # Automatically refresh active local key's quotas & remote services catalog after upgrade.
        cfg = self._cfg()
        active = active_key_profile(cfg)
        if cfg.is_active and active is not None and not active.is_custom_endpoint:
            self._start_activation(
                active.api_key,
                endpoint=active.endpoint,
                label=active.label,
                key_id=active.id,
                stay_unlocked=True,
            )

    def _open_change_password(self) -> None:
        snap = self._account_snapshot
        if snap is None or snap.is_discord_only:
            return
        self.app.push_screen(ChangePasswordModal(), self._apply_change_password)

    def _apply_change_password(self, result: tuple[str, str, str] | None) -> None:
        if result is not None:
            cur, new, confirm = result
            self._run_change_password(cur, new, confirm)

    @work(exclusive=True, description="Change account password")
    async def _run_change_password(
        self, current_password: str, new_password: str, confirm_password: str
    ) -> None:
        stored = self._stored_account()
        if stored is None:
            return
        client = RemoteAccountClient(stored.portal_url)
        try:
            new_token, msg, snap = await asyncio.to_thread(
                client.change_password,
                stored.account_token,
                current_password=current_password,
                new_password=new_password,
                confirm_password=confirm_password,
            )
        except RemoteAccountError as exc:
            if not self._account_is_current(stored):
                return
            self._handle_account_error(exc)
            return
        if not self._account_is_current(stored):
            return
        self._invalidate_account_refresh()
        self._account_snapshot = snap
        try:
            self._account_store().save(
                new_token,
                portal_url=snap.portal_url or stored.portal_url,
                snapshot=snap,
            )
        except OSError as exc:
            self.notify(str(exc), severity="error", timeout=6)
        self.notify(msg, timeout=5)
        if self.is_mounted and not self._gate_visible():
            self._rebuild_unlocked()
            self._sync_action_bar_and_keybar()

    def _trigger_mfa_action(self) -> None:
        snap = self._account_snapshot
        if snap is None:
            return
        if snap.totp_enabled:
            self.app.push_screen(
                DisableMfaModal(require_password=not snap.is_discord_only),
                self._apply_disable_mfa,
            )
        else:
            self._run_mfa_setup()

    @work(exclusive=True, description="Start 2FA setup")
    async def _run_mfa_setup(self) -> None:
        stored = self._stored_account()
        if stored is None:
            return
        client = RemoteAccountClient(stored.portal_url)
        try:
            secret, uri = await asyncio.to_thread(client.mfa_setup, stored.account_token)
        except RemoteAccountError as exc:
            if not self._account_is_current(stored):
                return
            self._handle_account_error(exc)
            return
        if self.is_mounted and self._account_is_current(stored):
            self.app.push_screen(
                EnableMfaModal(secret=secret, otpauth_uri=uri),
                self._apply_enable_mfa,
            )

    def _apply_enable_mfa(self, totp_code: str | None) -> None:
        if totp_code:
            self._run_mfa_enable(totp_code)

    @work(exclusive=True, description="Enable 2FA")
    async def _run_mfa_enable(self, totp_code: str) -> None:
        stored = self._stored_account()
        if stored is None:
            return
        client = RemoteAccountClient(stored.portal_url)
        try:
            new_token, msg, snap = await asyncio.to_thread(
                client.mfa_enable, stored.account_token, totp_code
            )
        except RemoteAccountError as exc:
            if not self._account_is_current(stored):
                return
            self._handle_account_error(exc)
            return
        if not self._account_is_current(stored):
            return
        self._invalidate_account_refresh()
        self._account_snapshot = snap
        try:
            self._account_store().save(
                new_token,
                portal_url=snap.portal_url or stored.portal_url,
                snapshot=snap,
            )
        except OSError as exc:
            self.notify(str(exc), severity="error", timeout=6)
        self.notify(msg, timeout=5)
        if self.is_mounted and not self._gate_visible():
            self._rebuild_unlocked()
            self._sync_action_bar_and_keybar()

    def _apply_disable_mfa(self, result: tuple[str, str] | None) -> None:
        if result is not None:
            pwd, code = result
            self._run_mfa_disable(pwd, code)

    @work(exclusive=True, description="Disable 2FA")
    async def _run_mfa_disable(self, current_password: str, totp_code: str) -> None:
        stored = self._stored_account()
        if stored is None:
            return
        client = RemoteAccountClient(stored.portal_url)
        try:
            new_token, msg, snap = await asyncio.to_thread(
                client.mfa_disable,
                stored.account_token,
                current_password=current_password,
                totp_code=totp_code,
            )
        except RemoteAccountError as exc:
            if not self._account_is_current(stored):
                return
            self._handle_account_error(exc)
            return
        if not self._account_is_current(stored):
            return
        self._invalidate_account_refresh()
        self._account_snapshot = snap
        try:
            self._account_store().save(
                new_token,
                portal_url=snap.portal_url or stored.portal_url,
                snapshot=snap,
            )
        except OSError as exc:
            self.notify(str(exc), severity="error", timeout=6)
        self.notify(msg, timeout=5)
        if self.is_mounted and not self._gate_visible():
            self._rebuild_unlocked()
            self._sync_action_bar_and_keybar()

    def _confirm_account_logout(self, *, all_sessions: bool) -> None:
        if self._stored_account() is None:
            return
        title = (
            tr("remote_unidl.acct.logout_all_btn", default="Sign Out All Devices")
            if all_sessions
            else tr("remote_unidl.acct.logout_btn", default="Sign Out Account")
        )
        body = (
            tr(
                "remote_unidl.acct.logout_all_confirm",
                default="Sign out every web portal and TUI account session across all devices? Your active API keys will keep working unless revoked.",
            )
            if all_sessions
            else tr(
                "remote_unidl.acct.logout_confirm",
                default="Sign out your Remote UniDL account on this device? Your active API key will keep working unless disconnected or revoked.",
            )
        )

        def on_confirm(confirmed: bool | None) -> None:
            if confirmed:
                self._run_account_logout(all_sessions=all_sessions)

        self.app.push_screen(
            ConfirmSensitive(title, body, tr("remote_unidl.acct.logout_btn", default="Sign Out")),
            on_confirm,
        )

    @work(exclusive=True, description="Sign out Remote UniDL account")
    async def _run_account_logout(self, *, all_sessions: bool) -> None:
        stored = self._stored_account()
        if stored is None:
            return
        self._invalidate_account_refresh()
        remote_error = None
        try:
            client = RemoteAccountClient(stored.portal_url)
            await asyncio.to_thread(client.logout, stored.account_token, all_sessions=all_sessions)
        except RemoteAccountError as exc:
            remote_error = exc
        if not self._account_is_current(stored):
            return
        if all_sessions and remote_error is not None and not remote_error.expired:
            # Keep the valid local session so the user can retry global sign-out.
            self.notify(tr("remote_unidl.acct.logout_all_failed"), severity="error", timeout=6)
            return
        try:
            self._account_store().clear()
        except OSError as exc:
            self.notify(str(exc), severity="error", timeout=6)
            return
        self._account_snapshot = None
        self._account_error = ""
        if self._managing_account_only():
            self._manage_account = False
        if remote_error is not None:
            self.notify(
                tr("remote_unidl.acct.local_logout_only"),
                severity="warning",
                timeout=6,
            )
        else:
            self.notify(
                tr(
                    "remote_unidl.acct.logged_out_notify",
                    default="Signed out of Remote UniDL account.",
                ),
                timeout=4,
            )
        if self.is_mounted:
            self._sync_view()
