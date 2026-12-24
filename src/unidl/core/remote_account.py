"""Official Remote UniDL Account OAuth (RFC 8252 Loopback + PKCE) and Account API client.

Security boundaries:
- Strictly communicates with the official portal origin (``https://app.unidl.net``) over HTTPS
  with ``allow_redirects=False`` and ``trust_env=False``.
- Stores the dedicated ``udl_acct_...`` bearer token in an owner-only (``0o600``) file inside
  ``config.paths.tokens`` — strictly separate from ``unidl.yaml`` and from API keys
  (``udl_live_...``).
- Ephemeral OAuth callback listener binds strictly to ``127.0.0.1:0`` (never ``0.0.0.0``),
  verifies ``state`` in constant time, serves static non-reflected HTML, and shuts down after
  handling one callback or on cancel/timeout.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from .network import NetworkSession, request_with_aia_fallback
from .remote_unidl import DEFAULT_REMOTE_UNIDL_PORTAL
from .secureio import FILE_MODE, atomic_write_text, locked_path, private_directory

ACCOUNT_SESSION_FILENAME = "remote_unidl_account.json"
_TUI_TOKEN_PREFIX = "udl_acct_"


def _response_bool(value: object, default: bool = False) -> bool:
    """Coerce untrusted account JSON without treating ``"false"`` as true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off", ""}:
            return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    return default


def _response_int(value: object, default: int = 0, *, minimum: int | None = None) -> int:
    """Parse a bounded integer from an untrusted portal response."""
    if isinstance(value, bool):
        result = default
    else:
        try:
            result = int(value) if value not in (None, "") else default
        except (TypeError, ValueError, OverflowError):
            result = default
    return max(minimum, result) if minimum is not None else result


