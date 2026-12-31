"""Modal dialogs for Remote UniDL Account browser OAuth and in-TUI account management."""

from __future__ import annotations

import asyncio
import secrets
import socket

from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Static

from ..core.i18n import phrase, tr
from ..core.remote_account import (
    LoopbackAuthServer,
    OAuthExchangeResult,
    RemoteAccountClient,
    RemoteAccountError,
    build_cli_authorize_url,
    generate_pkce_pair,
    render_totp_qr_halfblocks,
)
from ..core.remote_unidl import DEFAULT_REMOTE_UNIDL_PORTAL
from .bidi import escape_markup, visual_markup
from .chrome import CloseMark
from .input import ClipboardInput as Input


class BrowserAuthModal(ModalScreen[OAuthExchangeResult | None]):
    """RFC 8252 browser sign-in / Discord bind / trial-claim flow with loopback + manual fallback."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
    ]

    def __init__(
        self,
        *,
        action: str = "login",
        portal_url: str = DEFAULT_REMOTE_UNIDL_PORTAL,
    ) -> None:
        super().__init__()
        self._action = action if action in {"login", "bind", "claim"} else "login"
        self._portal_url = portal_url or DEFAULT_REMOTE_UNIDL_PORTAL
        self._verifier = self._state = ""
        self._retry_required = False
        self._loopback: LoopbackAuthServer | None = None
        self._authorize_url = ""
        self._busy = False
        self._completed = False
        self._pending_exchange: OAuthExchangeResult | None = None

    def compose(self) -> ComposeResult:
        if self._action == "bind":
            title = tr("remote_unidl.acct.bind_modal_title", default="Bind Discord Account")
            help_text = tr(
                "remote_unidl.acct.bind_modal_help",
                default="Your browser will open app.unidl.net to bind Discord and return automatically.",
            )
        elif self._action == "claim":
            title = tr("remote_unidl.acct.claim_modal_title", default="Claim Trial API Key")
            help_text = tr(
                "remote_unidl.acct.claim_modal_help",
                default="Complete Cloudflare verification in your browser to claim your one-time trial API key.",
            )
        else:
            title = tr(
                "remote_unidl.acct.login_modal_title",
                default="Sign in with Discord / Account",
            )
            help_text = tr(
                "remote_unidl.acct.login_modal_help",
                default="Sign in or register with Discord (or existing email/password) in your browser, then approve UniDL TUI.",
            )

        with Vertical(id="remote-unidl-modal-card", classes="-key-editor"):
            with Horizontal(classes="modal-head"):
                yield Static(title, id="resource-editor-title")
                yield CloseMark()
            yield Static(help_text, id="resource-editor-help")
            with VerticalScroll(id="remote-unidl-modal-fields"):
                yield Static("", id="remote-unidl-auth-status")
                yield Label(
                    tr(
                        "remote_unidl.acct.manual_code_label",
                        default="Manual one-time code (SSH / fallback)",
                    ),
                    classes="resource-field-label",
                )
                yield Input(
                    value="",
                    placeholder=tr(
                        "remote_unidl.acct.manual_code_ph",
                        default="Paste 60s code from browser if localhost callback did not trigger",
                    ),
                    id="remote-unidl-auth-code",
                )
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(
                    tr("remote_unidl.acct.submit_code", default="Submit Code"),
                    variant="primary",
                    id="remote-unidl-auth-submit",
                )
                yield Button(
                    tr("remote_unidl.acct.open_browser", default="Open Browser"),
                    id="remote-unidl-auth-open",
                )
                yield Button(
                    tr("remote_unidl.acct.copy_link", default="Copy Link"),
                    id="remote-unidl-auth-copy",
                )
                yield Button(phrase("Cancel"), id="remote-unidl-auth-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-editor-error", Static).display = False
        self._start_authorization()
        self.app.open_url(self._authorize_url)

    def _start_authorization(self) -> None:
        self._stop_loopback()
        self._set_error("")
        self._retry_required = False
        self._verifier, challenge = generate_pkce_pair()
        self._state = secrets.token_urlsafe(24)
        srv = LoopbackAuthServer(self._state)
        try:
            port = srv.start()
        except OSError:
            port = 0
        if port > 0:
            self._loopback = srv
        else:
            srv.close()

        self._authorize_url = build_cli_authorize_url(
            code_challenge=challenge,
            state=self._state,
            port=port,
            action=self._action,
            portal_url=self._portal_url,
        )
        if port > 0:
            self._set_status(
                tr(
                    "remote_unidl.acct.waiting_loopback",
                    port=port,
                    default=f"Listening on 127.0.0.1:{port} — waiting for browser approval...",
                )
            )
            self._await_loopback(srv, self._state)
        else:
            self._set_status(
                tr(
                    "remote_unidl.acct.manual_mode_ready",
                    default="Local callback unavailable; approve in browser and paste the one-time code below.",
                )
            )

    def on_unmount(self) -> None:
        self._completed = True
        self._stop_loopback()

    def _stop_loopback(self) -> None:
        srv = self._loopback
        self._loopback = None
        if srv is not None:
            srv.close()

    def _set_status(self, message: str) -> None:
        if self.is_attached:
            self.query_one("#remote-unidl-auth-status", Static).update(
                f"[$accent]●[/] {visual_markup(message)}"
            )

    def _set_error(self, message: str) -> None:
        if not self.is_mounted:
            return
        err = self.query_one("#resource-editor-error", Static)
        err.display = bool(message)
        err.update(f"[$bad]{visual_markup(message)}[/]" if message else "")

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        if not self.is_mounted:
            return
        self.query_one("#remote-unidl-auth-submit", Button).disabled = busy
        self.query_one("#remote-unidl-auth-code", Input).disabled = busy

    @work(group="oauth-listener", exclusive=True, description="Wait for local OAuth callback")
    async def _await_loopback(self, srv: LoopbackAuthServer, state: str) -> None:
        result = await asyncio.to_thread(srv.wait, 300.0)
        if srv is not self._loopback or state != self._state:
            return
        self._stop_loopback()
        self._retry_required = True
        if self._completed or not self.is_mounted:
            return
        if result is None:
            self._set_error(
                tr(
                    "remote_unidl.acct.timeout",
                    default="Browser authorization timed out. Click Open Browser to retry or paste a manual code.",
                )
            )
            return
        if result.error:
            if result.error == "cancelled":
                return
            self._set_error(
                tr(
                    "remote_unidl.acct.browser_cancelled",
                    default="Authorization was cancelled in the browser.",
                )
            )
            return
        if result.code:
            self._exchange_code(result.code)

    def _exchange_code(self, code: str) -> None:
        if self._busy or self._completed:
            return
        self._set_busy(True)
        self._stop_loopback()
        self._retry_required = True
        self._exchange_worker(code, self._verifier)

    @work(group="oauth-exchange", exclusive=True, description="Exchange PKCE authorization code")
    async def _exchange_worker(self, code: str, verifier: str) -> None:
        self._set_error("")
        self._set_status(
            tr("remote_unidl.acct.exchanging", default="Verifying PKCE authorization code...")
        )
        client = RemoteAccountClient(self._portal_url)
        try:
            exchanged = await asyncio.to_thread(client.exchange_oauth_code, code, verifier)
        except RemoteAccountError as exc:
            self._set_busy(False)
            self._set_error(str(exc))
            return
        except Exception:
            self._set_busy(False)
            self._set_error(tr("remote_unidl.state.unavailable", default="Server unavailable"))
            return
        if self._completed:
            return
        self._completed = True
        self._stop_loopback()
        if self.is_mounted and self.app.screen is self:
            self.dismiss(exchanged)
        elif self.is_mounted:
            self._pending_exchange = exchanged

    def on_screen_resume(self) -> None:
        result = self._pending_exchange
        if result is not None and self.app.screen is self:
            self._pending_exchange = None
            self.dismiss(result)

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self._submit_manual_code()

    def _submit_manual_code(self) -> None:
        code = self.query_one("#remote-unidl-auth-code", Input).value.strip()
        if not code:
            self._set_error(
                tr("remote_unidl.acct.need_code", default="Paste the one-time code from your browser first.")
            )
            return
        self._exchange_code(code)

    def action_cancel(self) -> None:
        self._completed = True
        self._stop_loopback()
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        btn = event.button.id or ""
        if btn in {"remote-unidl-auth-open", "remote-unidl-auth-copy"}:
            if self._busy or self._completed:
                return
            if self._retry_required or (self._loopback is None and btn == "remote-unidl-auth-open"):
                self.query_one("#remote-unidl-auth-code", Input).value = ""
                self._start_authorization()
        if btn == "remote-unidl-auth-submit":
            self._submit_manual_code()
        elif btn == "remote-unidl-auth-open":
            if self._authorize_url:
                self.app.open_url(self._authorize_url)
        elif btn == "remote-unidl-auth-copy":
            if self._authorize_url and self.app.copy_text(self._authorize_url):
                self.notify(
                    tr("remote_unidl.acct.link_copied", default="Authorization link copied."),
                    timeout=3,
                )
        else:
            self.action_cancel()


class CreateCloudKeyModal(ModalScreen[tuple[str, bool] | None]):
    """Prompt for a new server-side API key label and optional immediate local activation."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
    ]

    def __init__(self, *, default_activate: bool = True) -> None:
        super().__init__()
        host = socket.gethostname().split(".")[0][:32] or "device"
        self._default_label = f"tui-{host}"
        self._activate = bool(default_activate)

    def compose(self) -> ComposeResult:
        with Vertical(id="remote-unidl-modal-card"):
            with Horizontal(classes="modal-head"):
                yield Static(
                    tr("remote_unidl.acct.create_key_title", default="Create Cloud API Key"),
                    id="resource-editor-title",
                )
                yield CloseMark()
            yield Static(
                tr(
                    "remote_unidl.acct.create_key_help",
                    default="Creates a new API key on your official Remote UniDL account. The secret is shown only once.",
                ),
                id="resource-editor-help",
            )
            with VerticalScroll(id="remote-unidl-modal-fields"):
                yield Label(
                    tr("remote_unidl.keys.field_label", default="Key label"),
                    classes="resource-field-label -first",
                )
                yield Input(value=self._default_label, id="remote-unidl-newkey-label")
                with Horizontal(id="remote-unidl-modal-toggle-row"):
                    yield Button(self._toggle_label(), id="remote-unidl-newkey-activate")
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(
                    tr("remote_unidl.acct.create_key_btn", default="Create Key"),
                    variant="primary",
                    id="remote-unidl-newkey-save",
                )
                yield Button(phrase("Cancel"), id="remote-unidl-newkey-cancel")

    def _toggle_label(self) -> str:
        state = tr("remote_unidl.state.on", default="On") if self._activate else tr("remote_unidl.state.off", default="Off")
        return tr(
            "remote_unidl.acct.activate_local_btn",
            state=state,
            default=f"Activate on this device: {state}",
        )

    def on_mount(self) -> None:
        self.query_one("#resource-editor-error", Static).display = False
        self.query_one("#remote-unidl-newkey-label", Input).focus()

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self.action_save()

    def action_save(self) -> None:
        label = self.query_one("#remote-unidl-newkey-label", Input).value.strip()[:120]
        if not label:
            err = self.query_one("#resource-editor-error", Static)
            err.display = True
            err.update(f"[$bad]{visual_markup(tr('remote_unidl.acct.need_label', default='Enter a label for the key.'))}[/]")
            return
        self.dismiss((label, self._activate))

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        btn = event.button.id or ""
        if btn == "remote-unidl-newkey-save":
            self.action_save()
        elif btn == "remote-unidl-newkey-activate":
            self._activate = not self._activate
            event.button.label = self._toggle_label()
        else:
            self.action_cancel()


