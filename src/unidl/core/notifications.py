"""Remote push notifications for downloads and scheduled jobs.

Supports five zero-dependency channels over HTTPS (or loopback HTTP for local
self-hosted endpoints/tests): Telegram Bot, Discord Webhook, Bark, ntfy, and
Generic JSON Webhook.  Credentials are stored inside ``settings.json`` (0600)
under the ``notifications`` dictionary and all diagnostics/errors are redacted.
"""

from __future__ import annotations

import atexit
import logging
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import requests

from .redact import redact

_LOG = logging.getLogger(__name__)
DEFAULT_NOTIFY_TIMEOUT = 10.0

CHANNEL_IDS = ("telegram", "discord", "bark", "ntfy", "webhook")
EVENT_KEYS = ("done", "failed", "needs_auth", "waiting_release")

DEFAULT_EVENTS: dict[str, bool] = {
    "done": True,
    "failed": True,
    "needs_auth": True,
    "waiting_release": False,
}

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True, slots=True)
class NotificationEvent:
    """Structured event emitted when a download or scheduled job settles."""

    kind: str  # done | failed | needs_auth | waiting_release | test
    title: str
    message: str
    service: str = ""
    status: str = ""
    details: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NotificationResult:
    """Delivery outcome for one configured channel."""

    channel: str
    ok: bool
    detail: str = ""


def default_notifications_config() -> dict[str, Any]:
    return {
        "events": dict(DEFAULT_EVENTS),
        "channels": {
            "telegram": {"enabled": False, "bot_token": "", "chat_id": ""},
            "discord": {"enabled": False, "webhook_url": ""},
            "bark": {"enabled": False, "server_url": "https://api.day.app", "device_key": "", "group": "UniDL"},
            "ntfy": {"enabled": False, "topic_url": "", "token": ""},
            "webhook": {"enabled": False, "url": "", "auth_header": ""},
        },
    }


def normalize_notifications_config(raw: Any) -> dict[str, Any]:
    base = default_notifications_config()
    if not isinstance(raw, Mapping):
        return base
    raw_events = raw.get("events")
    if isinstance(raw_events, Mapping):
        for key in EVENT_KEYS:
            if key in raw_events:
                base["events"][key] = bool(raw_events[key])
    raw_channels = raw.get("channels")
    if isinstance(raw_channels, Mapping):
        for cid in CHANNEL_IDS:
            entry = raw_channels.get(cid)
            if not isinstance(entry, Mapping):
                continue
            target = base["channels"][cid]
            for field_name in list(target):
                if field_name not in entry:
                    continue
                if field_name == "enabled":
                    target[field_name] = bool(entry[field_name])
                else:
                    target[field_name] = str(entry[field_name] or "").strip()
    return base


def load_notifications_config(store: Any) -> dict[str, Any]:
    """Read the normalized notifications config from a SettingsStore, Settings, or mapping."""
    if store is None:
        return default_notifications_config()
    if isinstance(store, Mapping):
        raw = store.get("notifications", store) if "notifications" in store else store
        return normalize_notifications_config(raw)
    inner_store = getattr(store, "store", None)
    target = inner_store if inner_store is not None else store
    values_for = getattr(target, "values_for", None)
    if callable(values_for):
        from .settings import GLOBAL_SCOPE

        return normalize_notifications_config(values_for(GLOBAL_SCOPE).get("notifications"))
    return default_notifications_config()


def save_notifications_config(store: Any, cfg: Mapping[str, Any]) -> dict[str, Any]:
    normalized = normalize_notifications_config(cfg)
    if store is None:
        return normalized
    inner_store = getattr(store, "store", None)
    target = inner_store if inner_store is not None else store
    put = getattr(target, "put", None)
    save = getattr(target, "save", None)
    if callable(put):
        from .settings import GLOBAL_SCOPE

        put(GLOBAL_SCOPE, "notifications", normalized)
        if callable(save):
            save()
    return normalized