class RemoteAccountError(RuntimeError):
    """Structured error from the Remote UniDL Account API or OAuth flow."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        code: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)

    @property
    def expired(self) -> bool:
        return self.status_code == 401


@dataclass(frozen=True, slots=True)
class AccountApiKeyItem:
    id: int
    label: str
    key_prefix: str
    is_active: bool
    created_at: str = ""
    last_used_at: str = ""


@dataclass(frozen=True, slots=True)
class RemoteAccountSnapshot:
    display_name: str
    email: str
    is_discord_only: bool
    tier: str
    is_trial: bool
    discord_bound: bool
    discord_user_id: str
    discord_username: str
    discord_configured: bool
    totp_enabled: bool
    today_usage: int
    daily_quota: int
    daily_remaining: int
    rpm_limit: int
    scopes: tuple[str, ...]
    active_key_count: int
    max_api_keys: int
    trial_claimed: bool
    trial_issuance_enabled: bool
    trial_daily_quota: int
    trial_rpm_limit: int
    discord_claimed_ever: bool
    can_claim_trial: bool
    turnstile_required: bool
    api_endpoint: str
    portal_url: str
    api_keys: tuple[AccountApiKeyItem, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RemoteAccountSnapshot:
        keys: list[AccountApiKeyItem] = []
        for item in raw.get("api_keys") or ():
            if not isinstance(item, dict):
                continue
            try:
                kid = int(item["id"])
            except (KeyError, TypeError, ValueError):
                continue
            keys.append(
                AccountApiKeyItem(
                    id=kid,
                    label=str(item.get("label") or "").strip(),
                    key_prefix=str(item.get("key_prefix") or "").strip(),
                    is_active=_response_bool(item.get("is_active", False)),
                    created_at=str(item.get("created_at") or "").strip(),
                    last_used_at=str(item.get("last_used_at") or "").strip(),
                )
            )
        scopes = tuple(
            str(s).strip()
            for s in (raw.get("scopes") or ())
            if str(s).strip()
        )
        return cls(
            display_name=str(raw.get("display_name") or "").strip(),
            email=str(raw.get("email") or "").strip(),
            is_discord_only=_response_bool(raw.get("is_discord_only", False)),
            tier=str(raw.get("tier") or "trial").strip().lower(),
            is_trial=_response_bool(raw.get("is_trial", False)),
            discord_bound=_response_bool(raw.get("discord_bound", False)),
            discord_user_id=str(raw.get("discord_user_id") or "").strip(),
            discord_username=str(raw.get("discord_username") or "").strip(),
            discord_configured=_response_bool(raw.get("discord_configured", False)),
            totp_enabled=_response_bool(raw.get("totp_enabled", False)),
            today_usage=_response_int(raw.get("today_usage")),
            daily_quota=_response_int(raw.get("daily_quota")),
            daily_remaining=_response_int(raw.get("daily_remaining")),
            rpm_limit=_response_int(raw.get("rpm_limit")),
            scopes=scopes,
            active_key_count=_response_int(raw.get("active_key_count")),
            max_api_keys=_response_int(raw.get("max_api_keys"), 1, minimum=1),
            trial_claimed=_response_bool(raw.get("trial_claimed", False)),
            trial_issuance_enabled=_response_bool(raw.get("trial_issuance_enabled", False)),
            trial_daily_quota=_response_int(raw.get("trial_daily_quota")),
            trial_rpm_limit=_response_int(raw.get("trial_rpm_limit")),
            discord_claimed_ever=_response_bool(raw.get("discord_claimed_ever", False)),
            can_claim_trial=_response_bool(raw.get("can_claim_trial", False)),
            turnstile_required=_response_bool(raw.get("turnstile_required", False)),
            api_endpoint=str(raw.get("api_endpoint") or "").strip(),
            portal_url=DEFAULT_REMOTE_UNIDL_PORTAL,
            api_keys=tuple(keys),
        )


@dataclass(frozen=True, slots=True)
class OAuthExchangeResult:
    account_token: str = field(repr=False)
    account: RemoteAccountSnapshot
    newly_claimed_api_key: str = field(default="", repr=False)
    newly_claimed_label: str = ""


@dataclass(slots=True)
class StoredAccountSession:
    account_token: str = field(default="", repr=False)
    portal_url: str = DEFAULT_REMOTE_UNIDL_PORTAL
    display_name: str = ""
    tier: str = ""
    saved_at: int = 0

    @property
    def is_signed_in(self) -> bool:
        return bool(self.account_token.strip().startswith(_TUI_TOKEN_PREFIX))


def normalize_portal_url(
    raw: str = DEFAULT_REMOTE_UNIDL_PORTAL,
    *,
    allow_http_localhost: bool = False,
) -> str:
    text = str(raw or DEFAULT_REMOTE_UNIDL_PORTAL).strip().rstrip("/")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise RemoteAccountError("Invalid Remote UniDL portal URL")
    try:
        parsed = urlparse(text)
        port = parsed.port
    except ValueError as exc:
        raise RemoteAccountError("Invalid Remote UniDL portal URL") from exc
    host = (parsed.hostname or "").lower()
    if not host or parsed.username is not None or parsed.path or "?" in text or "#" in text:
        raise RemoteAccountError("Invalid Remote UniDL portal URL")
    official_hosts = {
        urlparse(DEFAULT_REMOTE_UNIDL_PORTAL).hostname,
        "app.unidlapp.com",
    }
    if parsed.scheme == "https" and host in official_hosts and port in (None, 443):
        return DEFAULT_REMOTE_UNIDL_PORTAL
    if allow_http_localhost and parsed.scheme == "http" and host in {"127.0.0.1", "localhost"}:
        return text
    raise RemoteAccountError("Remote UniDL account must use the official HTTPS portal")


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 PKCE ``(code_verifier, code_challenge_s256)``."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def build_cli_authorize_url(
    *,
    code_challenge: str,
    state: str,
    port: int,
    action: str = "login",
    portal_url: str = DEFAULT_REMOTE_UNIDL_PORTAL,
    allow_http_localhost: bool = False,
) -> str:
    base = normalize_portal_url(portal_url, allow_http_localhost=allow_http_localhost)
    clean_port = int(port)
    if clean_port != 0 and not (1024 <= clean_port <= 65535):
        raise RemoteAccountError("Loopback port must be 0 or between 1024 and 65535")
    clean_action = action if action in {"login", "bind", "claim"} else "login"
    qs = urlencode(
        {
            "challenge": code_challenge,
            "state": state,
            "port": str(clean_port),
            "action": clean_action,
        }
    )
    return f"{base}/auth/cli/authorize?{qs}"


class RemoteAccountStore:
    """Owner-only (``0o600``) local persistence for the TUI Account Session token."""

    def __init__(self, tokens_dir: Path) -> None:
        self._dir = Path(tokens_dir)
        self._path = self._dir / ACCOUNT_SESSION_FILENAME

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> StoredAccountSession | None:
        if self._path.is_symlink() or not self._path.is_file():
            return None
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        token = str(raw.get("account_token") or "").strip()
        if not token.startswith(_TUI_TOKEN_PREFIX):
            return None
        try:
            portal_url = normalize_portal_url(str(raw.get("portal_url") or DEFAULT_REMOTE_UNIDL_PORTAL))
            saved_at = int(raw.get("saved_at") or 0)
        except (RemoteAccountError, TypeError, ValueError, OverflowError):
            return None
        return StoredAccountSession(
            account_token=token,
            portal_url=portal_url,
            display_name=str(raw.get("display_name") or "").strip(),
            tier=str(raw.get("tier") or "").strip().lower(),
            saved_at=saved_at,
        )

    def save(
        self,
        account_token: str,
        *,
        portal_url: str = DEFAULT_REMOTE_UNIDL_PORTAL,
        snapshot: RemoteAccountSnapshot | None = None,
    ) -> StoredAccountSession:
        token = str(account_token or "").strip()
        if not token.startswith(_TUI_TOKEN_PREFIX):
            raise RemoteAccountError("Invalid Remote UniDL account session token")
        portal_url = normalize_portal_url(portal_url)
        private_directory(self._dir)
        if self._path.is_symlink():
            self._path.unlink()
        session = StoredAccountSession(
            account_token=token,
            portal_url=portal_url,
            display_name=snapshot.display_name if snapshot else "",
            tier=snapshot.tier if snapshot else "",
            saved_at=int(time.time()),
        )
        payload = json.dumps(
            {
                "account_token": session.account_token,
                "portal_url": session.portal_url,
                "display_name": session.display_name,
                "tier": session.tier,
                "saved_at": session.saved_at,
            },
            indent=2,
        )
        with locked_path(self._path):
            atomic_write_text(self._path, payload + "\n", mode=FILE_MODE)
        return session

    def clear(self) -> None:
        if not self._path.exists() and not self._path.is_symlink():
            return
        try:
            with locked_path(self._path):
                self._path.unlink(missing_ok=True)
        except OSError:
            self._path.unlink(missing_ok=True)


_CALLBACK_OK_HTML = (
    b"<!doctype html><html><head><meta charset='utf-8'>"
    b"<meta name='referrer' content='no-referrer'>"
    b"<title>UniDL TUI</title>"
    b"<style>body{font-family:system-ui,sans-serif;background:#0f172a;color:#e2e8f0;"
    b"display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}"
    b".card{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:28px 32px;"
    b"max-width:440px;text-align:center}h1{font-size:20px;margin:0 0 10px}"
    b"p{color:#94a3b8;margin:0;line-height:1.5}</style></head>"
    b"<body><div class='card'><h1>UniDL TUI Authorized</h1>"
    b"<p>Authentication complete. You can close this browser tab and return to UniDL.</p>"
    b"</div></body></html>"
)

_CALLBACK_CANCEL_HTML = (
    b"<!doctype html><html><head><meta charset='utf-8'>"
    b"<meta name='referrer' content='no-referrer'>"
    b"<title>UniDL TUI</title>"
    b"<style>body{font-family:system-ui,sans-serif;background:#0f172a;color:#e2e8f0;"
    b"display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}"
    b".card{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:28px 32px;"
    b"max-width:440px;text-align:center}h1{font-size:20px;margin:0 0 10px}"
    b"p{color:#94a3b8;margin:0;line-height:1.5}</style></head>"
    b"<body><div class='card'><h1>Authorization Cancelled</h1>"
    b"<p>You can close this browser tab and return to UniDL.</p>"
    b"</div></body></html>"
)

_CALLBACK_ERR_HTML = (
    b"<!doctype html><html><head><meta charset='utf-8'>"
    b"<meta name='referrer' content='no-referrer'>"
    b"<title>UniDL TUI</title></head>"
    b"<body><p>Invalid authorization callback. Please retry from UniDL.</p></body></html>"
)


@dataclass(frozen=True, slots=True)
class LoopbackCallbackResult:
    code: str = ""
    error: str = ""


class _StrictLoopbackHTTPServer(HTTPServer):
    allow_reuse_address = False
    address_family = socket.AF_INET

    def get_request(self):
        conn, peer = super().get_request()
        conn.settimeout(3.0)
        return conn, peer


class LoopbackAuthServer:
    """Single-use ``127.0.0.1`` loopback listener for RFC 8252 browser callbacks."""

    def __init__(self, expected_state: str) -> None:
        self._expected_state = expected_state
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._result: LoopbackCallbackResult | None = None
        self._closed = False
        self._server: _StrictLoopbackHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def start(self) -> int:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send_html(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store, private")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path != "/callback":
                    self._send_html(404, _CALLBACK_ERR_HTML)
                    return
                qs = parse_qs(parsed.query, keep_blank_values=False)
                state = (qs.get("state") or [""])[0].strip()
                if not state or not hmac.compare_digest(state.encode(), parent._expected_state.encode()):
                    self._send_html(400, _CALLBACK_ERR_HTML)
                    return
                error = (qs.get("error") or [""])[0].strip()
                code = (qs.get("code") or [""])[0].strip()
                if error:
                    parent._deliver(LoopbackCallbackResult(error=error))
                    self._send_html(200, _CALLBACK_CANCEL_HTML)
                    return
                if not code:
                    self._send_html(400, _CALLBACK_ERR_HTML)
                    return
                parent._deliver(LoopbackCallbackResult(code=code))
                self._send_html(200, _CALLBACK_OK_HTML)

        server = _StrictLoopbackHTTPServer(("127.0.0.1", 0), _Handler)
        self._server = server
        self.port = int(server.server_address[1])
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="unidl-oauth-loopback",
            daemon=True,
        )
        self._thread.start()
        return self.port

    def _deliver(self, result: LoopbackCallbackResult) -> None:
        with self._lock:
            if self._result is None:
                self._result = result
                self._event.set()

    def wait(self, timeout: float = 300.0) -> LoopbackCallbackResult | None:
        if self._event.wait(timeout=timeout):
            with self._lock:
                return self._result
        return None

    def cancel(self) -> None:
        self._deliver(LoopbackCallbackResult(error="cancelled"))
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            # Wake ``wait()`` immediately when the modal is cancelled. Closing
            # the HTTP server alone does not wake the separate callback waiter.
            self._event.set()
            server = self._server
            self._server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass


class RemoteAccountClient:
    """HTTPS-only client for ``https://app.unidl.net/auth/cli/account/*``."""

    def __init__(
        self,
        portal_url: str = DEFAULT_REMOTE_UNIDL_PORTAL,
        *,
        timeout: float = 20.0,
        allow_http_localhost: bool = False,
    ) -> None:
        self.portal_url = normalize_portal_url(
            portal_url, allow_http_localhost=allow_http_localhost
        )
        self.timeout = max(5.0, float(timeout))

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        account_token: str = "",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Accept": "application/json",
            "User-Agent": "unidl",
        }
        if account_token:
            token = account_token.strip()
            if not token.startswith(_TUI_TOKEN_PREFIX):
                raise RemoteAccountError("Invalid account session token", status_code=401)
            headers["Authorization"] = f"Bearer {token}"

        url = f"{self.portal_url}{path}"
        try:
            with NetworkSession() as session:
                session.trust_env = False
                resp = request_with_aia_fallback(
                    session,
                    method,
                    url,
                    retry_delays=(0.2, 0.5),
                    pre_response_only=(method.upper() not in {"GET", "HEAD"}),
                    headers=headers,
                    json=payload if payload is not None else None,
                    timeout=self.timeout,
                    allow_redirects=False,
                )
        except requests.RequestException as exc:
            raise RemoteAccountError(
                "Could not reach Remote UniDL account server",
                code="offline",
            ) from exc

        if 300 <= resp.status_code < 400:
            raise RemoteAccountError(
                f"Account server returned unexpected redirect ({resp.status_code})",
                status_code=resp.status_code,
                code="redirect",
            )

        data: dict[str, Any] = {}
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                data = parsed
        except ValueError:
            data = {}

        if resp.status_code >= 400:
            msg = str(
                data.get("message")
                or data.get("detail")
                or f"Server returned HTTP {resp.status_code}"
            ).strip()
            err_code = str(data.get("error") or "").strip()
            raise RemoteAccountError(msg, status_code=resp.status_code, code=err_code)

        return data

    def exchange_oauth_code(self, code: str, code_verifier: str) -> OAuthExchangeResult:
        data = self._request_json(
            "POST",
            "/auth/cli/account/oauth/token",
            payload={"code": code.strip(), "code_verifier": code_verifier.strip()},
        )
        token = str(data.get("account_token") or "").strip()
        raw_acct = data.get("account")
        if not token.startswith(_TUI_TOKEN_PREFIX) or not isinstance(raw_acct, dict):
            raise RemoteAccountError("Unexpected OAuth token response from server")
        return OAuthExchangeResult(
            account_token=token,
            account=RemoteAccountSnapshot.from_dict(raw_acct),
            newly_claimed_api_key=str(data.get("newly_claimed_api_key") or "").strip(),
            newly_claimed_label=str(data.get("newly_claimed_label") or "").strip(),
        )

    def get_me(self, account_token: str) -> RemoteAccountSnapshot:
        data = self._request_json("GET", "/auth/cli/account/me", account_token=account_token)
        raw_acct = data.get("account")
        if not isinstance(raw_acct, dict):
            raise RemoteAccountError("Invalid account response from server")
        return RemoteAccountSnapshot.from_dict(raw_acct)

    def claim_trial_key(
        self, account_token: str, *, label: str = "tui-trial"
    ) -> tuple[str, RemoteAccountSnapshot]:
        data = self._request_json(
            "POST",
            "/auth/cli/account/trial-key/claim",
            account_token=account_token,
            payload={"label": (label or "tui-trial").strip()[:120]},
        )
        api_key = str(data.get("api_key") or "").strip()
        raw_acct = data.get("account")
        if not api_key or not isinstance(raw_acct, dict):
            raise RemoteAccountError("Server did not return a claimed trial API key")
        return api_key, RemoteAccountSnapshot.from_dict(raw_acct)

    def create_key(
        self, account_token: str, *, label: str = "tui-device"
    ) -> tuple[str, AccountApiKeyItem, RemoteAccountSnapshot]:
        data = self._request_json(
            "POST",
            "/auth/cli/account/keys",
            account_token=account_token,
            payload={"label": (label or "tui-device").strip()[:120]},
        )
        api_key = str(data.get("api_key") or "").strip()
        raw_key = data.get("key")
        raw_acct = data.get("account")
        if not api_key or not isinstance(raw_key, dict) or not isinstance(raw_acct, dict):
            raise RemoteAccountError("Server did not return the created API key")
        try:
            key_id = _response_int(raw_key.get("id"), -1)
        except (AttributeError, TypeError, ValueError):
            key_id = -1
        if key_id < 0:
            raise RemoteAccountError("Remote UniDL returned an invalid API key id")
        key_item = AccountApiKeyItem(
            id=key_id,
            label=str(raw_key.get("label") or label).strip(),
            key_prefix=str(raw_key.get("key_prefix") or "").strip(),
            is_active=bool(raw_key.get("is_active", True)),
        )
        return api_key, key_item, RemoteAccountSnapshot.from_dict(raw_acct)

    def revoke_key(self, account_token: str, key_id: int) -> RemoteAccountSnapshot:
        data = self._request_json(
            "POST",
            f"/auth/cli/account/keys/{int(key_id)}/revoke",
            account_token=account_token,
        )
        raw_acct = data.get("account")
        if not isinstance(raw_acct, dict):
            raise RemoteAccountError("Invalid revoke response from server")
        return RemoteAccountSnapshot.from_dict(raw_acct)

    def redeem_invite(
        self, account_token: str, invite_code: str
    ) -> tuple[str, RemoteAccountSnapshot]:
        data = self._request_json(
            "POST",
            "/auth/cli/account/redeem",
            account_token=account_token,
            payload={"invite_code": invite_code.strip()},
        )
        raw_acct = data.get("account")
        if not isinstance(raw_acct, dict):
            raise RemoteAccountError("Invalid invite redeem response from server")
        msg = str(data.get("message") or "Invite code redeemed.").strip()
        return msg, RemoteAccountSnapshot.from_dict(raw_acct)

    def change_password(
        self,
        account_token: str,
        *,
        current_password: str,
        new_password: str,
        confirm_password: str,
    ) -> tuple[str, str, RemoteAccountSnapshot]:
        data = self._request_json(
            "POST",
            "/auth/cli/account/password",
            account_token=account_token,
            payload={
                "current_password": current_password,
                "new_password": new_password,
                "confirm_password": confirm_password,
            },
        )
        new_token = str(data.get("account_token") or "").strip()
        raw_acct = data.get("account")
        if not new_token.startswith(_TUI_TOKEN_PREFIX) or not isinstance(raw_acct, dict):
            raise RemoteAccountError("Invalid password update response from server")
        msg = str(data.get("message") or "Password updated.").strip()
        return new_token, msg, RemoteAccountSnapshot.from_dict(raw_acct)

    def mfa_setup(self, account_token: str) -> tuple[str, str]:
        data = self._request_json(
            "POST",
            "/auth/cli/account/mfa/setup",
            account_token=account_token,
        )
        secret = str(data.get("secret") or "").strip()
        uri = str(data.get("otpauth_uri") or "").strip()
        if not secret:
            raise RemoteAccountError("Server did not return a TOTP setup secret")
        return secret, uri

    def mfa_enable(
        self, account_token: str, totp_code: str
    ) -> tuple[str, str, RemoteAccountSnapshot]:
        data = self._request_json(
            "POST",
            "/auth/cli/account/mfa/enable",
            account_token=account_token,
            payload={"totp_code": totp_code.strip()},
        )
        new_token = str(data.get("account_token") or "").strip()
        raw_acct = data.get("account")
        if not new_token.startswith(_TUI_TOKEN_PREFIX) or not isinstance(raw_acct, dict):
            raise RemoteAccountError("Invalid 2FA enable response from server")
        msg = str(data.get("message") or "Two-factor authentication enabled.").strip()
        return new_token, msg, RemoteAccountSnapshot.from_dict(raw_acct)

    def mfa_disable(
        self,
        account_token: str,
        *,
        current_password: str = "",
        totp_code: str,
    ) -> tuple[str, str, RemoteAccountSnapshot]:
        data = self._request_json(
            "POST",
            "/auth/cli/account/mfa/disable",
            account_token=account_token,
            payload={
                "current_password": current_password,
                "totp_code": totp_code.strip(),
            },
        )
        new_token = str(data.get("account_token") or "").strip()
        raw_acct = data.get("account")
        if not new_token.startswith(_TUI_TOKEN_PREFIX) or not isinstance(raw_acct, dict):
            raise RemoteAccountError("Invalid 2FA disable response from server")
        msg = str(data.get("message") or "Two-factor authentication disabled.").strip()
        return new_token, msg, RemoteAccountSnapshot.from_dict(raw_acct)

    def logout(self, account_token: str, *, all_sessions: bool = False) -> None:
        try:
            self._request_json(
                "POST",
                "/auth/cli/account/logout",
                account_token=account_token,
                payload={"all_sessions": bool(all_sessions)},
            )
        except RemoteAccountError as exc:
            if all_sessions or not exc.expired:
                raise