class NewCloudKeyRevealModal(ModalScreen[bool]):
    """Show a newly minted cloud API key once with Copy & Activate buttons."""

    BINDINGS = [
        Binding("escape", "close_modal", "Close", show=False),
        Binding("ctrl+b", "close_modal", "Close", show=False),
    ]

    def __init__(self, *, label: str, api_key: str) -> None:
        super().__init__()
        self._label = label
        self._api_key = api_key

    def compose(self) -> ComposeResult:
        with Vertical(id="remote-unidl-modal-card"):
            with Horizontal(classes="modal-head"):
                yield Static(
                    tr("remote_unidl.acct.key_created_title", default="New Cloud API Key"),
                    id="resource-editor-title",
                )
                yield CloseMark()
            yield Static(
                tr(
                    "remote_unidl.acct.key_created_help",
                    label=self._label,
                    default=f"Key '{self._label}' was created. Copy it now — the server will never show it again.",
                ),
                id="resource-editor-help",
            )
            with VerticalScroll(id="remote-unidl-modal-fields"):
                yield Static(f"[$accent]{escape_markup(self._api_key)}[/]", id="remote-unidl-reveal-value")
            with Horizontal(id="resource-editor-actions"):
                yield Button(
                    tr("remote_unidl.acct.copy_key", default="Copy Key"),
                    variant="primary",
                    id="remote-unidl-reveal-copy",
                )
                yield Button(
                    tr("remote_unidl.acct.use_on_device", default="Activate Here"),
                    id="remote-unidl-reveal-activate",
                )
                yield Button(phrase("Done"), id="remote-unidl-reveal-done")

    def action_close_modal(self) -> None:
        self.dismiss(False)

    def go_back(self) -> bool:
        self.action_close_modal()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        btn = event.button.id or ""
        if btn == "remote-unidl-reveal-copy":
            if self.app.copy_text(self._api_key):
                self.notify(tr("remote_unidl.acct.key_copied", default="API key copied."), timeout=3)
        elif btn == "remote-unidl-reveal-activate":
            self.dismiss(True)
        else:
            self.dismiss(False)


