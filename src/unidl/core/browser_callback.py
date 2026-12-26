"""Cross-platform TUI browser OAuth/callback auto-capture standard.

Provides one reusable contract (:class:`BrowserCallbackSpec`) and passive capture
engine (:class:`BrowserCallbackWatcher`) shared by all local and remote URSP
services that sign in via an external browser redirect URL.

Detection layers (all strictly read-only, zero third-party dependencies):
1. Live active browser tab URLs — captures both ``?query`` and ``#fragment``
   callbacks (``id_token``, ``access_token``, ``code``) on macOS (AppleScript
   against *already-running* browsers only) and Windows (hidden persistent UI
   Automation helper for Chrome/Edge/Brave/Firefox/Vivaldi/Opera/Arc).
2. Cross-platform browser history SQLite + Firefox live session recovery
   (``recovery.jsonlz4`` via a tiny pure-Python ``mozLz40`` decoder) across
   Windows, macOS, and Linux (native, Snap, Flatpak) using lock-free WAL
   snapshots.
3. Passive clipboard change watch — detects a newly copied matching callback
   URL on Windows, macOS, and Linux (Wayland/X11) while ignoring pre-existing
   clipboard contents.

Security guarantees:
- Only URLs strictly matching an allowlisted ``redirect_uris`` entry (exact
  scheme, host, and normalized path), optional constant-time ``state``, and
  required parameter names are accepted.
- Callback URLs, OAuth tokens, and non-matching clipboard contents are never
  logged or stored in reprs.
- Closed browsers are never launched; automation/privacy denials fail silently
  per browser and leave manual paste immediately usable in the same TUI card.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import platform
import queue
import secrets
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .browser_cookies import _open_snapshot_sqlite, _snapshot_sqlite, discover_firefox_profiles
from .scheme_callback import (
    SchemeCallbackCapture,
    SchemeCaptureUnavailable,
    custom_scheme_redirect_uris,
    default_scheme_cache_dir,
)

DEFAULT_CAPTURE_TIMEOUT = 600.0
_MAX_URL_LENGTH = 16_384
_MAX_MOZLZ4_BYTES = 32 * 1024 * 1024
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789+.-")
_AMBIGUOUS_SINGLE_PARAMS = frozenset({"state", "code", "id_token", "access_token", "error"})


def _valid_scheme(scheme: str) -> bool:
    clean = str(scheme or "").strip().lower()
    return bool(clean) and clean[0].isalpha() and all(ch in _SCHEME_CHARS for ch in clean)


def _valid_http_url(value: str) -> str:
    clean = str(value or "").strip()
    if not clean or len(clean) > 4096 or any(ch.isspace() or ord(ch) < 32 for ch in clean):
        return ""
    try:
        parsed = urlsplit(clean)
        _ = parsed.port
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    return clean


def _valid_redirect_uri(value: str) -> str:
    clean = str(value or "").strip()
    if not clean or len(clean) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in clean):
        return ""
    try:
        parsed = urlsplit(clean)
    except ValueError:
        return ""
    if not _valid_scheme(parsed.scheme):
        return ""
    if not parsed.netloc and not parsed.path:
        return ""
    return clean


def _normalized_target(uri: str) -> tuple[str, str, str]:
    parsed = urlsplit(uri)
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") or "/"
    return scheme, netloc, path


def is_desktop_session() -> bool:
    """Return True when the current process appears to be in a local GUI desktop session."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT") or os.environ.get("SSH_TTY"):
        return False
    if sys.platform in {"darwin", "win32"}:
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


