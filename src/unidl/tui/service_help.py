"""Read-only help bundled with the current service."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Label, Markdown

from ..core.i18n import tr
from .chrome import CloseMark
from .logline import safe_terminal_text

_MAX_README_BYTES = 128 * 1024
_REMOTE_HELP_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_REMOTE_HELP_LOCK = threading.Lock()
_REMOTE_HELP_TTL_SECONDS = 300.0
_REMOTE_HELP_MISS_TTL_SECONDS = 60.0


def _remote_help_key(service: object) -> tuple[str, str] | None:
    server = getattr(service, "REMOTE_SERVER_SPEC", None)
    sid = str(getattr(service, "REMOTE_SERVICE_ID", "") or getattr(service, "ID", "") or "").strip().lower()
    endpoint = str(getattr(server, "endpoint", "") or getattr(service, "REMOTE_ENDPOINT", "") or "").strip().rstrip("/")
    if not sid or not endpoint:
        return None
    return endpoint, sid


def cached_remote_service_help(service: object) -> str | None:
    """Return cached remote README Markdown if fresh, else ``None``."""
    key = _remote_help_key(service)
    if key is None:
        return None
    with _REMOTE_HELP_LOCK:
        entry = _REMOTE_HELP_CACHE.get(key)
        if entry is None:
            return None
        expires_at, markdown = entry
        if expires_at <= time.monotonic():
            _REMOTE_HELP_CACHE.pop(key, None)
            return None
        return markdown


def fetch_remote_service_help(service: object, *, ttl_seconds: float = _REMOTE_HELP_TTL_SECONDS) -> str:
    """Fetch and cache the server-bundled README Markdown for a remote service."""
    key = _remote_help_key(service)
    server = getattr(service, "REMOTE_SERVER_SPEC", None)
    if key is None or server is None:
        return ""
    cached = cached_remote_service_help(service)
    if cached is not None:
        return cached
    from ..core.remote_service import fetch_service_help

    markdown = fetch_service_help(server, key[1])
    ttl = ttl_seconds if markdown else _REMOTE_HELP_MISS_TTL_SECONDS
    with _REMOTE_HELP_LOCK:
        _REMOTE_HELP_CACHE[key] = (time.monotonic() + ttl, markdown)
    return markdown


def remote_service_help(service: object, readme_markdown: str = "") -> str | None:
    """Build a read-only Markdown overview for a URSP v1 remote service proxy."""
    if not getattr(service, "IS_REMOTE", False):
        return None
    name = str(getattr(service, "NAME", "") or "Remote Service")
    source = str(getattr(service, "REMOTE_SOURCE_NAME", "") or "Remote UniDL")
    endpoint = str(getattr(service, "REMOTE_ENDPOINT", "") or "")
    version = str(getattr(service, "REMOTE_VERSION", "") or "1.0.0")
    auth_mode = str(getattr(service, "REMOTE_AUTH_MODE", "") or "none")
    hosts = list(getattr(service, "REMOTE_ALLOWED_HOSTS", ()) or ())
    perms = list(getattr(service, "REMOTE_PERMISSIONS", ()) or ())
    desc_obj = getattr(service, "REMOTE_DESCRIPTOR", None)
    description = str(getattr(desc_obj, "description", "") or "").strip()
    hooks = list(getattr(desc_obj, "hooks", ()) or ())
    meta_lines = [
        f"- **Source**: {source}",
        f"- **Endpoint**: `{endpoint}`",
        f"- **Version**: `{version}`",
        f"- **Authentication**: `{auth_mode}`",
        f"- **Declared Allowed Hosts**: {', '.join(f'`{h}`' for h in hosts) or '*(none)*'}",
        f"- **Declared Permissions**: {', '.join(f'`{p}`' for p in perms) or '*(none)*'}",
    ]
    if hooks:
        meta_lines.append(f"- **Supported Hooks**: {', '.join(f'`{h}`' for h in hooks)}")
    meta_lines.extend(
        [
            "",
            "> All provider network requests (login, catalog, manifest, license, and media download)",
            "> run through your local network, proxy/VPN, and selected CDM (local or remote).",
        ]
    )
    readme = str(readme_markdown or "").strip()
    if readme:
        parts = [readme] if readme.lstrip().startswith("# ") else [f"# {name} (Remote)", "", readme]
        parts.extend(["", "---", "", "## Remote Connection", "", *meta_lines])
        return safe_terminal_text("\n".join(parts))
    lines = [
        f"# {name} (Remote)",
        "",
        description or "Cloud-brain remote service executing all provider HTTP locally via URSP v1.",
        "",
        *meta_lines,
    ]
    return safe_terminal_text("\n".join(lines))


def service_readme(service: object) -> Path | None:
    """Resolve the loaded package, not a folder guessed from the service ID."""
    parts = type(service).__module__.split(".")
    if len(parts) < 3 or parts[:2] != ["unidl", "services"]:
        return None
    package = sys.modules.get(".".join(parts[:3]))
    root = getattr(package, "__unidl_service_root__", None)
    if root is None:
        origin = getattr(package, "__file__", None)
        if not origin or not hasattr(package, "__path__"):
            return None
        root = Path(origin).parent
    try:
        path = Path(root) / "README.md"
        return path if not path.is_symlink() and path.is_file() else None
    except OSError:
        return None


def read_service_help(path: Path) -> str:
    with path.open("rb") as file:
        data = file.read(_MAX_README_BYTES + 1)
    if len(data) > _MAX_README_BYTES:
        raise ValueError("README exceeds the service help size limit")
    return safe_terminal_text(data.decode("utf-8-sig"))


class ServiceHelpScreen(ModalScreen[None]):
    """A scrollable local Markdown document. Links do not navigate or load files."""

    BINDINGS = [
        Binding("escape", "close", show=False, priority=True),
        Binding("ctrl+b", "close", show=False, priority=True),
    ]

    def __init__(self, service_name: str, document: str) -> None:
        super().__init__()
        self.service_name = service_name
        self.document = document

    def compose(self) -> ComposeResult:
        with Vertical(id="service-help-card"):
            with Horizontal(classes="modal-head"):
                yield Label(self._title(), id="service-help-title", markup=False)
                yield CloseMark(id="service-help-close")
            with VerticalScroll(id="service-help-scroll"):
                yield Markdown(self.document, open_links=False, id="service-help-document")

    def _title(self) -> str:
        return tr("service.help.title", service=self.service_name)

    def on_mount(self) -> None:
        self.query_one("#service-help-scroll", VerticalScroll).focus()

    def set_document(self, document: str) -> None:
        self.document = document
        if self.is_mounted:
            self.query_one("#service-help-document", Markdown).update(document)

    def action_close(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_close()
        return True

    def relocalize(self) -> None:
        self.query_one("#service-help-title", Label).update(self._title())