def render_totp_qr_halfblocks(otpauth_uri: str) -> str:
    """Render an ``otpauth://`` URI as a compact half-block Unicode QR code for terminal modals."""
    if not otpauth_uri:
        return ""
    try:
        from .qr import QrPresentation

        matrix = QrPresentation(payload=otpauth_uri).matrix()
    except Exception:
        return ""
    if not matrix:
        return ""
    # Trim excess quiet zone to 2 modules so the QR fits comfortably in TUI modals.
    rows = len(matrix)
    cols = len(matrix[0])
    # Detect dark bounds
    min_r, max_r = rows, -1
    min_c, max_c = cols, -1
    for r in range(rows):
        for c in range(cols):
            if matrix[r][c]:
                min_r = min(min_r, r)
                max_r = max(max_r, r)
                min_c = min(min_c, c)
                max_c = max(max_c, c)
    if max_r < min_r:
        return ""
    pad = 1
    r0 = max(0, min_r - pad)
    r1 = min(rows, max_r + pad + 1)
    c0 = max(0, min_c - pad)
    c1 = min(cols, max_c + pad + 1)
    cropped = [row[c0:c1] for row in matrix[r0:r1]]
    lines: list[str] = []
    # Invert visually for dark terminals: dark module -> space on white background or vice versa;
    # here we emit high-contrast white quiet zone using full/half blocks (light module = █).
    for r in range(0, len(cropped), 2):
        top = cropped[r]
        bot = cropped[r + 1] if r + 1 < len(cropped) else tuple(False for _ in top)
        chars: list[str] = []
        for t_dark, b_dark in zip(top, bot, strict=False):
            t_light = not t_dark
            b_light = not b_dark
            if t_light and b_light:
                chars.append("█")
            elif t_light and not b_light:
                chars.append("▀")
            elif not t_light and b_light:
                chars.append("▄")
            else:
                chars.append(" ")
        lines.append("".join(chars))
    return "\n".join(lines)