class RedeemInviteModal(ModalScreen[str | None]):
    """Prompt for an invite code to monotonically upgrade account tier & quotas."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="remote-unidl-modal-card"):
            with Horizontal(classes="modal-head"):
                yield Static(
                    tr("remote_unidl.acct.redeem_title", default="Redeem Invite Code"),
                    id="resource-editor-title",
                )
                yield CloseMark()
            yield Static(
                tr(
                    "remote_unidl.acct.redeem_help",
                    default="Enter an invite code to upgrade your tier, daily quota, and authorized scopes.",
                ),
                id="resource-editor-help",
            )
            with VerticalScroll(id="remote-unidl-modal-fields"):
                yield Label(
                    tr("remote_unidl.acct.invite_label", default="Invite code"),
                    classes="resource-field-label -first",
                )
                yield Input(value="", placeholder="UNIDL-XXXX-XXXX", id="remote-unidl-invite-input")
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(
                    tr("remote_unidl.acct.redeem_btn", default="Redeem"),
                    variant="primary",
                    id="remote-unidl-invite-save",
                )
                yield Button(phrase("Cancel"), id="remote-unidl-invite-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-editor-error", Static).display = False
        self.query_one("#remote-unidl-invite-input", Input).focus()

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self.action_save()

    def action_save(self) -> None:
        code = self.query_one("#remote-unidl-invite-input", Input).value.strip()
        if not code:
            err = self.query_one("#resource-editor-error", Static)
            err.display = True
            err.update(f"[$bad]{visual_markup(tr('remote_unidl.acct.need_invite', default='Please enter an invite code.'))}[/]")
            return
        self.dismiss(code)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "remote-unidl-invite-save":
            self.action_save()
        else:
            self.action_cancel()


class ChangePasswordModal(ModalScreen[tuple[str, str, str] | None]):
    """Change password for email/password accounts (never saved locally)."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="remote-unidl-modal-card", classes="-key-editor"):
            with Horizontal(classes="modal-head"):
                yield Static(
                    tr("remote_unidl.acct.pwd_title", default="Change Account Password"),
                    id="resource-editor-title",
                )
                yield CloseMark()
            yield Static(
                tr(
                    "remote_unidl.acct.pwd_help",
                    default="Updating your password immediately signs out all other web and TUI sessions.",
                ),
                id="resource-editor-help",
            )
            with VerticalScroll(id="remote-unidl-modal-fields"):
                yield Label(
                    tr("remote_unidl.acct.pwd_current", default="Current password"),
                    classes="resource-field-label -first",
                )
                yield Input(value="", password=True, id="remote-unidl-pwd-cur")
                yield Label(
                    tr("remote_unidl.acct.pwd_new", default="New password (min 8 characters)"),
                    classes="resource-field-label",
                )
                yield Input(value="", password=True, id="remote-unidl-pwd-new")
                yield Label(
                    tr("remote_unidl.acct.pwd_confirm", default="Confirm new password"),
                    classes="resource-field-label",
                )
                yield Input(value="", password=True, id="remote-unidl-pwd-confirm")
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(
                    tr("remote_unidl.acct.pwd_save", default="Update Password"),
                    variant="primary",
                    id="remote-unidl-pwd-save",
                )
                yield Button(phrase("Cancel"), id="remote-unidl-pwd-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-editor-error", Static).display = False
        self.query_one("#remote-unidl-pwd-cur", Input).focus()

    def _set_error(self, message: str) -> None:
        err = self.query_one("#resource-editor-error", Static)
        err.display = bool(message)
        err.update(f"[$bad]{visual_markup(message)}[/]" if message else "")

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self.action_save()

    def action_save(self) -> None:
        cur = self.query_one("#remote-unidl-pwd-cur", Input).value
        new = self.query_one("#remote-unidl-pwd-new", Input).value
        confirm = self.query_one("#remote-unidl-pwd-confirm", Input).value
        if not cur:
            self._set_error(tr("remote_unidl.acct.pwd_need_cur", default="Enter your current password."))
            return
        if len(new) < 8:
            self._set_error(
                tr("remote_unidl.acct.pwd_too_short", default="New password must be at least 8 characters.")
            )
            return
        if new != confirm:
            self._set_error(
                tr("remote_unidl.acct.pwd_mismatch", default="New passwords do not match.")
            )
            return
        self.dismiss((cur, new, confirm))

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "remote-unidl-pwd-save":
            self.action_save()
        else:
            self.action_cancel()


