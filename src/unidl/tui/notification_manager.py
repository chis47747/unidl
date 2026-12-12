"""Settings screen for remote push notifications (Telegram, Discord, Bark, ntfy, Webhook)."""

from __future__ import annotations

from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from ..core.i18n import tr
from ..core.notifications import (
    CHANNEL_IDS,
    EVENT_KEYS,
    active_channels,
    channel_configured,
    load_notifications_config,
    save_notifications_config,
    send_test_notification,
    validate_notification_url,
)
from .bidi import escape_markup
from .chrome import Chrome, CloseMark, KeyBar, fit_modal_card
from .input import ClipboardInput as Input
from .settings_layout import bool_value_markup, label_width, report_save_error, section_header_markup, setting_row
from .vault_targets import VaultCheckbox

_CHANNEL_FIELDS: dict[str, tuple[tuple[str, str, bool, str], ...]] = {
    "telegram": (
        ("bot_token", "Bot token", True, "123456:ABC-DEF…"),
        ("chat_id", "Chat ID", False, "-1001234567890"),
    ),
    "discord": (
        ("webhook_url", "Webhook URL", True, "https://discord.com/api/webhooks/…"),
    ),
    "bark": (
        ("server_url", "Server URL", False, "https://api.day.app"),
        ("device_key", "Device key", True, "your-bark-device-key"),
        ("group", "Group", False, "UniDL"),
    ),
    "ntfy": (
        ("topic_url", "Topic URL", False, "https://ntfy.sh/my-unidl-topic"),
        ("token", "Bearer token (optional)", True, "tk_…"),
    ),
    "webhook": (
        ("url", "Webhook URL", False, "https://example.com/unidl-hook"),
        ("auth_header", "Authorization header (optional)", True, "Bearer …"),
    ),
}

_CHANNEL_NAMES = {
    "telegram": "Telegram Bot",
    "discord": "Discord Webhook",
    "bark": "Bark",
    "ntfy": "ntfy",
    "webhook": "Generic Webhook",
}

_EVENT_DEFAULTS = {
    "done": "Notify on download complete",
    "failed": "Notify on download failure",
    "needs_auth": "Notify on auth expired (needs_auth)",
    "waiting_release": "Notify on waiting release",
}


_URL_FIELDS: dict[str, tuple[str, ...]] = {
    "discord": ("webhook_url",),
    "bark": ("server_url",),
    "ntfy": ("topic_url",),
    "webhook": ("url",),
}


