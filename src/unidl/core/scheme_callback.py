"""Cross-platform temporary OS custom-scheme handler for OAuth browser callbacks.

Many native/mobile OAuth flows finish on custom URL schemes such as
``novelaplay://auth/apple``, ``com.googleusercontent.apps.<id>:/oauthredirect``,
``crunchyroll://...``, ``pastro://...``, or ``dmmmovieplayer://...``.  Desktop
browsers never navigate their address bar or write history entries for custom
URL schemes; instead they ask the user to launch the registered OS protocol
handler.

This module provides a single reusable, short-lived handler shared by both local
and remote URSP ``browser_callback`` flows across macOS, Windows, and Linux:

- **macOS**: installs a signed hidden helper ``UniDL Sign-In.app`` in cache via
  Launch Services (using ``swiftc`` when Xcode Command Line Tools are installed,
  falling back to built-in ``/usr/bin/osacompile`` when CLT is absent).  The
  helper reads a dynamic ``session.json`` / ``prefixes.txt`` file so switching
  between services never requires recompiling.
- **Windows**: registers user-scoped ``HKCU\\Software\\Classes\\<scheme>``
  entries pointing to a silent ``pythonw.exe`` receiver (skipping 0-byte
  Microsoft Store ``WindowsApps`` stubs and falling back to built-in
  ``wscript.exe`` VBScript on frozen builds without Python) and notifies the
  shell via ``SHChangeNotify``.
- **Linux**: installs a user XDG ``.desktop`` entry and binds
  ``x-scheme-handler/<scheme>`` via ``xdg-mime`` (falling back to ``gio mime``
  or ``mimeapps.list``) and refreshes desktop / KDE caches on active desktop
  sessions.

Security guarantees:
- Standard browser and OS schemes (``http``, ``https``, ``file``, ``mailto``,
  ``ms-settings``, etc.) are never registered.
- Every received URL is checked against the active session file and allowlisted
  redirect targets before writing to a unique drop file in ``inbox/``.
- Closing immediately removes the active session file, clears ``inbox/``, and
  restores any prior non-UniDL handler.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

try:
    import winreg
except ImportError:  # Non-Windows hosts
    winreg = None  # type: ignore[assignment]

from .secureio import atomic_write_text, private_directory

_MAX_CALLBACK_BYTES = 65536
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789+.-")
_APP_NAME = "UniDL Sign-In.app"
_DISPLAY_NAME = "UniDL Sign-In"
_DESKTOP_ENTRY_NAME = "unidl-oauth-signin.desktop"
_BUNDLE_PREFIX = "org.unidl.oauth.scheme."
_BLOCKED_SCHEMES = frozenset(
    {
        "http",
        "https",
        "file",
        "ftp",
        "ftps",
        "mailto",
        "tel",
        "sms",
        "javascript",
        "data",
        "blob",
        "about",
        "chrome",
        "chrome-extension",
        "edge",
        "safari",
        "firefox",
        "opera",
        "brave",
        "vivaldi",
        "arc",
        "ssh",
        "sftp",
        "smb",
        "afp",
        "vnc",
        "rdp",
        "ms-settings",
        "ms-windows-store",
        "search-ms",
        "shell",
        "cmd",
        "powershell",
        "bash",
        "sh",
        "itms",
        "itms-apps",
        "facetime",
        "maps",
        "notes",
        "x-apple.systempreferences",
    }
)
_XDG_SPECIAL_CHARS = frozenset(" \t\n\"'\\><~|&;$*?#()`=")


class SchemeCaptureUnavailable(RuntimeError):
    """OS custom-scheme callback registration could not be started."""


def is_custom_callback_scheme(scheme: str) -> bool:
    """Return True when ``scheme`` is a valid non-standard custom app URL scheme."""
    clean = str(scheme or "").strip().lower()
    if not clean or len(clean) > 128 or not clean[0].isalpha():
        return False
    if not all(ch in _SCHEME_CHARS for ch in clean):
        return False
    return clean not in _BLOCKED_SCHEMES


def custom_scheme_redirect_uris(redirect_uris: Sequence[str]) -> tuple[str, ...]:
    """Filter ``redirect_uris`` down to eligible non-HTTP custom-scheme targets."""
    found: list[str] = []
    for raw in redirect_uris:
        uri = str(raw or "").strip()
        if not uri or len(uri) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in uri):
            continue
        try:
            parsed = urlsplit(uri)
        except ValueError:
            continue
        if not is_custom_callback_scheme(parsed.scheme):
            continue
        if not parsed.netloc and not parsed.path:
            continue
        if uri not in found:
            found.append(uri)
    return tuple(found)


def default_scheme_cache_dir(cache_dir: Path | None = None) -> Path:
    """Return a Launch-Services-safe user cache directory for the temporary receiver.

    On macOS, Launch Services ignores ``.app`` bundles inside ``/var/folders``
    (``tempfile.gettempdir()``), so the fallback must live under ``~/Library/Caches``.
    """
    if cache_dir is not None:
        return Path(cache_dir).expanduser().absolute() / "oauth_scheme"
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Caches" / "unidl" / "oauth_scheme"
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        return local_app / "unidl" / "cache" / "oauth_scheme"
    xdg_cache = (os.environ.get("XDG_CACHE_HOME") or "").strip()
    base = Path(xdg_cache) if xdg_cache else (home / ".cache")
    return base / "unidl" / "oauth_scheme"


def _valid_scheme(scheme: str) -> str:
    clean = str(scheme or "").strip().lower()
    if not is_custom_callback_scheme(clean):
        raise SchemeCaptureUnavailable(f"Disallowed or invalid URL scheme: {scheme!r}")
    return clean


def _normalized_targets(redirect_uris: Sequence[str]) -> list[list[str]]:
    targets: list[list[str]] = []
    seen: set[tuple[str, str, str]] = set()
    for uri in redirect_uris:
        if not uri:
            continue
        parsed = urlsplit(uri)
        tup = (parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/") or "/")
        if tup not in seen:
            seen.add(tup)
            targets.append([tup[0], tup[1], tup[2]])
    return targets


def _normalized_prefixes(redirect_uris: Sequence[str]) -> list[str]:
    prefixes: list[str] = []
    for raw in redirect_uris:
        clean = str(raw or "").strip()
        if not clean:
            continue
        base = clean.rstrip("/").lower()
        if base and base not in prefixes:
            prefixes.append(base)
        # RFC 3986 single-slash custom URIs (scheme:/path) may be canonicalized
        # by some browsers to triple-slash (scheme:///path).
        parsed = urlsplit(clean)
        if not parsed.netloc and parsed.path.startswith("/"):
            alt_single = f"{parsed.scheme.lower()}:{parsed.path.rstrip('/').lower()}"
            alt_triple = f"{parsed.scheme.lower()}://{parsed.path.rstrip('/').lower()}"
            for alt in (alt_single, alt_triple):
                if alt and alt not in prefixes:
                    prefixes.append(alt)
    return prefixes


def _is_desktop_session() -> bool:
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT") or os.environ.get("SSH_TTY"):
        return False
    if sys.platform in {"darwin", "win32"}:
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _lock_handle(handle: Any) -> None:
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise BlockingIOError("lock held") from None
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_handle(handle: Any) -> None:
    if sys.platform == "win32":
        import msvcrt

        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


# ------------------------------------------------------------------ shared Python / VBS receivers (Win/Linux)


def _is_windows_store_stub(path_str: str) -> bool:
    lower = path_str.replace("/", "\\").lower()
    if "\\microsoft\\windowsapps\\" in lower:
        try:
            return Path(path_str).stat().st_size == 0
        except OSError:
            return True
    return False


def _python_receiver_executable() -> str:
    if getattr(sys, "frozen", False):
        candidates = ("pythonw", "python3", "python") if sys.platform == "win32" else ("python3", "python")
        for candidate in candidates:
            found = shutil.which(candidate)
            if not found:
                continue
            if sys.platform == "win32" and _is_windows_store_stub(found):
                continue
            return found
        raise SchemeCaptureUnavailable("Python interpreter not available for URL callback helper")
    exe = Path(sys.executable)
    if sys.platform == "win32":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file() and not _is_windows_store_stub(str(pythonw)):
            return str(pythonw)
    return str(exe)


def _python_receiver_source(session_file: Path) -> str:
    session_literal = json.dumps(str(session_file), ensure_ascii=False)
    return (
        "import json, os, secrets, sys, tempfile, time\n"
        "from pathlib import Path\n"
        "from urllib.parse import urlsplit\n\n"
        f"SESSION_FILE = Path({session_literal})\n"
        f"MAX_BYTES = {_MAX_CALLBACK_BYTES}\n\n"
        "def _matches(value: str, targets: list, prefixes: list) -> bool:\n"
        "    try:\n"
        "        parsed = urlsplit(value)\n"
        "        addr = [parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip('/') or '/']\n"
        "    except ValueError:\n"
        "        return False\n"
        "    if targets and addr in targets:\n"
        "        return True\n"
        "    lower = value.lower()\n"
        "    return any(\n"
        "        lower == p or lower == p + '/' or lower.startswith(p + '?') or lower.startswith(p + '#')\n"
        "        or lower.startswith(p + '/?') or lower.startswith(p + '/#')\n"
        "        for p in prefixes\n"
        "    )\n\n"
        "def main() -> None:\n"
        "    if len(sys.argv) < 2 or not SESSION_FILE.is_file():\n"
        "        return\n"
        "    value = str(sys.argv[1] or '').strip()\n"
        "    if not value or len(value.encode('utf-8')) > MAX_BYTES:\n"
        "        return\n"
        "    if any(ch in value for ch in ('\\r', '\\n', '\\0')) or any(ch.isspace() for ch in value):\n"
        "        return\n"
        "    try:\n"
        "        cfg = json.loads(SESSION_FILE.read_text('utf-8'))\n"
        "    except Exception:\n"
        "        return\n"
        "    if not isinstance(cfg, dict):\n"
        "        return\n"
        "    inbox_raw = str(cfg.get('inbox_dir') or '').strip()\n"
        "    targets = cfg.get('targets') if isinstance(cfg.get('targets'), list) else []\n"
        "    prefixes = cfg.get('prefixes') if isinstance(cfg.get('prefixes'), list) else []\n"
        "    if not inbox_raw or (not targets and not prefixes):\n"
        "        return\n"
        "    if not _matches(value, targets, prefixes):\n"
        "        return\n"
        "    inbox_dir = Path(inbox_raw)\n"
        "    inbox_dir.mkdir(parents=True, exist_ok=True)\n"
        "    stem = f'cb-{time.time_ns()}-{os.getpid()}-{secrets.token_hex(4)}'\n"
        "    final_path = inbox_dir / f'{stem}.url'\n"
        "    fd, tmp = tempfile.mkstemp(dir=str(inbox_dir), prefix=f'.{stem}-', suffix='.tmp')\n"
        "    try:\n"
        "        os.write(fd, value.encode('utf-8'))\n"
        "        os.close(fd)\n"
        "        fd = -1\n"
        "        for attempt in range(5):\n"
        "            try:\n"
        "                os.replace(tmp, final_path)\n"
        "                tmp = ''\n"
        "                return\n"
        "            except PermissionError:\n"
        "                if attempt == 4:\n"
        "                    raise\n"
        "                time.sleep(0.05)\n"
        "    except Exception:\n"
        "        pass\n"
        "    finally:\n"
        "        if fd >= 0:\n"
        "            try:\n"
        "                os.close(fd)\n"
        "            except OSError:\n"
        "                pass\n"
        "        if tmp:\n"
        "            try:\n"
        "                os.unlink(tmp)\n"
        "            except OSError:\n"
        "                pass\n\n"
        "if __name__ == '__main__':\n"
        "    main()\n"
    )


def _install_python_receiver(root: Path, session_file: Path) -> Path:
    script = root / "receiver.py"
    source = _python_receiver_source(session_file)
    try:
        if script.is_file() and script.read_text("utf-8") == source:
            return script
        atomic_write_text(script, source, mode=0o700 if sys.platform != "win32" else 0o600)
    except OSError as exc:
        raise SchemeCaptureUnavailable("Could not write the URL callback helper script") from exc
    return script


def _vbs_escape(value: str) -> str:
    return value.replace('"', '""')


def _vbs_receiver_source(active_file: Path, prefixes_file: Path, inbox_dir: Path) -> str:
    act = _vbs_escape(str(active_file))
    pref = _vbs_escape(str(prefixes_file))
    inb = _vbs_escape(str(inbox_dir))
    return (
        "Option Explicit\n"
        "Dim fso, raw, lowerVal, pf, line, matched, p, stem, tmpPath, finalPath, stm\n"
        "If WScript.Arguments.Count < 1 Then WScript.Quit 0\n"
        'Set fso = CreateObject("Scripting.FileSystemObject")\n'
        f'If Not fso.FileExists("{act}") Then WScript.Quit 0\n'
        f'If Not fso.FileExists("{pref}") Then WScript.Quit 0\n'
        "raw = Trim(CStr(WScript.Arguments(0)))\n"
        f"If Len(raw) = 0 Or Len(raw) > {_MAX_CALLBACK_BYTES} Then WScript.Quit 0\n"
        'If InStr(raw, vbCr) > 0 Or InStr(raw, vbLf) > 0 Or InStr(raw, " ") > 0 Or InStr(raw, vbTab) > 0 Then WScript.Quit 0\n'
        "lowerVal = LCase(raw)\n"
        "matched = False\n"
        f'Set pf = fso.OpenTextFile("{pref}", 1, False)\n'
        "Do Until pf.AtEndOfStream\n"
        "    p = LCase(Trim(pf.ReadLine))\n"
        "    If Len(p) > 0 Then\n"
        '        If lowerVal = p Or lowerVal = p & "/" Or Left(lowerVal, Len(p) + 1) = p & "?" Or Left(lowerVal, Len(p) + 1) = p & "#" Or Left(lowerVal, Len(p) + 2) = p & "/?" Or Left(lowerVal, Len(p) + 2) = p & "/#" Then\n'
        "            matched = True\n"
        "            Exit Do\n"
        "        End If\n"
        "    End If\n"
        "Loop\n"
        "pf.Close\n"
        "If Not matched Then WScript.Quit 0\n"
        f'If Not fso.FolderExists("{inb}") Then fso.CreateFolder("{inb}")\n'
        "Randomize\n"
        'stem = "cb-" & CLng(Timer * 1000) & "-" & Int(Rnd * 999999)\n'
        f'tmpPath = "{inb}\\" & "." & stem & ".tmp"\n'
        f'finalPath = "{inb}\\" & stem & ".url"\n'
        'Set stm = CreateObject("ADODB.Stream")\n'
        "stm.Type = 2\n"
        'stm.Charset = "utf-8"\n'
        "stm.Open\n"
        "stm.WriteText raw\n"
        "stm.SaveToFile tmpPath, 2\n"
        "stm.Close\n"
        "fso.MoveFile tmpPath, finalPath\n"
    )


def _install_vbs_receiver(root: Path, active_file: Path, prefixes_file: Path, inbox_dir: Path) -> tuple[str, Path]:
    wscript = shutil.which("wscript") or r"C:\Windows\System32\wscript.exe"
    script = root / "receiver.vbs"
    source = _vbs_receiver_source(active_file, prefixes_file, inbox_dir)
    try:
        if not script.is_file() or script.read_text("utf-8") != source:
            atomic_write_text(script, source, mode=0o600)
    except OSError as exc:
        raise SchemeCaptureUnavailable("Could not write the Windows URL callback helper script") from exc
    return wscript, script


# ------------------------------------------------------------------ macOS Launch Services


class _LaunchServices:
    def __init__(self) -> None:
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.ls = ctypes.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
        self.cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        self.cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        self.cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long, ctypes.c_uint32]
        self.cf.CFStringGetCString.restype = ctypes.c_bool
        self.cf.CFURLCreateFromFileSystemRepresentation.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_long,
            ctypes.c_bool,
        ]
        self.cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.ls.LSCopyDefaultHandlerForURLScheme.argtypes = [ctypes.c_void_p]
        self.ls.LSCopyDefaultHandlerForURLScheme.restype = ctypes.c_void_p
        self.ls.LSSetDefaultHandlerForURLScheme.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.ls.LSSetDefaultHandlerForURLScheme.restype = ctypes.c_int32
        self.ls.LSRegisterURL.argtypes = [ctypes.c_void_p, ctypes.c_bool]
        self.ls.LSRegisterURL.restype = ctypes.c_int32

    def _string(self, value: str):
        return self.cf.CFStringCreateWithCString(None, value.encode("utf-8"), 0x08000100)

    def handler(self, scheme: str) -> str:
        cf_scheme = self._string(scheme)
        value = self.ls.LSCopyDefaultHandlerForURLScheme(cf_scheme)
        try:
            if not value:
                return ""
            buffer = ctypes.create_string_buffer(4096)
            if not self.cf.CFStringGetCString(value, buffer, len(buffer), 0x08000100):
                raise SchemeCaptureUnavailable("Could not read macOS URL handler")
            return buffer.value.decode("utf-8")
        finally:
            if value:
                self.cf.CFRelease(value)
            self.cf.CFRelease(cf_scheme)

    def select(self, scheme: str, bundle_id: str) -> None:
        cf_scheme, cf_bundle = self._string(scheme), self._string(bundle_id)
        try:
            if self.ls.LSSetDefaultHandlerForURLScheme(cf_scheme, cf_bundle):
                raise SchemeCaptureUnavailable(f"macOS could not bind URL receiver for {scheme}")
        finally:
            self.cf.CFRelease(cf_bundle)
            self.cf.CFRelease(cf_scheme)

    def register(self, app: Path) -> None:
        path = os.fsencode(app)
        url = self.cf.CFURLCreateFromFileSystemRepresentation(None, path, len(path), True)
        try:
            if self.ls.LSRegisterURL(url, True):
                raise SchemeCaptureUnavailable("macOS could not register the URL callback receiver")
        finally:
            self.cf.CFRelease(url)

    def unregister(self, app: Path) -> None:
        tool = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run([tool, "-u", str(app)], timeout=5, capture_output=True, check=False)


def _has_xcode_clt_swiftc() -> bool:
    """True when swiftc can run without triggering macOS's CLT install popup."""
    if not Path("/usr/bin/xcode-select").is_file() or not Path("/usr/bin/xcrun").is_file():
        return False
    try:
        sel = subprocess.run(
            ["/usr/bin/xcode-select", "-p"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if sel.returncode != 0 or not sel.stdout.strip():
            return False
        find = subprocess.run(
            ["/usr/bin/xcrun", "--find", "swiftc"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return find.returncode == 0 and bool(find.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _mac_swift_receiver_source(session_file: Path) -> str:
    session_literal = json.dumps(str(session_file), ensure_ascii=False)
    return f"""import AppKit
import Darwin
import Foundation

private let sessionPath = {session_literal}
private let maxCallbackBytes = {_MAX_CALLBACK_BYTES}

private func matchesPrefix(_ value: String, prefixes: [String]) -> Bool {{
    let lower = value.lowercased()
    for prefix in prefixes {{
        if lower == prefix || lower == prefix + "/" ||
           lower.hasPrefix(prefix + "?") || lower.hasPrefix(prefix + "#") ||
           lower.hasPrefix(prefix + "/?") || lower.hasPrefix(prefix + "/#") {{
            return true
        }}
    }}
    return false
}}

final class Receiver: NSObject, NSApplicationDelegate {{
    @objc func receive(_ event: NSAppleEventDescriptor, withReplyEvent reply: NSAppleEventDescriptor) {{
        defer {{ NSApplication.shared.terminate(nil) }}
        guard let raw = event.paramDescriptor(forKeyword: 0x2d2d2d2d)?.stringValue else {{ return }}
        let value = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty, value.utf8.count <= maxCallbackBytes,
              !value.contains("\\r"), !value.contains("\\n"), !value.contains("\\0"),
              value.rangeOfCharacter(from: .whitespacesAndNewlines) == nil else {{ return }}
        guard let cfgData = try? Data(contentsOf: URL(fileURLWithPath: sessionPath)),
              let cfg = try? JSONSerialization.jsonObject(with: cfgData) as? [String: Any],
              let inboxDir = cfg["inbox_dir"] as? String,
              let prefixes = cfg["prefixes"] as? [String],
              !inboxDir.isEmpty, !prefixes.isEmpty else {{ return }}
        guard matchesPrefix(value, prefixes: prefixes) else {{ return }}
        let dirUrl = URL(fileURLWithPath: inboxDir, isDirectory: true)
        try? FileManager.default.createDirectory(at: dirUrl, withIntermediateDirectories: true)
        let stamp = Int64(Date().timeIntervalSince1970 * 1_000_000)
        let name = "cb-\\(stamp)-\\(getpid())-\\(UUID().uuidString.prefix(8))"
        let tmpUrl = dirUrl.appendingPathComponent("." + name + ".tmp")
        let finalUrl = dirUrl.appendingPathComponent(name + ".url")
        if (try? Data(value.utf8).write(to: tmpUrl, options: .atomic)) != nil {{
            try? FileManager.default.moveItem(at: tmpUrl, to: finalUrl)
        }}
    }}

    func applicationDidFinishLaunching(_ notification: Notification) {{
        Timer.scheduledTimer(withTimeInterval: 5, repeats: false) {{ _ in NSApplication.shared.terminate(nil) }}
    }}
}}

umask(0o077)
let app = NSApplication.shared
app.setActivationPolicy(.prohibited)
let receiver = Receiver()
app.delegate = receiver
// GURL (0x4755524c) is the macOS Apple Event for an opened custom URL.
NSAppleEventManager.shared().setEventHandler(
    receiver,
    andSelector: #selector(Receiver.receive(_:withReplyEvent:)),
    forEventClass: 0x4755524c,
    andEventID: 0x4755524c
)
app.run()
"""


def _mac_shell_helper_source(active_file: Path, prefixes_file: Path, inbox_dir: Path) -> str:
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        "umask 077\n"
        f"ACTIVE={json.dumps(str(active_file))}\n"
        f"PREFIXES={json.dumps(str(prefixes_file))}\n"
        f"INBOX={json.dumps(str(inbox_dir))}\n"
        '[ -f "$ACTIVE" ] || exit 0\n'
        '[ -f "$PREFIXES" ] || exit 0\n'
        'URL="${1:-}"\n'
        '[ -n "$URL" ] || exit 0\n'
        f'[ "${{#URL}}" -le {_MAX_CALLBACK_BYTES} ] || exit 0\n'
        'case "$URL" in *[[:space:]]*) exit 0 ;; esac\n'
        'LOWER=$(printf "%s" "$URL" | /usr/bin/tr "[:upper:]" "[:lower:]")\n'
        "MATCH=0\n"
        'while IFS= read -r P || [ -n "$P" ]; do\n'
        '  [ -n "$P" ] || continue\n'
        '  case "$LOWER" in\n'
        '    "$P"|"$P/"|"$P?"*|"$P#"*|"$P/?"*|"$P/#"*) MATCH=1; break ;;\n'
        "  esac\n"
        'done < "$PREFIXES"\n'
        '[ "$MATCH" -eq 1 ] || exit 0\n'
        '/bin/mkdir -p "$INBOX"\n'
        'NAME="cb-$(/bin/date +%s)-$$.url"\n'
        'TMP="$INBOX/.$NAME.tmp"\n'
        'printf "%s" "$URL" > "$TMP"\n'
        '/bin/mv "$TMP" "$INBOX/$NAME"\n'
    )


def _mac_install_receiver(
    root: Path,
    bundle_id: str,
    session_file: Path,
    active_file: Path,
    prefixes_file: Path,
    inbox_dir: Path,
    schemes: tuple[str, ...],
) -> Path:
    use_swift = _has_xcode_clt_swiftc()
    backend_tag = "swift" if use_swift else "osacompile"
    if use_swift:
        source = _mac_swift_receiver_source(session_file)
    else:
        sh_helper = root / "receive.sh"
        sh_src = _mac_shell_helper_source(active_file, prefixes_file, inbox_dir)
        atomic_write_text(sh_helper, sh_src, mode=0o700)
        source = (
            "on open location theURL\n"
            "    try\n"
            f"        do shell script quoted form of {json.dumps(str(sh_helper))} & \" \" & quoted form of theURL\n"
            "    end try\n"
            "    quit\n"
            "end open location\n"
        )
    binary_digest = hashlib.sha256(f"{backend_tag}\n{source}".encode()).hexdigest()
    app = root / _APP_NAME
    info_path = app / "Contents" / "Info.plist"
    try:
        existing_schemes: set[str] = set()
        reuse_binary = False
        if info_path.is_file():
            with info_path.open("rb") as handle:
                existing = plistlib.load(handle)
                if existing.get("CFBundleIdentifier") != bundle_id:
                    raise SchemeCaptureUnavailable(
                        "Callback helper bundle path belongs to another application"
                    )
                for url_type in existing.get("CFBundleURLTypes") or ():
                    if isinstance(url_type, dict):
                        for s in url_type.get("CFBundleURLSchemes") or ():
                            if isinstance(s, str) and s.strip():
                                existing_schemes.add(s.strip().lower())
                exe_name = str(existing.get("CFBundleExecutable") or "receiver")
                exe_path = app / "Contents" / "MacOS" / exe_name
                if existing.get("UniDLSourceHash") == binary_digest and exe_path.is_file():
                    if set(schemes) == existing_schemes:
                        return app
                    reuse_binary = True

        merged_schemes = sorted(set(schemes))
        if reuse_binary:
            with info_path.open("rb") as handle:
                info = plistlib.load(handle)
            info["CFBundleURLTypes"] = [
                {"CFBundleURLSchemes": merged_schemes, "CFBundleURLName": bundle_id}
            ]
            with info_path.open("wb") as handle:
                plistlib.dump(info, handle)
            subprocess.run(
                ["/usr/bin/codesign", "--force", "--sign", "-", str(app)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=True,
            )
            return app

        with tempfile.TemporaryDirectory(dir=root, prefix="receiver-build-") as directory:
            staging = Path(directory) / app.name
            if use_swift:
                executable = staging / "Contents" / "MacOS" / "receiver"
                executable.parent.mkdir(parents=True)
                subprocess.run(
                    ["/usr/bin/xcrun", "swiftc", "-O", "-o", str(executable), "-"],
                    input=source,
                    text=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=45,
                    check=True,
                )
                info: dict[str, Any] = {
                    "CFBundleIdentifier": bundle_id,
                    "CFBundleName": _DISPLAY_NAME,
                    "CFBundleDisplayName": _DISPLAY_NAME,
                    "CFBundleExecutable": "receiver",
                    "CFBundlePackageType": "APPL",
                    "CFBundleVersion": "1",
                    "UniDLSourceHash": binary_digest,
                    "LSUIElement": True,
                    "LSBackgroundOnly": True,
                    "CFBundleURLTypes": [
                        {"CFBundleURLSchemes": merged_schemes, "CFBundleURLName": bundle_id}
                    ],
                }
                with (staging / "Contents" / "Info.plist").open("wb") as handle:
                    plistlib.dump(info, handle)
            else:
                if not Path("/usr/bin/osacompile").is_file():
                    raise SchemeCaptureUnavailable(
                        "Neither swiftc nor osacompile is available for macOS URL callbacks"
                    )
                subprocess.run(
                    ["/usr/bin/osacompile", "-o", str(staging), "-e", source],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                    check=True,
                )
                staged_plist = staging / "Contents" / "Info.plist"
                with staged_plist.open("rb") as handle:
                    info = plistlib.load(handle)
                info["CFBundleIdentifier"] = bundle_id
                info["CFBundleName"] = _DISPLAY_NAME
                info["CFBundleDisplayName"] = _DISPLAY_NAME
                info["UniDLSourceHash"] = binary_digest
                info["LSUIElement"] = True
                info["LSBackgroundOnly"] = True
                info["CFBundleURLTypes"] = [
                    {"CFBundleURLSchemes": merged_schemes, "CFBundleURLName": bundle_id}
                ]
                with staged_plist.open("wb") as handle:
                    plistlib.dump(info, handle)

            subprocess.run(
                ["/usr/bin/codesign", "--force", "--sign", "-", str(staging)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=True,
            )
            previous = Path(directory) / "previous.app"
            if app.exists():
                app.rename(previous)
            try:
                staging.rename(app)
            except OSError:
                if previous.exists():
                    previous.rename(app)
                raise
    except SchemeCaptureUnavailable:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise SchemeCaptureUnavailable("Could not prepare the macOS URL callback receiver") from exc
    return app


# ------------------------------------------------------------------ Windows HKCU Registry


def _win_notify_assoc_changed() -> None:
    try:
        shell32 = getattr(ctypes, "windll", None)
        if shell32 is not None:
            shell32.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
    except Exception:
        pass


def _winreg_value(reg: Any, path: str, name: str = "") -> tuple[bool, tuple | None]:
    """An absent key, a key without a value, and an empty string are distinct."""
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_READ) as key:
            try:
                return True, reg.QueryValueEx(key, name)
            except FileNotFoundError:
                return True, None
    except FileNotFoundError:
        return False, None


def _winreg_register(
    reg: Any,
    schemes: tuple[str, ...],
    command: str,
    *,
    root_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    snapshots: dict[str, dict[str, Any]] = {}
    try:
        for scheme in schemes:
            clean = _valid_scheme(scheme)
            base = rf"Software\Classes\{clean}"
            cmd_key = rf"{base}\shell\open\command"
            paths = (cmd_key, rf"{base}\shell\open", rf"{base}\shell", base)
            missing = [path for path in paths if not _winreg_value(reg, path)[0]]
            original = _winreg_value(reg, cmd_key)[1]
            stale = bool(original and root_dir and str(root_dir).lower() in str(original[0]).lower())
            changes: list[tuple] = []
            snapshots[clean] = {
                "cmd_key": cmd_key, "command": command, "original": original,
                "missing": paths if stale else missing, "changes": changes,
            }
            for path, name, value in (
                (base, "", _DISPLAY_NAME), (base, "URL Protocol", ""), (cmd_key, "", command),
            ):
                prior = _winreg_value(reg, path, name)[1]
                with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_WRITE) as key:
                    changes.append((path, name, value, None if stale else prior))
                    reg.SetValueEx(key, name, 0, reg.REG_SZ, value)
            snapshots[clean]["installed"] = True
        _win_notify_assoc_changed()
        return snapshots
    except BaseException:
        _winreg_restore(reg, snapshots)
        raise


def _winreg_restore(reg: Any, snapshots: dict[str, dict[str, Any]]) -> None:
    for snap in snapshots.values():
        try:
            current = _winreg_value(reg, snap["cmd_key"])[1]
        except OSError:
            continue
        installed = (snap["command"], reg.REG_SZ)
        if current != installed and (snap.get("installed") or current != snap["original"]):
            continue  # Another application now owns the protocol.
        for path, name, value, prior in reversed(snap["changes"]):
            with suppress(OSError):
                if _winreg_value(reg, path, name)[1] != (value, reg.REG_SZ):
                    continue
                with reg.OpenKey(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_WRITE) as key:
                    if prior is None:
                        reg.DeleteValue(key, name)
                    else:
                        reg.SetValueEx(key, name, 0, prior[1], prior[0])
        for path in snap["missing"]:
            with suppress(OSError):
                if hasattr(reg, "QueryInfoKey"):
                    with reg.OpenKey(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_READ) as key:
                        if any(reg.QueryInfoKey(key)[:2]):
                            continue
                reg.DeleteKey(reg.HKEY_CURRENT_USER, path)
    _win_notify_assoc_changed()


# ------------------------------------------------------------------ Linux XDG desktop handler


def _xdg_escape_exec(arg: str) -> str:
    # Desktop Entry spec: literal '%' must be '%%'; reserved chars require double quotes.
    escaped = (
        arg.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
        .replace("%", "%%")
    )
    if any(ch in _XDG_SPECIAL_CHARS for ch in arg):
        return f'"{escaped}"'
    return escaped


def _xdg_applications_dir(home_dir: Path | None = None) -> Path:
    data_home = (os.environ.get("XDG_DATA_HOME") or "").strip()
    base = Path(data_home) if data_home and home_dir is None else ((home_dir or Path.home()) / ".local" / "share")
    return base / "applications"


def _xdg_mimeapps_paths(home_dir: Path | None = None) -> list[Path]:
    config_home = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    cfg = Path(config_home) if config_home and home_dir is None else ((home_dir or Path.home()) / ".config")
    return [cfg / "mimeapps.list", _xdg_applications_dir(home_dir) / "mimeapps.list"]


def _xdg_query_default(xdg_mime: str | None, gio: str | None, scheme: str) -> str:
    mime = f"x-scheme-handler/{scheme}"
    if xdg_mime:
        try:
            proc = subprocess.run(
                [xdg_mime, "query", "default", mime],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip().splitlines()[0].strip()
        except (OSError, subprocess.SubprocessError):
            pass
    if gio:
        try:
            proc = subprocess.run(
                [gio, "mime", mime],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if ".desktop" in line:
                        token = line.rsplit(" ", 1)[-1].strip().rstrip(".")
                        if token.endswith(".desktop"):
                            return token
        except (OSError, subprocess.SubprocessError):
            pass
    return ""


def _write_mimeapps_default(scheme: str, desktop_name: str, home_dir: Path | None = None) -> None:
    mime_path = _xdg_mimeapps_paths(home_dir)[0]
    mime_path.parent.mkdir(parents=True, exist_ok=True)
    key = f"x-scheme-handler/{scheme}"
    entry = f"{key}={desktop_name}\n"
    existing = mime_path.read_text("utf-8").splitlines(keepends=True) if mime_path.is_file() else []
    out: list[str] = []
    in_default = False
    wrote = False
    for line in existing:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_default and not wrote:
                out.append(entry)
                wrote = True
            in_default = stripped == "[Default Applications]"
            out.append(line)
            continue
        if in_default and stripped.partition("=")[0].strip() == key:
            if not wrote:
                out.append(entry)
                wrote = True
            continue
        out.append(line)
    if not wrote:
        if not in_default:
            if out and not out[-1].endswith("\n"):
                out[-1] += "\n"
            out.append("[Default Applications]\n")
        out.append(entry)
    mode = mime_path.stat().st_mode & 0o777 if mime_path.exists() else 0o644
    atomic_write_text(mime_path, "".join(out), mode=mode)


def _xdg_set_default(
    xdg_mime: str | None,
    gio: str | None,
    desktop_name: str,
    scheme: str,
    *,
    home_dir: Path | None = None,
) -> None:
    mime = f"x-scheme-handler/{scheme}"
    if xdg_mime:
        try:
            proc = subprocess.run(
                [xdg_mime, "default", desktop_name, mime],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    if gio:
        try:
            proc = subprocess.run(
                [gio, "mime", mime, desktop_name],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        _write_mimeapps_default(scheme, desktop_name, home_dir=home_dir)
    except OSError as exc:
        raise SchemeCaptureUnavailable(f"Linux could not bind handler for {scheme}") from exc


def _mime_rows(text: str):
    section = ""
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped
        key, _, value = stripped.partition("=")
        yield line, (section, key.strip()), [s.strip() for s in value.split(";") if s.strip()]


def _cleanup_xdg_mimeapps(
    schemes: tuple[str, ...],
    desktop_name: str,
    home_dir: Path | None = None,
    *,
    before: dict[Path, str] | None = None,
) -> None:
    """Drop only our entry. Older callers have no prior MIME snapshot."""
    snapshots = before if before is not None else dict.fromkeys(_xdg_mimeapps_paths(home_dir), "")
    keys = {f"x-scheme-handler/{s}" for s in schemes}
    for path, text in snapshots.items():
        # Only undo associations still pointing to this receiver. Preserve
        # other sections, multi-app defaults, and changes made while open.
        with suppress(OSError, UnicodeError):
            previous = {row: line for line, row, _ in _mime_rows(text)}
            current = path.read_text("utf-8")
            out = []
            for line, row, items in _mime_rows(current):
                if row[1] in keys and desktop_name in items:
                    kept = [item for item in items if item != desktop_name]
                    original = previous.get(row, "")
                    if not kept and desktop_name not in original:
                        line = original
                    elif kept:
                        line = row[1] + "=" + ";".join(kept) + ";\n"
                    else:
                        line = ""
                out.append(line)
            restored = "".join(out)
            if restored != current:
                atomic_write_text(path, restored, mode=path.stat().st_mode & 0o777)


@dataclass
class _LinuxBinding:
    desktop: Path
    body: str
    original: str | None
    schemes: tuple[str, ...]
    before: dict[Path, str]
    tools: tuple[str | None, str | None]
    defaults: dict[str, str]

    def restore(self) -> None:
        _cleanup_xdg_mimeapps(self.schemes, _DESKTOP_ENTRY_NAME, before=self.before)
        # Some desktop backends keep defaults outside the two standard
        # mimeapps files. Restore only if the receiver is still selected.
        for scheme, previous in self.defaults.items():
            if previous and previous != _DESKTOP_ENTRY_NAME:
                with suppress(OSError, SchemeCaptureUnavailable, UnicodeError):
                    if _xdg_query_default(*self.tools, scheme) == _DESKTOP_ENTRY_NAME:
                        _xdg_set_default(*self.tools, previous, scheme)
        with suppress(OSError, UnicodeError):
            if self.desktop.read_text("utf-8") == self.body:
                if self.original is None:
                    self.desktop.unlink(missing_ok=True)
                else:
                    atomic_write_text(self.desktop, self.original, mode=0o644)
        _refresh_linux_desktop_caches(self.desktop.parent)


def _refresh_linux_desktop_caches(apps_dir: Path) -> None:
    updater = shutil.which("update-desktop-database")
    if updater:
        try:
            subprocess.run(
                [updater, str(apps_dir)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    is_kde = bool(
        os.environ.get("KDE_FULL_SESSION")
        or "kde" in str(os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()
    )
    if is_kde:
        for tool in ("kbuildsycoca6", "kbuildsycoca5"):
            found = shutil.which(tool)
            if found:
                try:
                    subprocess.run(
                        [found, "--noincremental"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
                break


def _xdg_register(
    schemes: tuple[str, ...],
    exe: str,
    script: Path,
    *,
    home_dir: Path | None = None,
) -> _LinuxBinding:
    xdg_mime = shutil.which("xdg-mime") if home_dir is None else None
    gio = shutil.which("gio") if home_dir is None else None
    clean_schemes = tuple(_valid_scheme(s) for s in schemes)
    apps_dir = _xdg_applications_dir(home_dir)
    apps_dir.mkdir(parents=True, exist_ok=True)
    desktop_path = apps_dir / _DESKTOP_ENTRY_NAME
    exec_line = f"{_xdg_escape_exec(exe)} {_xdg_escape_exec(str(script))} %u"
    if any(ch in exec_line for ch in ("\r", "\n", "\0")):
        raise SchemeCaptureUnavailable("Invalid executable path for Linux desktop entry")
    mime_list = ";".join(f"x-scheme-handler/{s}" for s in clean_schemes) + ";"
    desktop_body = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={_DISPLAY_NAME}\n"
        f"Exec={exec_line}\n"
        "StartupNotify=false\n"
        "NoDisplay=true\n"
        "Terminal=false\n"
        f"MimeType={mime_list}\n"
    )
    state = _LinuxBinding(
        desktop_path, desktop_body,
        desktop_path.read_text("utf-8") if desktop_path.is_file() else None,
        clean_schemes,
        {path: path.read_text("utf-8") if path.is_file() else "" for path in _xdg_mimeapps_paths(home_dir)},
        (xdg_mime, gio),
        {scheme: _xdg_query_default(xdg_mime, gio, scheme) for scheme in clean_schemes},
    )
    try:
        atomic_write_text(desktop_path, desktop_body, mode=0o644)
        for scheme in clean_schemes:
            _xdg_set_default(xdg_mime, gio, _DESKTOP_ENTRY_NAME, scheme, home_dir=home_dir)
        _refresh_linux_desktop_caches(apps_dir)
        return state
    except BaseException:
        state.restore()
        raise


# ------------------------------------------------------------------ cross-platform controller


class SchemeCallbackCapture:
    """Register and poll a temporary cross-platform custom-scheme OAuth receiver."""

    def __init__(
        self,
        root: Path,
        *,
        redirect_uris: Sequence[str],
    ) -> None:
        self.root = Path(root).expanduser().absolute()
        self.redirect_uris = custom_scheme_redirect_uris(redirect_uris)
        self.schemes = tuple(
            dict.fromkeys(
                urlsplit(uri).scheme.lower()
                for uri in self.redirect_uris
                if urlsplit(uri).scheme
            )
        )
        self.inbox_dir = self.root / "inbox"
        self.session_file = self.root / "session.json"
        self.active = self.root / "active"
        self.prefixes_file = self.root / "prefixes.txt"
        self.bundle_id = _BUNDLE_PREFIX + hashlib.sha256(os.fsencode(self.root)).hexdigest()[:12]
        self._lock: Any = None
        self._backend = ""
        self._system: _LaunchServices | None = None
        self._previous_handlers: dict[str, str] = {}
        self._win_snapshots: dict[str, dict[str, Any]] = {}
        self._linux_state: _LinuxBinding | None = None
        self._mac_app: Path | None = None
        self._seen_files: set[str] = set()

    def _clear_inbox(self) -> None:
        self._seen_files.clear()
        if not self.inbox_dir.is_dir():
            return
        for entry in self.inbox_dir.iterdir():
            try:
                if entry.is_file() or entry.is_symlink():
                    entry.unlink(missing_ok=True)
            except OSError:
                pass

    def start(self) -> None:
        if self._lock is not None:
            raise SchemeCaptureUnavailable("This receiver is already active")
        if not self.schemes or not self.redirect_uris:
            raise SchemeCaptureUnavailable("No custom URL schemes configured for capture")
        plat = sys.platform.lower()
        if plat not in {"darwin", "win32"} and not plat.startswith("linux"):
            raise SchemeCaptureUnavailable(
                f"Custom URL scheme browser capture is unsupported on {sys.platform}"
            )
        if plat.startswith("linux") and not _is_desktop_session():
            raise SchemeCaptureUnavailable(
                "Custom URL scheme browser capture requires a local desktop session"
            )

        try:
            private_directory(self.root)
            private_directory(self.inbox_dir)
            self._lock = (self.root / "receiver.lock").open("a+b")
            if plat != "win32":
                os.fchmod(self._lock.fileno(), 0o600)
        except OSError as exc:
            if self._lock is not None:
                self._lock.close()
                self._lock = None
            raise SchemeCaptureUnavailable("Callback cache directory is not writable") from exc
        try:
            _lock_handle(self._lock)
        except OSError as exc:
            self._lock.close()
            self._lock = None
            if not isinstance(exc, BlockingIOError):
                raise SchemeCaptureUnavailable("Could not lock callback receiver") from exc
            raise SchemeCaptureUnavailable(
                "Another sign-in is already waiting for a custom-scheme browser callback"
            ) from None

        try:
            self._clear_inbox()
            self.session_file.unlink(missing_ok=True)
            self.active.unlink(missing_ok=True)
            self.prefixes_file.unlink(missing_ok=True)

            prefixes = _normalized_prefixes(self.redirect_uris)
            targets = _normalized_targets(self.redirect_uris)

            if plat == "darwin":
                self._backend = "darwin"
                self._system = _LaunchServices()
                self._previous_handlers = {
                    scheme: self._system.handler(scheme) for scheme in self.schemes
                }
                app = _mac_install_receiver(
                    self.root,
                    self.bundle_id,
                    self.session_file,
                    self.active,
                    self.prefixes_file,
                    self.inbox_dir,
                    self.schemes,
                )
                self._mac_app = app
                self._system.register(app)
                for scheme, previous in self._previous_handlers.items():
                    # With no prior default, register only. An explicit Launch
                    # Services preference cannot be reset to "no application".
                    if previous:
                        self._system.select(scheme, self.bundle_id)
            elif plat == "win32":
                if winreg is None:
                    raise SchemeCaptureUnavailable("Windows registry support is unavailable")
                self._backend = "win32"
                try:
                    exe = _python_receiver_executable()
                    script = _install_python_receiver(self.root, self.session_file)
                    command = f'"{exe}" "{script}" "%1"'
                except SchemeCaptureUnavailable:
                    wscript, vbs_script = _install_vbs_receiver(
                        self.root, self.active, self.prefixes_file, self.inbox_dir
                    )
                    command = f'"{wscript}" //B //Nologo "{vbs_script}" "%1"'
                self._win_snapshots = _winreg_register(
                    winreg, self.schemes, command, root_dir=self.root
                )
            else:
                self._backend = "linux"
                exe = _python_receiver_executable()
                script = _install_python_receiver(self.root, self.session_file)
                self._linux_state = _xdg_register(self.schemes, exe, script)

            session_doc = {
                "inbox_dir": str(self.inbox_dir),
                "targets": targets,
                "prefixes": prefixes,
                "started_at": time.time(),
            }
            atomic_write_text(self.prefixes_file, "\n".join(prefixes) + "\n")
            atomic_write_text(
                self.session_file, json.dumps(session_doc, ensure_ascii=False, separators=(",", ":"))
            )
            atomic_write_text(self.active, "active")
        except SchemeCaptureUnavailable:
            self.close()
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self.close()
            raise SchemeCaptureUnavailable("Could not initialize the URL callback receiver") from exc
        except Exception:
            self.close()
            raise

    def poll(self, validator: Callable[[str], str | None] | None = None) -> str | None:
        if self._lock is None or not self.session_file.is_file() or not self.inbox_dir.is_dir():
            return None
        try:
            entries = sorted(
                (p for p in self.inbox_dir.iterdir() if p.suffix == ".url" and p.is_file()),
                key=lambda p: p.stat().st_mtime_ns,
                reverse=True,
            )
        except OSError:
            return None
        for entry in entries:
            if entry.name in self._seen_files:
                continue
            try:
                if entry.stat().st_size > _MAX_CALLBACK_BYTES:
                    self._seen_files.add(entry.name)
                    continue
                value = entry.read_text("utf-8-sig").strip()
            except (OSError, UnicodeError):
                continue
            self._seen_files.add(entry.name)
            if not value:
                continue
            if validator is None:
                return value
            matched = validator(value)
            if matched:
                return matched
        return None

    def close(self) -> None:
        if self._lock is None:
            return
        try:
            for path in (self.active, self.session_file, self.prefixes_file):
                with suppress(OSError):
                    path.unlink(missing_ok=True)
            with suppress(OSError):
                self._clear_inbox()
            if self._backend == "darwin" and self._system is not None:
                for scheme, prev in self._previous_handlers.items():
                    with suppress(SchemeCaptureUnavailable, OSError):
                        if (prev and not prev.startswith("org.unidl.")
                                and self._system.handler(scheme) == self.bundle_id):
                            self._system.select(scheme, prev)
                if self._mac_app is not None and hasattr(self._system, "unregister"):
                    self._system.unregister(self._mac_app)
            elif self._backend == "win32" and winreg is not None and self._win_snapshots:
                _winreg_restore(winreg, self._win_snapshots)
            elif self._backend == "linux" and self._linux_state is not None:
                self._linux_state.restore()
        finally:
            self._backend = ""
            self._linux_state = self._mac_app = self._system = None
            self._previous_handlers.clear()
            self._win_snapshots.clear()
            lock, self._lock = self._lock, None
            try:
                _unlock_handle(lock)
            finally:
                lock.close()


__all__ = [
    "SchemeCallbackCapture",
    "SchemeCaptureUnavailable",
    "custom_scheme_redirect_uris",
    "default_scheme_cache_dir",
    "is_custom_callback_scheme",
]