@dataclass(frozen=True)
class BrowserCallbackSpec:
    """Service-neutral contract describing an expected browser login callback."""

    authorize_url: str = ""
    redirect_uris: tuple[str, ...] = ()
    state: str = field(default="", repr=False)
    required_params: tuple[str, ...] = ("code", "id_token", "access_token")
    auto_open: bool = True
    watch_browsers: bool = True
    watch_clipboard: bool = True
    timeout: float = DEFAULT_CAPTURE_TIMEOUT
    extra_poll: Callable[[], str | None] | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any] | None) -> BrowserCallbackSpec | None:
        """Parse and validate a URSP ``callback_capture`` dictionary."""
        if not isinstance(doc, Mapping):
            return None
        raw_redirects: list[str] = []
        if isinstance(doc.get("redirect_uris"), (list, tuple)):
            raw_redirects.extend(str(item or "") for item in doc["redirect_uris"][:16])
        if doc.get("redirect_uri"):
            raw_redirects.append(str(doc["redirect_uri"]))
        redirects = tuple(
            dict.fromkeys(
                cleaned for item in raw_redirects if (cleaned := _valid_redirect_uri(item))
            )
        )
        if not redirects:
            return None

        auth_url = _valid_http_url(str(doc.get("authorize_url") or ""))
        raw_state = str(doc.get("state") or "").strip()
        if len(raw_state) > 512 or any(ord(ch) < 32 or ch.isspace() for ch in raw_state):
            raw_state = ""

        req_raw = doc.get("required_params")
        if isinstance(req_raw, (list, tuple)):
            required = tuple(
                dict.fromkeys(
                    str(item).strip()
                    for item in req_raw[:16]
                    if str(item or "").strip() and len(str(item).strip()) <= 64
                )
            )
        else:
            required = ("code", "id_token", "access_token")

        raw_timeout = doc.get("timeout_seconds", doc.get("timeout", DEFAULT_CAPTURE_TIMEOUT))
        try:
            timeout = max(10.0, min(1800.0, float(raw_timeout)))
        except (TypeError, ValueError):
            timeout = DEFAULT_CAPTURE_TIMEOUT

        return cls(
            authorize_url=auth_url,
            redirect_uris=redirects,
            state=raw_state,
            required_params=required,
            auto_open=bool(doc.get("auto_open", True)),
            watch_browsers=bool(doc.get("watch_browsers", True)),
            watch_clipboard=bool(doc.get("watch_clipboard", True)),
            timeout=timeout,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize into the URSP ``callback_capture`` wire representation."""
        out: dict[str, Any] = {
            "redirect_uris": list(self.redirect_uris),
            "required_params": list(self.required_params),
            "auto_open": bool(self.auto_open),
            "watch_browsers": bool(self.watch_browsers),
            "watch_clipboard": bool(self.watch_clipboard),
            "timeout_seconds": float(self.timeout),
        }
        if self.authorize_url:
            out["authorize_url"] = self.authorize_url
        if self.state:
            out["state"] = self.state
        return out


@dataclass(frozen=True)
class BrowserCallbackMatch:
    """A validated browser callback URL captured passively."""

    url: str = field(repr=False)
    source: str


def _parse_and_validate_candidate(
    candidate: str,
    targets: set[tuple[str, str, str]],
    spec: BrowserCallbackSpec,
) -> str | None:
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    if _normalized_target(candidate) not in targets:
        return None

    query = parse_qs(parsed.query, keep_blank_values=False)
    fragment = parse_qs(parsed.fragment, keep_blank_values=False)
    combined: dict[str, list[str]] = {}
    for key in query.keys() | fragment.keys():
        combined[key] = list(query.get(key, ())) + list(fragment.get(key, ()))

    for key in _AMBIGUOUS_SINGLE_PARAMS:
        vals = combined.get(key, ())
        if len(vals) > 1 and len(set(vals)) > 1:
            return None

    if spec.state:
        state_vals = combined.get("state", ())
        if not state_vals:
            return None
        if not secrets.compare_digest(state_vals[0].encode("utf-8"), spec.state.encode("utf-8")):
            return None

    if spec.required_params:
        if not any(
            combined.get(param) and str(combined[param][0]).strip()
            for param in spec.required_params
        ):
            return None

    return candidate


def matches_callback_url(candidate: str, spec: BrowserCallbackSpec) -> str | None:
    """Return the normalized callback URL if ``candidate`` strictly matches ``spec``."""
    raw = str(candidate or "").strip()
    if not raw or len(raw) > _MAX_URL_LENGTH:
        return None
    if any(ch in raw for ch in ("\r", "\n", "\0")) or any(ch.isspace() for ch in raw):
        return None
    if not spec.redirect_uris:
        return None

    targets = {_normalized_target(uri) for uri in spec.redirect_uris}
    lowered = raw.lower()
    if "://" in raw or any(lowered.startswith(f"{scheme}:") for scheme, _, _ in targets):
        return _parse_and_validate_candidate(raw, targets, spec)

    # Windows Chromium/Edge UIA address bar frequently hides the leading ``https://``.
    if any(scheme == "https" for scheme, _, _ in targets):
        return _parse_and_validate_candidate(f"https://{raw}", targets, spec)
    return None


def decompress_mozlz4(data: bytes, *, max_output: int = _MAX_MOZLZ4_BYTES) -> bytes:
    """Decompress Mozilla's ``mozLz40\\0`` sessionstore format in pure Python."""
    if len(data) < 12 or data[:8] != b"mozLz40\x00":
        raise ValueError("Invalid mozLz40 header")
    expected_size = struct.unpack_from("<I", data, 8)[0]
    if expected_size > max_output:
        raise ValueError("mozLz40 payload exceeds safety limit")
    src = memoryview(data)[12:]
    src_len = len(src)
    out = bytearray()
    pos = 0
    while pos < src_len:
        token = src[pos]
        pos += 1
        lit_len = token >> 4
        if lit_len == 15:
            while pos < src_len:
                extra = src[pos]
                pos += 1
                lit_len += extra
                if extra != 255:
                    break
        if pos + lit_len > src_len or len(out) + lit_len > expected_size:
            raise ValueError("Truncated mozLz40 literal block")
        if lit_len:
            out.extend(src[pos : pos + lit_len])
            pos += lit_len
        if pos >= src_len:
            break
        if pos + 2 > src_len:
            raise ValueError("Truncated mozLz40 match offset")
        offset = src[pos] | (src[pos + 1] << 8)
        pos += 2
        if offset == 0 or offset > len(out):
            raise ValueError("Invalid mozLz40 match offset")
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while pos < src_len:
                extra = src[pos]
                pos += 1
                match_len += extra
                if extra != 255:
                    break
        if len(out) + match_len > expected_size:
            raise ValueError("mozLz40 match exceeds declared uncompressed length")
        if offset >= match_len:
            start = len(out) - offset
            out.extend(out[start : start + match_len])
        else:
            for _ in range(match_len):
                out.append(out[-offset])
    if len(out) != expected_size:
        raise ValueError("mozLz40 uncompressed size mismatch")
    return bytes(out)


def extract_firefox_session_urls(session_file: Path) -> list[str]:
    """Read active tab URLs (including ``#fragment``) from Firefox ``recovery.jsonlz4``."""
    try:
        raw = session_file.read_bytes()
    except OSError:
        return []
    try:
        payload = decompress_mozlz4(raw)
        doc = json.loads(payload.decode("utf-8", errors="replace"))
    except (ValueError, json.JSONDecodeError):
        return []
    if not isinstance(doc, dict):
        return []
    urls: list[str] = []
    for win in doc.get("windows") or ():
        if not isinstance(win, dict):
            continue
        for tab in win.get("tabs") or ():
            if not isinstance(tab, dict):
                continue
            entries = tab.get("entries")
            if not isinstance(entries, list) or not entries:
                continue
            raw_idx = tab.get("index")
            try:
                idx = max(0, min(len(entries) - 1, int(raw_idx) - 1)) if raw_idx else len(entries) - 1
            except (TypeError, ValueError):
                idx = len(entries) - 1
            entry = entries[idx]
            if isinstance(entry, dict) and isinstance(entry.get("url"), str) and entry["url"]:
                urls.append(entry["url"])
    return list(dict.fromkeys(urls))


@dataclass(frozen=True)
class HistorySources:
    """Discovered local browser history and session files across Windows/macOS/Linux."""

    chromium: tuple[tuple[str, Path], ...] = ()
    safari: tuple[tuple[str, Path], ...] = ()
    firefox: tuple[tuple[str, Path], ...] = ()
    firefox_sessions: tuple[tuple[str, Path], ...] = ()

    @classmethod
    def discover(cls, *, system_name: str | None = None) -> HistorySources:
        system = (system_name or platform.system()).strip().lower()
        home = Path.home()
        chromium_specs: list[tuple[str, str]] = []
        safari_paths: list[tuple[str, Path]] = []

        if system == "darwin":
            app_support = home / "Library" / "Application Support"
            chromium_specs.extend(
                [
                    ("Chrome", str(app_support / "Google" / "Chrome" / "*" / "History")),
                    ("Chrome Beta", str(app_support / "Google" / "Chrome Beta" / "*" / "History")),
                    ("Chrome Canary", str(app_support / "Google" / "Chrome Canary" / "*" / "History")),
                    ("Chromium", str(app_support / "Chromium" / "*" / "History")),
                    ("Edge", str(app_support / "Microsoft Edge" / "*" / "History")),
                    ("Brave", str(app_support / "BraveSoftware" / "Brave-Browser" / "*" / "History")),
                    ("Arc", str(app_support / "Arc" / "User Data" / "*" / "History")),
                    ("Vivaldi", str(app_support / "Vivaldi" / "*" / "History")),
                    ("Opera", str(app_support / "com.operasoftware.Opera" / "History")),
                    ("Opera", str(app_support / "com.operasoftware.Opera" / "*" / "History")),
                    ("Opera GX", str(app_support / "com.operasoftware.OperaGX" / "History")),
                    ("Opera GX", str(app_support / "com.operasoftware.OperaGX" / "*" / "History")),
                ]
            )
            safari_db = home / "Library" / "Safari" / "History.db"
            if safari_db.is_file():
                safari_paths.append(("Safari", safari_db))
        elif system == "windows":
            local_app = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
            roaming_app = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
            chromium_specs.extend(
                [
                    ("Chrome", str(local_app / "Google" / "Chrome" / "User Data" / "*" / "History")),
                    ("Chrome Beta", str(local_app / "Google" / "Chrome Beta" / "User Data" / "*" / "History")),
                    ("Chrome Canary", str(local_app / "Google" / "Chrome SxS" / "User Data" / "*" / "History")),
                    ("Chromium", str(local_app / "Chromium" / "User Data" / "*" / "History")),
                    ("Edge", str(local_app / "Microsoft" / "Edge" / "User Data" / "*" / "History")),
                    ("Brave", str(local_app / "BraveSoftware" / "Brave-Browser" / "User Data" / "*" / "History")),
                    ("Vivaldi", str(local_app / "Vivaldi" / "User Data" / "*" / "History")),
                    ("Arc", str(local_app / "Packages" / "TheBrowserCompany.Arc_*" / "LocalCache" / "Local" / "Arc" / "User Data" / "*" / "History")),
                    ("Opera", str(roaming_app / "Opera Software" / "Opera Stable" / "History")),
                    ("Opera", str(roaming_app / "Opera Software" / "Opera Stable" / "*" / "History")),
                    ("Opera GX", str(roaming_app / "Opera Software" / "Opera GX Stable" / "History")),
                    ("Opera GX", str(roaming_app / "Opera Software" / "Opera GX Stable" / "*" / "History")),
                ]
            )
        else:
            cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
            chromium_specs.extend(
                [
                    ("Chrome", str(cfg / "google-chrome" / "*" / "History")),
                    ("Chrome Beta", str(cfg / "google-chrome-beta" / "*" / "History")),
                    ("Chromium", str(cfg / "chromium" / "*" / "History")),
                    ("Chromium", str(home / "snap" / "chromium" / "common" / "chromium" / "*" / "History")),
                    ("Edge", str(cfg / "microsoft-edge" / "*" / "History")),
                    ("Brave", str(cfg / "BraveSoftware" / "Brave-Browser" / "*" / "History")),
                    ("Vivaldi", str(cfg / "vivaldi" / "*" / "History")),
                    ("Opera", str(cfg / "opera" / "History")),
                    ("Opera", str(cfg / "opera" / "*" / "History")),
                    ("Chrome", str(home / ".var" / "app" / "com.google.Chrome" / "config" / "google-chrome" / "*" / "History")),
                    ("Chromium", str(home / ".var" / "app" / "org.chromium.Chromium" / "config" / "chromium" / "*" / "History")),
                    ("Edge", str(home / ".var" / "app" / "com.microsoft.Edge" / "config" / "microsoft-edge" / "*" / "History")),
                    ("Brave", str(home / ".var" / "app" / "com.brave.Browser" / "config" / "BraveSoftware" / "Brave-Browser" / "*" / "History")),
                ]
            )

        chromium_found: list[tuple[str, Path]] = []
        seen_paths: set[Path] = set()
        for label, pattern in chromium_specs:
            for match in glob.glob(pattern):
                path = Path(match)
                if not path.is_file():
                    continue
                try:
                    resolved = path.resolve()
                except OSError:
                    resolved = path
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                chromium_found.append((label, resolved))

        firefox_dbs: list[tuple[str, Path]] = []
        firefox_sessions: list[tuple[str, Path]] = []
        seen_ff: set[Path] = set()
        try:
            profiles = discover_firefox_profiles()
        except Exception:
            profiles = []
        for prof in profiles:
            db = prof.path / "places.sqlite"
            if db.is_file() and db not in seen_ff:
                seen_ff.add(db)
                firefox_dbs.append(("Firefox", db))
            for rel in ("sessionstore-backups/recovery.jsonlz4", "sessionstore-backups/recovery.baklz4"):
                sess = prof.path / rel
                if sess.is_file() and sess not in seen_ff:
                    seen_ff.add(sess)
                    firefox_sessions.append(("Firefox", sess))

        return cls(
            chromium=tuple(chromium_found),
            safari=tuple(safari_paths),
            firefox=tuple(firefox_dbs),
            firefox_sessions=tuple(firefox_sessions),
        )

    @property
    def available(self) -> bool:
        return bool(self.chromium or self.safari or self.firefox or self.firefox_sessions)


def _read_sqlite_rows(
    db_path: Path, query: str, parameters: tuple[Any, ...]
) -> tuple[list[tuple[Any, ...]], bool]:
    """Read a live browser SQLite DB via a private temporary WAL snapshot."""
    try:
        with tempfile.TemporaryDirectory(prefix="unidl-cb-hist-") as tmp:
            snap = _snapshot_sqlite(db_path, Path(tmp))
            conn = _open_snapshot_sqlite(snap)
            try:
                conn.execute("PRAGMA query_only = ON")
                return list(conn.execute(query, parameters).fetchall()), True
            finally:
                conn.close()
    except (OSError, sqlite3.Error):
        return [], False


# ------------------------------------------------------------------ live tabs


_MAC_CHROMIUM_APPS: tuple[tuple[str, str], ...] = (
    ("Google Chrome", "Chrome"),
    ("Google Chrome Beta", "Chrome Beta"),
    ("Google Chrome Canary", "Chrome Canary"),
    ("Chromium", "Chromium"),
    ("Microsoft Edge", "Edge"),
    ("Brave Browser", "Brave"),
    ("Arc", "Arc"),
    ("Vivaldi", "Vivaldi"),
    ("Opera", "Opera"),
)
_MAC_SAFARI_APPS: tuple[tuple[str, str], ...] = (
    ("Safari", "Safari"),
    ("Safari Technology Preview", "Safari TP"),
)


class _MacActiveTabsProbe:
    """Query active tab URLs from *already-running* macOS browsers via AppleScript."""

    def __init__(self) -> None:
        self._denied_apps: set[str] = set()
        self._osascript = shutil.which("osascript")

    @staticmethod
    def _running_process_names() -> set[str]:
        try:
            res = subprocess.run(
                ["ps", "-axo", "comm="],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return set()
        if res.returncode != 0:
            return set()
        names: set[str] = set()
        for line in res.stdout.splitlines():
            trimmed = line.strip()
            if not trimmed:
                continue
            names.add(os.path.basename(trimmed))
            # Match ".app/Contents/MacOS/<Name>" for app bundle display names
            marker = ".app/Contents/MacOS/"
            if marker in trimmed:
                app_dir = trimmed.split(marker, 1)[0]
                names.add(os.path.basename(app_dir).removesuffix(".app"))
        return names

    def _query_app(self, app_name: str, *, safari_style: bool = False) -> list[str]:
        if not self._osascript or app_name in self._denied_apps:
            return []
        del safari_style  # Both Chromium-family and Safari expose ``URL of every tab of every window``
        script = (
            f'tell application "{app_name}"\n'
            "  set outList to {}\n"
            "  repeat with w in windows\n"
            "    repeat with t in tabs of w\n"
            "      try\n"
            "        set end of outList to (URL of t as text)\n"
            "      end try\n"
            "    end repeat\n"
            "  end repeat\n"
            "  set AppleScript's text item delimiters to linefeed\n"
            "  return outList as text\n"
            "end tell"
        )
        try:
            res = subprocess.run(
                [self._osascript, "-e", script],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if res.returncode != 0:
            err = res.stderr or ""
            if "-1743" in err or "Not authorized" in err or "-1728" in err:
                self._denied_apps.add(app_name)
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]

    def poll(self) -> list[tuple[str, str]]:
        if not self._osascript:
            return []
        running = self._running_process_names()
        if not running:
            return []
        found: list[tuple[str, str]] = []
        for app_name, label in (*_MAC_CHROMIUM_APPS, *_MAC_SAFARI_APPS):
            if app_name in self._denied_apps or app_name not in running:
                continue
            for url in self._query_app(app_name):
                found.append((f"{label} tab", url))
        return found

    def close(self) -> None:
        return


_WIN_UIA_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient | Out-Null
Add-Type -AssemblyName UIAutomationTypes | Out-Null
$browserNames = @('chrome','msedge','brave','firefox','vivaldi','opera','arc','chromium','waterfox','librewolf','zen')
$editCond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Edit
)
$valPattern = [System.Windows.Automation.ValuePattern]::Pattern
while (($line = [Console]::In.ReadLine()) -ne $null) {
    if ($line -eq 'QUIT') { break }
    $items = New-Object System.Collections.ArrayList
    try {
        $procs = Get-Process | Where-Object { $browserNames -contains $_.ProcessName.ToLower() -and $_.MainWindowHandle -ne 0 }
        foreach ($p in $procs) {
            try {
                $win = [System.Windows.Automation.AutomationElement]::FromHandle($p.MainWindowHandle)
                if ($null -eq $win) { continue }
                $edits = $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $editCond)
                foreach ($ed in $edits) {
                    try {
                        $pat = $null
                        if (-not $ed.TryGetCurrentPattern($valPattern, [ref]$pat)) { continue }
                        $val = [string]$pat.Current.Value
                        if ([string]::IsNullOrWhiteSpace($val)) { continue }
                        $val = $val.Trim()
                        if ($val.Contains('://') -or ($val.Contains('.') -and ($val.Contains('/') -or $val.Contains('#') -or $val.Contains('?')))) {
                            [void]$items.Add(@{ browser = $p.ProcessName; url = $val })
                        }
                    } catch {}
                }
            } catch {}
        }
    } catch {}
    $json = ConvertTo-Json -InputObject @($items) -Compress
    if (-not $json) { $json = '[]' }
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
}
"""


class _WindowsActiveTabsProbe:
    """Persistent hidden PowerShell UI Automation helper for Windows browsers."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[str] | None = None
        self._disabled = False
        self._out_queue: queue.Queue[str | None] = queue.Queue()
        self._reader: threading.Thread | None = None

    def _ensure_started(self) -> bool:
        if self._disabled:
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        exe = shutil.which("powershell") or shutil.which("pwsh")
        if not exe:
            self._disabled = True
            return False
        creation_flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            self._proc = subprocess.Popen(
                [exe, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", _WIN_UIA_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
            )
        except OSError:
            self._disabled = True
            return False

        def _read_stdout(proc: subprocess.Popen[str]) -> None:
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    self._out_queue.put(line)
            except OSError:
                pass
            finally:
                self._out_queue.put(None)

        self._reader = threading.Thread(
            target=_read_stdout, args=(self._proc,), name="unidl-win-uia", daemon=True
        )
        self._reader.start()
        return True

    def poll(self) -> list[tuple[str, str]]:
        if not self._ensure_started() or self._proc is None or self._proc.stdin is None:
            return []
        try:
            self._proc.stdin.write("SCAN\n")
            self._proc.stdin.flush()
            line = self._out_queue.get(timeout=2.5)
        except (OSError, queue.Empty):
            self.close()
            self._disabled = True
            return []
        if line is None:
            self.close()
            self._disabled = True
            return []
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            return []
        if isinstance(parsed, dict):
            parsed = [parsed]
        if not isinstance(parsed, list):
            return []
        out: list[tuple[str, str]] = []
        for row in parsed:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            browser = str(row.get("browser") or "Browser").strip()
            if url:
                out.append((f"{browser} tab", url))
        return out

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.write("QUIT\n")
                proc.stdin.flush()
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.SubprocessError:
            try:
                proc.terminate()
            except OSError:
                pass


class _NullActiveTabsProbe:
    def poll(self) -> list[tuple[str, str]]:
        return []

    def close(self) -> None:
        return


def _default_active_tabs_probe(system_name: str | None = None) -> Any:
    system = (system_name or platform.system()).strip().lower()
    if system == "darwin":
        return _MacActiveTabsProbe()
    if system == "windows":
        return _WindowsActiveTabsProbe()
    return _NullActiveTabsProbe()


def _default_clipboard_reader() -> str | None:
    try:
        from ..tui.clipboard import read_system_clipboard

        return read_system_clipboard()
    except Exception:
        return None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


class BrowserCallbackWatcher:
    """Poll active browser tabs, browser histories, Firefox sessions, and clipboard."""

    def __init__(
        self,
        spec: BrowserCallbackSpec,
        *,
        sources: HistorySources | None = None,
        active_tabs_probe: Any | None = None,
        clipboard_reader: Callable[[], str | None] | None = None,
        started_at: float | None = None,
        cache_dir: Path | None = None,
        scheme_capture: Any | None = None,
        enable_scheme_capture: bool | None = None,
    ) -> None:
        self.spec = spec
        self.started_at = time.time() if started_at is None else float(started_at)
        self.deadline = time.monotonic() + max(1.0, float(spec.timeout))
        self.sources = (
            sources
            if sources is not None
            else (HistorySources.discover() if spec.watch_browsers else HistorySources())
        )
        self._tabs_probe = (
            active_tabs_probe
            if active_tabs_probe is not None
            else (_default_active_tabs_probe() if spec.watch_browsers else _NullActiveTabsProbe())
        )
        self._clipboard_reader = (
            clipboard_reader
            if clipboard_reader is not None
            else (_default_clipboard_reader if spec.watch_clipboard else None)
        )
        self._scheme_capture: Any | None = None
        self.scheme_capture_active: bool = False
        self.scheme_capture_error: str = ""
        self._closed = False
        self._baseline_clip_hash: str | None = None
        self._baseline_url_hashes: set[str] = set()
        self._start_scheme_capture(
            cache_dir=cache_dir,
            scheme_capture=scheme_capture,
            enable_scheme_capture=enable_scheme_capture,
        )
        self._seed_baselines()

    def _start_scheme_capture(
        self,
        *,
        cache_dir: Path | None,
        scheme_capture: Any | None,
        enable_scheme_capture: bool | None,
    ) -> None:
        custom_uris = custom_scheme_redirect_uris(self.spec.redirect_uris)
        if not custom_uris:
            return
        if scheme_capture is not None:
            candidate = scheme_capture
        else:
            should_enable = (
                bool(enable_scheme_capture)
                if enable_scheme_capture is not None
                else (
                    self.spec.watch_browsers
                    and self.spec.extra_poll is None
                    and is_desktop_session()
                )
            )
            if not should_enable:
                return
            candidate = SchemeCallbackCapture(
                default_scheme_cache_dir(cache_dir),
                redirect_uris=custom_uris,
            )
        try:
            candidate.start()
        except SchemeCaptureUnavailable as exc:
            self.scheme_capture_error = str(exc)
            return
        except Exception as exc:
            self.scheme_capture_error = str(exc)
            return
        self._scheme_capture = candidate
        self.scheme_capture_active = True

    def _seed_baselines(self) -> None:
        """Snapshot pre-existing clipboard and open tabs so stale callbacks never auto-fire."""
        if self._clipboard_reader is not None:
            try:
                initial = self._clipboard_reader()
            except Exception:
                initial = None
            if initial is not None:
                self._baseline_clip_hash = _digest(initial)
        # When no OAuth state token is present, record any currently open matching tabs
        # so an old tab from an earlier login attempt cannot trigger this new attempt.
        if not self.spec.state and self.spec.watch_browsers:
            try:
                for _source, url in self._tabs_probe.poll():
                    matched = matches_callback_url(url, self.spec)
                    if matched:
                        self._baseline_url_hashes.add(_digest(matched))
            except Exception:
                pass
            for _label, sess_path in self.sources.firefox_sessions:
                for url in extract_firefox_session_urls(sess_path):
                    matched = matches_callback_url(url, self.spec)
                    if matched:
                        self._baseline_url_hashes.add(_digest(matched))

    @property
    def expired(self) -> bool:
        return time.monotonic() >= self.deadline

    def _accept(self, candidate: str, source: str, *, allow_baseline: bool = False) -> BrowserCallbackMatch | None:
        matched = matches_callback_url(candidate, self.spec)
        if not matched:
            return None
        if not allow_baseline and not self.spec.state and _digest(matched) in self._baseline_url_hashes:
            return None
        return BrowserCallbackMatch(url=matched, source=source)

    def _like_prefixes(self) -> list[str]:
        prefixes: list[str] = []
        for uri in self.spec.redirect_uris:
            parsed = urlsplit(uri)
            if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
                path = parsed.path.rstrip("/")
                prefixes.append(f"{parsed.scheme.lower()}://{parsed.netloc}{path}%")
            else:
                prefixes.append(f"{uri}%")
        return list(dict.fromkeys(prefixes))

    def _poll_clipboard(self) -> BrowserCallbackMatch | None:
        if self._clipboard_reader is None:
            return None
        try:
            current = self._clipboard_reader()
        except Exception:
            return None
        if current is None:
            return None
        current_hash = _digest(current)
        if self._baseline_clip_hash is not None and current_hash == self._baseline_clip_hash:
            return None
        # Only update baseline after rejecting so newly pasted non-matching text is checked once
        match = self._accept(current, "Clipboard", allow_baseline=True)
        if match is not None:
            return match
        self._baseline_clip_hash = current_hash
        return None

    def _poll_active_tabs(self) -> BrowserCallbackMatch | None:
        if not self.spec.watch_browsers:
            return None
        try:
            tab_rows = self._tabs_probe.poll()
        except Exception:
            return None
        for source, url in tab_rows:
            match = self._accept(url, source)
            if match is not None:
                return match
        return None

    def _poll_history_and_sessions(self) -> BrowserCallbackMatch | None:
        if not self.spec.watch_browsers or not self.sources.available:
            return None
        # Small 2s clock skew buffer for browser history timestamps
        since = self.started_at - 2.0
        prefixes = self._like_prefixes()

        # 1. Firefox live session files (contain #fragment on Windows/macOS/Linux!)
        for label, sess_path in self.sources.firefox_sessions:
            try:
                if sess_path.stat().st_mtime < since:
                    continue
            except OSError:
                continue
            for url in extract_firefox_session_urls(sess_path):
                match = self._accept(url, f"{label} session")
                if match is not None:
                    return match

        # 2. Chromium-family SQLite History
        chromium_since = int((since + 11_644_473_600) * 1_000_000)
        for label, db_path in self.sources.chromium:
            for prefix in prefixes:
                rows, ok = _read_sqlite_rows(
                    db_path,
                    "SELECT url FROM urls "
                    "WHERE url LIKE ? AND last_visit_time >= ? "
                    "ORDER BY last_visit_time DESC LIMIT 10",
                    (prefix, chromium_since),
                )
                if not ok:
                    break
                for row in rows:
                    if row and row[0]:
                        match = self._accept(str(row[0]), f"{label} history", allow_baseline=True)
                        if match is not None:
                            return match

        # 3. Safari SQLite History (macOS)
        safari_since = since - 978_307_200
        for label, db_path in self.sources.safari:
            for prefix in prefixes:
                rows, ok = _read_sqlite_rows(
                    db_path,
                    "SELECT history_items.url FROM history_items "
                    "JOIN history_visits ON history_items.id = history_visits.history_item "
                    "WHERE history_items.url LIKE ? AND history_visits.visit_time >= ? "
                    "ORDER BY history_visits.visit_time DESC LIMIT 10",
                    (prefix, safari_since),
                )
                if not ok:
                    break
                for row in rows:
                    if row and row[0]:
                        match = self._accept(str(row[0]), f"{label} history", allow_baseline=True)
                        if match is not None:
                            return match

        # 4. Firefox SQLite places.sqlite
        firefox_since = int(since * 1_000_000)
        for label, db_path in self.sources.firefox:
            for prefix in prefixes:
                rows, ok = _read_sqlite_rows(
                    db_path,
                    "SELECT url FROM moz_places "
                    "WHERE url LIKE ? AND last_visit_date >= ? "
                    "ORDER BY last_visit_date DESC LIMIT 10",
                    (prefix, firefox_since),
                )
                if not ok:
                    break
                for row in rows:
                    if row and row[0]:
                        match = self._accept(str(row[0]), f"{label} history", allow_baseline=True)
                        if match is not None:
                            return match
        return None

    def _poll_scheme_capture(self) -> BrowserCallbackMatch | None:
        capture = self._scheme_capture
        if capture is None:
            return None
        try:
            candidate = capture.poll(validator=lambda url: matches_callback_url(url, self.spec))
        except TypeError:
            try:
                candidate = capture.poll()
            except Exception:
                return None
        except Exception:
            return None
        if not candidate:
            return None
        return self._accept(str(candidate), "App callback", allow_baseline=True)

    def _poll_extra(self) -> BrowserCallbackMatch | None:
        callback = getattr(self.spec, "extra_poll", None)
        if not callable(callback):
            return None
        try:
            candidate = callback()
        except Exception:
            return None
        if not candidate:
            return None
        return self._accept(str(candidate), "App callback", allow_baseline=True)

    def poll(self) -> BrowserCallbackMatch | None:
        """Run one non-blocking detection sweep across all enabled layers."""
        if self._closed or self.expired:
            return None
        match = self._poll_scheme_capture()
        if match is not None:
            return match
        match = self._poll_extra()
        if match is not None:
            return match
        match = self._poll_clipboard()
        if match is not None:
            return match
        match = self._poll_active_tabs()
        if match is not None:
            return match
        return self._poll_history_and_sessions()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        capture, self._scheme_capture = self._scheme_capture, None
        self.scheme_capture_active = False
        if capture is not None:
            try:
                capture.close()
            except Exception:
                pass
        try:
            self._tabs_probe.close()
        except Exception:
            pass


__all__ = [
    "DEFAULT_CAPTURE_TIMEOUT",
    "BrowserCallbackMatch",
    "BrowserCallbackSpec",
    "BrowserCallbackWatcher",
    "HistorySources",
    "decompress_mozlz4",
    "extract_firefox_session_urls",
    "is_desktop_session",
    "matches_callback_url",
]