class EnableMfaModal(ModalScreen[str | None]):
    """Show TOTP secret + terminal QR code and verify a 6-digit code to enable 2FA."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
    ]

    def __init__(self, *, secret: str, otpauth_uri: str) -> None:
        super().__init__()
        self._secret = secret
        self._uri = otpauth_uri
        self._qr_text = render_totp_qr_halfblocks(otpauth_uri)

    def compose(self) -> ComposeResult:
        with Vertical(id="remote-unidl-modal-card", classes="-key-editor -flex"):
            with Horizontal(classes="modal-head"):
                yield Static(
                    tr("remote_unidl.acct.mfa_enable_title", default="Enable 2FA (TOTP)"),
                    id="resource-editor-title",
                )
                yield CloseMark()
            yield Static(
                tr(
                    "remote_unidl.acct.mfa_enable_help",
                    default="Scan the QR code or enter the secret in your Authenticator app, then submit the 6-digit code.",
                ),
                id="resource-editor-help",
            )
            with VerticalScroll(id="remote-unidl-modal-fields"):
                yield Static(
                    f"[$dim]{escape_markup(tr('remote_unidl.acct.mfa_secret_label', default='Setup key'))}:[/] "
                    f"[$accent]{escape_markup(self._secret)}[/]",
                    id="remote-unidl-mfa-secret",
                )
                if self._qr_text:
                    yield Static(self._qr_text, id="remote-unidl-mfa-qr")
                yield Label(
                    tr("remote_unidl.acct.mfa_code_label", default="6-digit authenticator code"),
                    classes="resource-field-label",
                )
                yield Input(value="", placeholder="123456", id="remote-unidl-mfa-code")
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(
                    tr("remote_unidl.acct.mfa_enable_btn", default="Verify & Enable"),
                    variant="primary",
                    id="remote-unidl-mfa-save",
                )
                yield Button(
                    tr("remote_unidl.acct.copy_secret", default="Copy Secret"),
                    id="remote-unidl-mfa-copy",
                )
                yield Button(phrase("Cancel"), id="remote-unidl-mfa-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-editor-error", Static).display = False
        self.query_one("#remote-unidl-mfa-code", Input).focus()

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self.action_save()

    def action_save(self) -> None:
        code = self.query_one("#remote-unidl-mfa-code", Input).value.strip().replace(" ", "")
        if len(code) < 6 or not code.isdigit():
            err = self.query_one("#resource-editor-error", Static)
            err.display = True
            err.update(
                f"[$bad]{visual_markup(tr('remote_unidl.acct.mfa_need_code', default='Enter the 6-digit authenticator code.'))}[/]"
            )
            return
        self.dismiss(code)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        btn = event.button.id or ""
        if btn == "remote-unidl-mfa-save":
            self.action_save()
        elif btn == "remote-unidl-mfa-copy":
            if self.app.copy_text(self._secret):
                self.notify(tr("remote_unidl.acct.secret_copied", default="2FA secret copied."), timeout=3)
        else:
            self.action_cancel()


class DisableMfaModal(ModalScreen[tuple[str, str] | None]):
    """Confirm disabling 2FA with current password (if applicable) + 6-digit TOTP code."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Save", show=False, priority=True),
    ]

    def __init__(self, *, require_password: bool) -> None:
        super().__init__()
        self._require_password = bool(require_password)

    def compose(self) -> ComposeResult:
        with Vertical(id="remote-unidl-modal-card"):
            with Horizontal(classes="modal-head"):
                yield Static(
                    tr("remote_unidl.acct.mfa_disable_title", default="Disable 2FA (TOTP)"),
                    id="resource-editor-title",
                )
                yield CloseMark()
            yield Static(
                tr(
                    "remote_unidl.acct.mfa_disable_help",
                    default="Disabling 2FA revokes all previous web and TUI sessions.",
                ),
                id="resource-editor-help",
            )
            with VerticalScroll(id="remote-unidl-modal-fields"):
                if self._require_password:
                    yield Label(
                        tr("remote_unidl.acct.pwd_current", default="Current password"),
                        classes="resource-field-label -first",
                    )
                    yield Input(value="", password=True, id="remote-unidl-mfad-pwd")
                yield Label(
                    tr("remote_unidl.acct.mfa_code_label", default="6-digit authenticator code"),
                    classes="resource-field-label" + ("" if self._require_password else " -first"),
                )
                yield Input(value="", placeholder="123456", id="remote-unidl-mfad-code")
            yield Static("", id="resource-editor-error")
            with Horizontal(id="resource-editor-actions"):
                yield Button(
                    tr("remote_unidl.acct.mfa_disable_btn", default="Disable 2FA"),
                    variant="error",
                    id="remote-unidl-mfad-save",
                )
                yield Button(phrase("Cancel"), id="remote-unidl-mfad-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-editor-error", Static).display = False
        first_id = "#remote-unidl-mfad-pwd" if self._require_password else "#remote-unidl-mfad-code"
        self.query_one(first_id, Input).focus()

    def _set_error(self, message: str) -> None:
        err = self.query_one("#resource-editor-error", Static)
        err.display = bool(message)
        err.update(f"[$bad]{visual_markup(message)}[/]" if message else "")

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self.action_save()

    def action_save(self) -> None:
        pwd = (
            self.query_one("#remote-unidl-mfad-pwd", Input).value
            if self._require_password
            else ""
        )
        code = self.query_one("#remote-unidl-mfad-code", Input).value.strip().replace(" ", "")
        if self._require_password and not pwd:
            self._set_error(tr("remote_unidl.acct.pwd_need_cur", default="Enter your current password."))
            return
        if len(code) < 6 or not code.isdigit():
            self._set_error(
                tr("remote_unidl.acct.mfa_need_code", default="Enter the 6-digit authenticator code.")
            )
            return
        self.dismiss((pwd, code))

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "remote-unidl-mfad-save":
            self.action_save()
        else:
            self.action_cancel()