class _ChannelConfigModal(ModalScreen[dict[str, Any] | None]):
    """Modal editor for one remote notification channel."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Back", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
        Binding("ctrl+r", "toggle_reveal", "Show / Hide", show=False, priority=True),
    ]

    def __init__(self, channel_id: str, entry: dict[str, Any]) -> None:
        super().__init__()
        self.channel_id = channel_id
        self.entry = dict(entry)
        self._had_credentials = channel_configured(channel_id, entry)
        self._user_toggled_enabled = False
        self._error_snapshot: tuple[Any, ...] | None = None
        self._field_keys: tuple[str, ...] = tuple(
            field_key for field_key, _lbl, _secret, _ph in _CHANNEL_FIELDS.get(channel_id, ())
        )
        self._secret_keys: tuple[str, ...] = tuple(
            field_key
            for field_key, _lbl, secret, _ph in _CHANNEL_FIELDS.get(channel_id, ())
            if secret
        )

    def compose(self) -> ComposeResult:
        label = tr(f"notifications.channel.{self.channel_id}", default=_CHANNEL_NAMES.get(self.channel_id, self.channel_id))
        with Vertical(id="notify-editor-card"):
            with Horizontal(classes="modal-head"):
                yield Static(f"[bold $accent]{escape_markup(label)}[/]", id="notify-editor-title")
                yield CloseMark()
            with VerticalScroll(id="notify-editor-scroll"):
                yield VaultCheckbox(
                    tr("notifications.enabled", default="Enable this channel"),
                    value=bool(self.entry.get("enabled", False)),
                    id="notify-ch-enabled",
                )
                for field_key, default_lbl, secret, placeholder in _CHANNEL_FIELDS.get(self.channel_id, ()):
                    yield Static(
                        f"[$muted]{escape_markup(tr(f'notifications.field.{field_key}', default=default_lbl))}[/]",
                        classes="notify-field-label",
                    )
                    if secret:
                        with Horizontal(classes="notify-secret-row"):
                            yield Input(
                                value=str(self.entry.get(field_key, "") or ""),
                                placeholder=placeholder,
                                password=True,
                                id=f"notify-field-{field_key}",
                            )
                            yield Button(
                                tr("notifications.modal.toggle_show", default="Show"),
                                id=f"notify-reveal-{field_key}",
                                classes="notify-secret-reveal",
                            )
                    else:
                        yield Input(
                            value=str(self.entry.get(field_key, "") or ""),
                            placeholder=placeholder,
                            password=False,
                            id=f"notify-field-{field_key}",
                        )
            yield Static("", id="notify-editor-error")
            with Horizontal(classes="modal-card-actions"):
                yield Button(tr("common.save", default="Save"), variant="primary", id="notify-save")
                yield Button(tr("common.cancel", default="Cancel"), id="notify-cancel")
            key_pairs: list[tuple[str, str]] = [("^s", tr("common.save", default="Save"))]
            if self._secret_keys:
                key_pairs.append(("^r", tr("notifications.modal.toggle_show", default="Show")))
            key_pairs.append(("esc", tr("common.cancel", default="Cancel")))
            yield KeyBar(*key_pairs)

    def _fit_card(self) -> None:
        fit_modal_card(self, "#notify-editor-card", "#notify-editor-scroll")

    def on_mount(self) -> None:
        self._fit_card()
        self.call_after_refresh(self._fit_card)
        # Focus the first empty input so the user can configure immediately; otherwise the toggle.
        for field_key in self._field_keys:
            field = self.query_one(f"#notify-field-{field_key}", Input)
            if not field.value.strip():
                field.focus()
                return
        self.query_one("#notify-ch-enabled", VaultCheckbox).focus()

    def on_resize(self) -> None:
        self._fit_card()
        self.call_after_refresh(self._fit_card)

    def _form_snapshot(self) -> tuple[Any, ...]:
        return (
            bool(self.query_one("#notify-ch-enabled", VaultCheckbox).value),
            *(self.query_one(f"#notify-field-{k}", Input).value for k in self._field_keys),
        )

    def _show_error(self, message: str) -> None:
        err = self.query_one("#notify-editor-error", Static)
        if message:
            self._error_snapshot = self._form_snapshot()
            err.update(f"[$bad]{escape_markup(message)}[/]")
            err.display = True
        else:
            self._error_snapshot = None
            err.update("")
            err.display = False
        self._fit_card()
        self.call_after_refresh(self._fit_card)

    def on_checkbox_changed(self, event: VaultCheckbox.Changed) -> None:
        if event.checkbox.id == "notify-ch-enabled":
            self._user_toggled_enabled = True
            if self._error_snapshot is not None and self._form_snapshot() != self._error_snapshot:
                self._show_error("")

    def on_input_changed(self, _event: Input.Changed) -> None:
        if self._error_snapshot is not None and self._form_snapshot() != self._error_snapshot:
            self._show_error("")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        iid = str(event.input.id or "")
        if not iid.startswith("notify-field-"):
            return
        event.stop()
        key = iid[len("notify-field-") :]
        if key in self._field_keys:
            idx = self._field_keys.index(key)
            if idx + 1 < len(self._field_keys):
                next_key = self._field_keys[idx + 1]
                self.query_one(f"#notify-field-{next_key}", Input).focus()
                return
        self.action_save()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.dismiss(None)
        return True

    def action_save(self) -> None:
        updated = dict(self.entry)
        enabled = bool(self.query_one("#notify-ch-enabled", VaultCheckbox).value)
        for field_key in self._field_keys:
            updated[field_key] = self.query_one(f"#notify-field-{field_key}", Input).value.strip()

        # Validate URL fields whenever non-empty so broken or plain-HTTP endpoints fail immediately.
        for url_key in _URL_FIELDS.get(self.channel_id, ()):
            raw_url = str(updated.get(url_key) or "").strip()
            if raw_url:
                try:
                    updated[url_key] = validate_notification_url(raw_url)
                except ValueError as exc:
                    self._show_error(str(exc))
                    self.query_one(f"#notify-field-{url_key}", Input).focus()
                    return

        configured = channel_configured(self.channel_id, updated)
        # First-time setup convenience: entering complete credentials without explicitly
        # toggling the checkbox turns the channel on automatically.
        if not self._had_credentials and not self._user_toggled_enabled and configured and not enabled:
            enabled = True
        updated["enabled"] = enabled

        if enabled and not configured:
            self._show_error(
                tr(
                    "notifications.error.incomplete",
                    default="Fill in the required fields before enabling this channel.",
                )
            )
            for field_key in self._field_keys:
                if not updated.get(field_key):
                    self.query_one(f"#notify-field-{field_key}", Input).focus()
                    break
            return

        self.dismiss(updated)

    def _set_field_reveal(self, field_key: str, *, reveal: bool) -> None:
        field = self.query_one(f"#notify-field-{field_key}", Input)
        field.password = not reveal
        btn = self.query_one(f"#notify-reveal-{field_key}", Button)
        btn.label = (
            tr("notifications.modal.toggle_hide", default="Hide")
            if reveal
            else tr("notifications.modal.toggle_show", default="Show")
        )

    def _refresh_reveal_keybar(self) -> None:
        if not self._secret_keys:
            return
        any_hidden = any(self.query_one(f"#notify-field-{k}", Input).password for k in self._secret_keys)
        toggle_lbl = (
            tr("notifications.modal.toggle_show", default="Show")
            if any_hidden
            else tr("notifications.modal.toggle_hide", default="Hide")
        )
        self.query_one(KeyBar).render_pairs(
            ("^s", tr("common.save", default="Save")),
            ("^r", toggle_lbl),
            ("esc", tr("common.cancel", default="Cancel")),
        )

    def action_toggle_reveal(self) -> None:
        if not self._secret_keys:
            return
        # If any secret field is still masked, reveal all; otherwise hide all.
        any_hidden = any(self.query_one(f"#notify-field-{k}", Input).password for k in self._secret_keys)
        for field_key in self._secret_keys:
            self._set_field_reveal(field_key, reveal=any_hidden)
        self._refresh_reveal_keybar()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = str(event.button.id or "")
        if bid == "notify-save":
            self.action_save()
        elif bid == "notify-cancel":
            self.action_cancel()
        elif bid.startswith("notify-reveal-"):
            field_key = bid[len("notify-reveal-") :]
            if field_key in self._secret_keys:
                field = self.query_one(f"#notify-field-{field_key}", Input)
                self._set_field_reveal(field_key, reveal=field.password)
                self._refresh_reveal_keybar()
                field.focus()


class NotificationManagerScreen(Screen[None]):
    """Configure remote notification channels and event triggers."""

    BINDINGS = [
        Binding("ctrl+b", "app.global_back", "Back", show=False),
        Binding("b", "app.global_back", "Back", show=False),
        Binding("escape", "app.global_quit", "Quit", show=False),
        Binding("enter", "activate", "Configure / Toggle", show=False),
        Binding("space", "toggle_selected", "Toggle", show=False),
        Binding("t", "send_test", "Send test", show=False),
    ]

    def __init__(self, globals_scope: Any = None) -> None:
        super().__init__()
        self.globals = globals_scope
        self._cfg: dict[str, Any] = {}
        self._row_ids: list[str] = []
        self._testing = False

    def compose(self) -> ComposeResult:
        yield Chrome(can_go_back=True, show_search=False, show_settings=False)
        yield Static(tr("notifications.title", default="Remote notifications"), id="masthead")
        yield Static(
            tr(
                "notifications.help",
                default="Send push alerts to Telegram, Discord, Bark, ntfy, or a custom HTTPS webhook when downloads finish, fail, or need re-authentication.",
            ),
            id="settings-group-help",
        )
        with Vertical(id="body"):
            yield OptionList(id="notify-list")
            yield Static("", id="notify-status")
            with HorizontalScroll(id="notify-actions"):
                yield Button(tr("notifications.edit", default="Configure / Toggle"), variant="primary", id="notify-btn-edit")
                yield Button(tr("notifications.send_test", default="Send test"), id="notify-btn-test")
        yield KeyBar(
            ("enter", tr("notifications.edit", default="Configure / Toggle")),
            ("space", tr("common.toggle", default="Toggle")),
            ("t", tr("notifications.send_test", default="Send test")),
            ("^b", "back"),
        )

    def on_mount(self) -> None:
        self._cfg = load_notifications_config(self.app.settings_store)
        self.rebuild()
        self.query_one("#notify-list", OptionList).focus()

    def focus_setting(self, key: str) -> None:
        if key not in self._row_ids:
            return
        options = self.query_one("#notify-list", OptionList)
        options.highlighted = self._row_ids.index(key)
        options.scroll_to_highlight()
        options.focus()

    def _save(self) -> None:
        save_notifications_config(self.app.settings_store, self._cfg)
        # Keep the editable form independent of the persisted nested mapping.
        self._cfg = load_notifications_config(self.app.settings_store)
        report_save_error(self.app, tr("notifications.title"))

    def rebuild(self) -> None:
        opt_list = self.query_one("#notify-list", OptionList)
        prev_row_id = self._current_row_id()
        opt_list.clear_options()
        self._row_ids = []

        channel_rows: list[tuple[str, str, str, str]] = []
        for cid in CHANNEL_IDS:
            entry = self._cfg["channels"][cid]
            configured = channel_configured(cid, entry)
            enabled = bool(entry.get("enabled", False))
            if enabled and configured:
                val, role = tr("notifications.state.on", default="On · configured"), "$ok"
            elif configured:
                val, role = tr("notifications.state.off", default="Off · configured"), "$muted"
            else:
                val, role = tr("notifications.state.unconfigured", default="Not configured"), "$dim"
            lbl = tr(f"notifications.channel.{cid}", default=_CHANNEL_NAMES.get(cid, cid))
            channel_rows.append((f"ch:{cid}", lbl, val, role))

        event_rows: list[tuple[str, str, str, bool]] = []
        for ev in EVENT_KEYS:
            on = bool(self._cfg["events"].get(ev, False))
            lbl = tr(f"notifications.event.{ev}", default=_EVENT_DEFAULTS.get(ev, ev))
            val = tr("common.on", default="On") if on else tr("common.off", default="Off")
            event_rows.append((f"ev:{ev}", lbl, val, on))

        all_labels = [lbl for _id, lbl, _val, _extra in (*channel_rows, *event_rows)]
        width = max(28, label_width(all_labels))

        ch_hdr = tr("notifications.section.channels", default="CHANNELS")
        self._row_ids.append("__hdr_channels__")
        opt_list.add_option(Option(section_header_markup(ch_hdr), id="__hdr_channels__", disabled=True))
        for row_id, lbl, val, role in channel_rows:
            self._row_ids.append(row_id)
            prompt = setting_row(opt_list, lbl, f"[{role}]{escape_markup(val)}[/]", width)
            opt_list.add_option(Option(prompt, id=row_id))

        ev_hdr = tr("notifications.section.events", default="EVENTS")
        self._row_ids.append("__hdr_events__")
        opt_list.add_option(
            Option(section_header_markup(ev_hdr, leading_blank=True), id="__hdr_events__", disabled=True)
        )
        for row_id, lbl, val, on in event_rows:
            self._row_ids.append(row_id)
            prompt = setting_row(opt_list, lbl, bool_value_markup(on, val), width)
            opt_list.add_option(Option(prompt, id=row_id))

        target_idx = next(
            (i for i, rid in enumerate(self._row_ids) if rid == prev_row_id and not rid.startswith("__hdr_")),
            next((i for i, rid in enumerate(self._row_ids) if not rid.startswith("__hdr_")), 0),
        )
        if self._row_ids:
            opt_list.highlighted = target_idx

        active = active_channels(self._cfg)
        self.query_one("#notify-btn-test", Button).disabled = self._testing or not bool(active)
        summary = (
            tr("notifications.active_count", count=len(active), default=f"{len(active)} active channel(s)")
            if active
            else tr("notifications.none_active", default="No active notification channels.")
        )
        self.query_one("#notify-status", Static).update(f"[$dim]{escape_markup(summary)}[/]")

    def _current_row_id(self) -> str:
        opt_list = self.query_one("#notify-list", OptionList)
        if opt_list.highlighted is None or not (0 <= opt_list.highlighted < len(self._row_ids)):
            return ""
        rid = self._row_ids[opt_list.highlighted]
        return "" if rid.startswith("__hdr_") else rid

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        rid = str(event.option.id or "")
        if rid and not rid.startswith("__hdr_"):
            self._activate_row(rid)

    def action_activate(self) -> None:
        if isinstance(self.focused, Button):
            return
        self._activate_row(self._current_row_id())

    def action_toggle_selected(self) -> None:
        if isinstance(self.focused, Button):
            return
        row_id = self._current_row_id()
        if row_id.startswith("ev:"):
            ev = row_id[3:]
            self._cfg["events"][ev] = not bool(self._cfg["events"].get(ev, False))
            self._save()
            self.rebuild()
        elif row_id.startswith("ch:"):
            cid = row_id[3:]
            entry = self._cfg["channels"][cid]
            if not channel_configured(cid, entry):
                self._open_channel_editor(cid)
                return
            entry["enabled"] = not bool(entry.get("enabled", False))
            self._save()
            self.rebuild()

    def _activate_row(self, row_id: str) -> None:
        if row_id.startswith("ev:"):
            self.action_toggle_selected()
        elif row_id.startswith("ch:"):
            self._open_channel_editor(row_id[3:])

    def _open_channel_editor(self, cid: str) -> None:
        entry = dict(self._cfg["channels"][cid])

        def done(updated: dict[str, Any] | None) -> None:
            if updated is None:
                return
            self._cfg["channels"][cid] = updated
            self._save()
            self.rebuild()

        self.app.push_screen(_ChannelConfigModal(cid, entry), done)

    def action_send_test(self) -> None:
        if self._testing:
            return
        active = active_channels(self._cfg)
        if not active:
            self.app.notify(
                tr("notifications.none_active", default="No active notification channels."),
                severity="warning",
                timeout=3,
            )
            return
        self._testing = True
        self.query_one("#notify-btn-test", Button).disabled = True
        self.query_one("#notify-status", Static).update(
            f"[$accent]{escape_markup(tr('notifications.testing', default='Sending test notification…'))}[/]"
        )
        self.run_worker(self._test_worker, thread=True, exclusive=True)

    def _test_worker(self) -> None:
        results: list[Any] = []
        error = ""
        try:
            results = send_test_notification(self._cfg)
        except Exception as exc:
            error = str(exc) or exc.__class__.__name__
        try:
            self.app.call_from_thread(self._on_test_done, results, error)
        except Exception:
            pass

    def _on_test_done(self, results: list[Any], error: str = "") -> None:
        self._testing = False
        if not self.is_mounted:
            return
        self.query_one("#notify-btn-test", Button).disabled = not bool(active_channels(self._cfg))
        if error:
            self.query_one("#notify-status", Static).update(f"[$bad]✗ {escape_markup(error)}[/]")
            self.app.notify(error, severity="error", timeout=5)
            return
        ok_count = sum(1 for r in results if r.ok)
        fail_bits = [f"{r.channel}: {r.detail}" for r in results if not r.ok]
        if not fail_bits:
            msg = tr("notifications.test_ok", count=ok_count, default=f"Sent test notification to {ok_count} channel(s).")
            self.query_one("#notify-status", Static).update(f"[$ok]✓ {escape_markup(msg)}[/]")
            self.app.notify(msg, timeout=3)
        else:
            msg = "; ".join(fail_bits)
            self.query_one("#notify-status", Static).update(f"[$bad]✗ {escape_markup(msg)}[/]")
            self.app.notify(msg, severity="error", timeout=5)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "notify-btn-edit":
            self._activate_row(self._current_row_id())
        elif event.button.id == "notify-btn-test":
            self.action_send_test()


__all__ = ["NotificationManagerScreen"]