def channel_configured(channel_id: str, entry: Mapping[str, Any]) -> bool:
    if channel_id == "telegram":
        return bool(entry.get("bot_token") and entry.get("chat_id"))
    if channel_id == "discord":
        return bool(entry.get("webhook_url"))
    if channel_id == "bark":
        return bool(entry.get("server_url") and entry.get("device_key"))
    if channel_id == "ntfy":
        return bool(entry.get("topic_url"))
    if channel_id == "webhook":
        return bool(entry.get("url"))
    return False


def active_channels(cfg: Mapping[str, Any]) -> list[str]:
    norm = normalize_notifications_config(cfg)
    return [
        cid
        for cid in CHANNEL_IDS
        if norm["channels"][cid].get("enabled") and channel_configured(cid, norm["channels"][cid])
    ]


def validate_notification_url(url: str) -> str:
    text = str(url or "").strip()
    if not text:
        raise ValueError("Notification URL is empty.")
    if any(ch in text for ch in ("\r", "\n", "\x00")):
        raise ValueError("Notification URL contains control characters.")
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https" and host:
        return text
    if scheme == "http" and host in _LOOPBACK_HOSTS:
        return text
    raise ValueError(f"Notification URL must use HTTPS (or loopback HTTP): {parsed.scheme or 'invalid'}")


def _scrub_channel_error(detail: str, secrets: tuple[str, ...]) -> str:
    cleaned = redact(str(detail or ""))
    tokens: list[str] = []
    for secret in secrets:
        text = str(secret or "").strip()
        if not text:
            continue
        if len(text) >= 4:
            tokens.append(text)
        if text.lower().startswith(("http://", "https://")):
            parsed = urlsplit(text)
            if parsed.password and len(parsed.password) >= 4:
                tokens.append(parsed.password)
            if parsed.username and len(parsed.username) >= 4:
                tokens.append(parsed.username)
            if parsed.path and parsed.path != "/" and len(parsed.path) >= 4:
                if parsed.query:
                    tokens.append(f"{parsed.path}?{parsed.query}")
                tokens.append(parsed.path)
                for seg in parsed.path.split("/"):
                    if len(seg) >= 6 and seg.lower() not in {"webhooks", "webhook", "notify", "notification"}:
                        tokens.append(seg)
    # Strip longest tokens first and use case-insensitive matching for URLs/hosts.
    for token in sorted(set(tokens), key=len, reverse=True):
        cleaned = re.sub(re.escape(token), "<redacted>", cleaned, flags=re.IGNORECASE)
    return cleaned


def _check_no_redirect(channel_id: str, resp: requests.Response) -> NotificationResult | None:
    if 300 <= int(getattr(resp, "status_code", 0) or 0) < 400:
        return NotificationResult(channel_id, False, f"HTTP {resp.status_code} redirect refused.")
    return None


def _send_telegram(entry: Mapping[str, Any], event: NotificationEvent, *, timeout: float) -> NotificationResult:
    token = str(entry.get("bot_token") or "").strip()
    chat_id = str(entry.get("chat_id") or "").strip()
    if not token or not chat_id:
        return NotificationResult("telegram", False, "Telegram bot token or chat ID missing.")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    lines = [event.title]
    if event.message:
        lines.append(event.message)
    for k, v in event.details.items():
        if v:
            lines.append(f"{k}: {v}")
    try:
        resp = requests.post(
            url,
            json={"chat_id": chat_id, "text": "\n".join(lines), "disable_web_page_preview": True},
            timeout=timeout,
            allow_redirects=False,
        )
        redir = _check_no_redirect("telegram", resp)
        if redir is not None:
            return redir
        resp.raise_for_status()
        return NotificationResult("telegram", True, "sent")
    except Exception as exc:
        return NotificationResult("telegram", False, _scrub_channel_error(str(exc), (token,)))


