"""High-confidence quick-fix action suggestions for TUI error cards."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ErrorQuickAction:
    """One clickable recovery action offered below an error card."""

    kind: str  # firefox_cookies | service_settings | install_tools | proxy_manager | pick_cdm | disk_cleanup
    label_key: str
    default_label: str


def suggest_error_actions(
    headline: str,
    detail: str = "",
    hint: str = "",
    *,
    has_service: bool = False,
) -> list[ErrorQuickAction]:
    """Return up to two high-confidence recovery actions matching an error message."""
    blob = f"{headline}\n{detail}\n{hint}".casefold()
    actions: list[ErrorQuickAction] = []
    seen: set[str] = set()

    def add(kind: str, label_key: str, default_label: str) -> None:
        if kind not in seen and len(actions) < 2:
            seen.add(kind)
            actions.append(ErrorQuickAction(kind=kind, label_key=label_key, default_label=default_label))

    # 1. Disk space errors
    if any(tok in blob for tok in ("no space left", "enospc", "disk full", "low disk space")):
        add("disk_cleanup", "error_fix.disk_cleanup", "Disk & cache cleanup")

    # 2. Missing external helper binary
    if any(
        tok in blob
        for tok in ("ffmpeg", "ffprobe", "mkvmerge", "mp4box", "dovi_tool", "aria2c", "shaka-packager")
    ) and any(tok in blob for tok in ("not found", "missing", "not installed", "unavailable", "no such file")):
        add("install_tools", "error_fix.install_tools", "Install tools")

    # 3. CDM / DRM device missing or mismatched
    if any(
        tok in blob
        for tok in (
            "no cdm",
            "cdm device",
            "widevine device",
            "playready device",
            "monalisa device",
            "select a cdm",
            "missing cdm",
            ".wvd",
            ".prd",
        )
    ):
        add("pick_cdm", "error_fix.pick_cdm", "Choose CDM")

    # 4. Proxy / VPN / geo-block errors
    if any(
        tok in blob
        for tok in (
            "proxy",
            "geo check",
            "geo-blocked",
            "geoblock",
            "not available in your",
            "region",
            "gluetun",
            "protonvpn",
            "420",
        )
    ):
        add("proxy_manager", "error_fix.proxy_manager", "Proxy & IP check")

    # 5. Auth / session / cookie expiry
    if any(
        tok in blob
        for tok in (
            "needs_auth",
            "sign in",
            "not signed in",
            "login required",
            "session expired",
            "cookie",
            "unauthorized",
            "401",
            "403 forbidden",
        )
    ):
        if has_service:
            add("firefox_cookies", "error_fix.firefox_cookies", "Extract Firefox cookies")
            add("service_settings", "error_fix.service_settings", "Service settings")

    return actions


__all__ = ["ErrorQuickAction", "suggest_error_actions"]