def _send_discord(entry: Mapping[str, Any], event: NotificationEvent, *, timeout: float) -> NotificationResult:
    raw_url = str(entry.get("webhook_url") or "").strip()
    try:
        url = validate_notification_url(raw_url)
    except ValueError as exc:
        return NotificationResult("discord", False, str(exc))
    color = {
        "done": 0x2ECC71,
        "failed": 0xE74C3C,
        "needs_auth": 0xF39C12,
        "waiting_release": 0x3498DB,
        "test": 0x9B59B6,
    }.get(event.kind, 0x7289DA)
    fields = [{"name": k, "value": v, "inline": True} for k, v in event.details.items() if v]
    embed: dict[str, Any] = {
        "title": event.title[:256],
        "description": event.message[:2000],
        "color": color,
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if fields:
        embed["fields"] = fields[:10]
    try:
        resp = requests.post(url, json={"embeds": [embed]}, timeout=timeout, allow_redirects=False)
        redir = _check_no_redirect("discord", resp)
        if redir is not None:
            return redir
        resp.raise_for_status()
        return NotificationResult("discord", True, "sent")
    except Exception as exc:
        return NotificationResult("discord", False, _scrub_channel_error(str(exc), (raw_url,)))


def _send_bark(entry: Mapping[str, Any], event: NotificationEvent, *, timeout: float) -> NotificationResult:
    server = str(entry.get("server_url") or "https://api.day.app").strip().rstrip("/")
    device_key = str(entry.get("device_key") or "").strip()
    group = str(entry.get("group") or "UniDL").strip() or "UniDL"
    if not device_key:
        return NotificationResult("bark", False, "Bark device key is missing.")
    try:
        url = validate_notification_url(f"{server}/push")
    except ValueError as exc:
        return NotificationResult("bark", False, str(exc))
    body_lines = [event.message] + [f"{k}: {v}" for k, v in event.details.items() if v]
    payload = {
        "title": event.title,
        "body": "\n".join(line for line in body_lines if line),
        "device_key": device_key,
        "group": group,
    }
    try:
        resp = requests.post(url, json=payload, timeout=timeout, allow_redirects=False)
        redir = _check_no_redirect("bark", resp)
        if redir is not None:
            return redir
        resp.raise_for_status()
        return NotificationResult("bark", True, "sent")
    except Exception as exc:
        return NotificationResult("bark", False, _scrub_channel_error(str(exc), (device_key,)))


def _send_ntfy(entry: Mapping[str, Any], event: NotificationEvent, *, timeout: float) -> NotificationResult:
    raw_url = str(entry.get("topic_url") or "").strip()
    token = str(entry.get("token") or "").strip()
    try:
        url = validate_notification_url(raw_url)
    except ValueError as exc:
        return NotificationResult("ntfy", False, str(exc))
    tag = {
        "done": "white_check_mark",
        "failed": "x",
        "needs_auth": "warning",
        "waiting_release": "hourglass",
        "test": "bell",
    }.get(event.kind, "loudspeaker")
    headers = {
        "Title": event.title.encode("latin-1", "replace").decode("latin-1"),
        "Tags": tag,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body_lines = [event.message] + [f"{k}: {v}" for k, v in event.details.items() if v]
    try:
        resp = requests.post(
            url,
            data="\n".join(line for line in body_lines if line).encode("utf-8"),
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
        redir = _check_no_redirect("ntfy", resp)
        if redir is not None:
            return redir
        resp.raise_for_status()
        return NotificationResult("ntfy", True, "sent")
    except Exception as exc:
        return NotificationResult("ntfy", False, _scrub_channel_error(str(exc), (token, raw_url)))


def _send_webhook(entry: Mapping[str, Any], event: NotificationEvent, *, timeout: float) -> NotificationResult:
    raw_url = str(entry.get("url") or "").strip()
    auth_header = str(entry.get("auth_header") or "").strip()
    try:
        url = validate_notification_url(raw_url)
    except ValueError as exc:
        return NotificationResult("webhook", False, str(exc))
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if auth_header:
        headers["Authorization"] = auth_header
    payload = {
        "event": event.kind,
        "title": event.title,
        "message": event.message,
        "service": event.service,
        "status": event.status or event.kind,
        "details": dict(event.details),
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=timeout, allow_redirects=False)
        redir = _check_no_redirect("webhook", resp)
        if redir is not None:
            return redir
        resp.raise_for_status()
        return NotificationResult("webhook", True, "sent")
    except Exception as exc:
        return NotificationResult("webhook", False, _scrub_channel_error(str(exc), (auth_header, raw_url)))


_SENDERS = {
    "telegram": _send_telegram,
    "discord": _send_discord,
    "bark": _send_bark,
    "ntfy": _send_ntfy,
    "webhook": _send_webhook,
}


def dispatch_notification_sync(
    cfg: Mapping[str, Any],
    event: NotificationEvent,
    *,
    channel_id: str | None = None,
    timeout: float = DEFAULT_NOTIFY_TIMEOUT,
) -> list[NotificationResult]:
    """Synchronously deliver ``event`` to matching enabled channels (or one explicit channel)."""
    norm = normalize_notifications_config(cfg)
    if event.kind != "test":
        if not norm["events"].get(event.kind, False):
            return []
    targets = [channel_id] if channel_id in CHANNEL_IDS else active_channels(norm)
    results: list[NotificationResult] = []
    for cid in targets:
        sender = _SENDERS.get(cid)
        if sender is None:
            continue
        res = sender(norm["channels"][cid], event, timeout=timeout)
        if not res.ok:
            _LOG.warning("Notification channel %s failed: %s", cid, res.detail)
        results.append(res)
    return results


_PENDING_LOCK = threading.Lock()
_PENDING_THREADS: set[threading.Thread] = set()


def flush_pending_notifications(timeout: float = 4.0) -> None:
    """Wait briefly for in-flight background notification threads on process exit."""
    deadline = time.monotonic() + max(0.1, float(timeout))
    with _PENDING_LOCK:
        pending = list(_PENDING_THREADS)
    for thread in pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if thread.is_alive():
            thread.join(timeout=remaining)


atexit.register(flush_pending_notifications)


def send_notification(
    store_or_cfg: Any,
    event: NotificationEvent,
    *,
    async_dispatch: bool = True,
    timeout: float = DEFAULT_NOTIFY_TIMEOUT,
) -> list[NotificationResult]:
    """Dispatch ``event`` using settings from ``store_or_cfg`` (non-blocking by default)."""
    cfg = load_notifications_config(store_or_cfg)
    if event.kind != "test" and not cfg["events"].get(event.kind, False):
        return []
    if not active_channels(cfg):
        return []
    if not async_dispatch:
        return dispatch_notification_sync(cfg, event, timeout=timeout)

    def _run() -> None:
        current = threading.current_thread()
        try:
            dispatch_notification_sync(cfg, event, timeout=timeout)
        finally:
            with _PENDING_LOCK:
                _PENDING_THREADS.discard(current)

    thread = threading.Thread(
        target=_run,
        name=f"unidl-notify-{event.kind}",
        daemon=True,
    )
    with _PENDING_LOCK:
        _PENDING_THREADS.add(thread)
    thread.start()
    return []


def send_test_notification(
    store_or_cfg: Any,
    *,
    channel_id: str | None = None,
    timeout: float = DEFAULT_NOTIFY_TIMEOUT,
) -> list[NotificationResult]:
    cfg = load_notifications_config(store_or_cfg)
    event = NotificationEvent(
        kind="test",
        title="UniDL Test Notification",
        message="Remote notifications are configured and working.",
        status="ok",
    )
    return dispatch_notification_sync(cfg, event, channel_id=channel_id, timeout=timeout)


__all__ = [
    "CHANNEL_IDS",
    "DEFAULT_EVENTS",
    "DEFAULT_NOTIFY_TIMEOUT",
    "EVENT_KEYS",
    "NotificationEvent",
    "NotificationResult",
    "active_channels",
    "channel_configured",
    "default_notifications_config",
    "dispatch_notification_sync",
    "load_notifications_config",
    "normalize_notifications_config",
    "save_notifications_config",
    "send_notification",
    "send_test_notification",
    "validate_notification_url",
]
