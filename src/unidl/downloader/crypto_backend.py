"""Optional Rust/PyO3 crypto kernel loader, status inspector, downloader, and builder."""

from __future__ import annotations

import hashlib
import hmac
import importlib
import importlib.util
import inspect
import json
import os
import platform
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

DECRYPTER_MODES: tuple[str, str] = ("python", "rust")
RUST_EXTENSION_BASENAME = "_unidl_crypto"
RUST_CRYPTO_API_VERSION = 2
_REQUIRED_KERNEL_FUNCTIONS = (
    "decrypt_cbcs_pattern_inplace",
    "decrypt_cenc_traf_inplace",
    "decrypt_sm4_nal_batch",
    "decrypt_bbts_sparse_payload",
)
PREBUILT_RELEASE_REPO = "chis47747/unidl"
PREBUILT_CHECKSUMS_FILENAME = "unidl_crypto-SHA256SUMS.txt"
_MAX_CHECKSUMS_BYTES = 64 * 1024
_MAX_BINARY_DOWNLOAD_BYTES = 16 * 1024 * 1024

_LOAD_LOCK = threading.Lock()
_CACHED_MODULE: Any | None = None
_CACHED_LOADED = False
_CACHED_ERROR: str | None = None
_CACHED_STATUS: RustCryptoStatus | None = None
_PROJECT_HOME: Path | None = None


class CryptoBackendError(RuntimeError):
    """Raised when the explicitly selected crypto acceleration backend cannot run."""


@dataclass(frozen=True, slots=True)
class RustCryptoStatus:
    """Point-in-time availability and capabilities of the optional Rust kernel."""

    available: bool
    version: str | None = None
    threads: int = 0
    aes_hw: bool = False
    features: tuple[str, ...] = ()
    extension_path: Path | None = None
    error: str | None = None
    crate_dir: Path | None = None
    cargo_path: str | None = None
    prebuilt_asset: str | None = None

    @property
    def can_build(self) -> bool:
        return self.crate_dir is not None and self.cargo_path is not None

    @property
    def can_install(self) -> bool:
        return self.prebuilt_asset is not None or self.can_build


def normalize_decrypter_mode(value: str | None) -> Literal["python", "rust"]:
    """Map CLI and settings values onto the active decryption backend."""
    cleaned = str(value or "").strip().lower()
    if cleaned == "rust":
        return "rust"
    return "python"


def use_rust_decrypter(decrypter: str | None) -> bool:
    """Return True when the caller explicitly requested Rust acceleration."""
    return normalize_decrypter_mode(decrypter) == "rust"


def runtime_crypto_platform() -> str | None:
    """Return the prebuilt release target tag for this OS/CPU, or None if unsupported."""
    system = platform.system().lower()
    machine = platform.machine().lower()
    if system == "darwin":
        if machine in {"arm64", "aarch64"}:
            return "macos-arm64"
        if machine in {"x86_64", "amd64"}:
            return "macos-x86_64"
    elif system == "linux":
        if machine in {"x86_64", "amd64"}:
            return "linux-x86_64"
        if machine in {"aarch64", "arm64"}:
            return "linux-arm64"
    elif system == "windows" or os.name == "nt":
        if machine in {"amd64", "x86_64"}:
            return "windows-amd64"
        if machine in {"arm64", "aarch64"}:
            return "windows-arm64"
    return None


def prebuilt_asset_filename(target: str | None = None) -> str | None:
    """Return the flat GitHub Release asset name for the given or current platform."""
    resolved = target or runtime_crypto_platform()
    if not resolved:
        return None
    suffix = ".pyd" if resolved.startswith("windows-") else ".abi3.so"
    return f"unidl_crypto-{resolved}{suffix}"


def _abi3_runtime_error() -> str | None:
    if getattr(sys.implementation, "name", "") != "cpython":
        return f"requires CPython >= 3.11 (running {getattr(sys.implementation, 'name', 'unknown')})"
    if tuple(sys.version_info[:2]) < (3, 11):
        return f"requires CPython >= 3.11 (running {sys.version_info.major}.{sys.version_info.minor})"
    if sysconfig.get_config_var("Py_GIL_DISABLED") or "t" in str(getattr(sys, "abiflags", "") or ""):
        return "free-threaded Python (GIL disabled) is not compatible with standard abi3 extensions"
    return None


def configure_crypto_home(project_home: str | Path | None) -> Path:
    """Register the active UniDL home directory so ``binaries/`` is used for the Rust kernel."""
    global _PROJECT_HOME
    if project_home is None or not str(project_home).strip():
        _PROJECT_HOME = None
    else:
        _PROJECT_HOME = Path(project_home).expanduser()
    return user_crypto_install_dir()


def _source_checkout_root() -> Path | None:
    try:
        root = Path(__file__).resolve().parents[3]
    except IndexError:
        return None
    if (root / "pyproject.toml").is_file() and (
        root / "src" / "unidl" / "downloader" / "crypto_backend.py"
    ).is_file():
        return root
    return None


def legacy_user_crypto_install_dir() -> Path:
    """Return the legacy OS user-data directory kept as a read-only compatibility fallback."""
    tag = runtime_crypto_platform() or f"{platform.system().lower()}-{platform.machine().lower()}"
    if os.name == "nt" or platform.system().lower().startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "unidl" / "crypto" / tag
    xdg = str(os.environ.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        return Path(xdg).expanduser() / "unidl" / "crypto" / tag
    return Path.home() / ".local" / "share" / "unidl" / "crypto" / tag


def user_crypto_install_dir() -> Path:
    """Return the user-writable directory storing the optional Rust crypto kernel.

    Defaults to UniDL's own ``binaries/`` directory so auto-installed and
    manually dropped prebuilt binaries live alongside ``ffmpeg`` and ``mkvmerge``.
    """
    override = str(os.environ.get("UNIDL_CRYPTO_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    if _PROJECT_HOME is not None and _PROJECT_HOME.exists():
        return _PROJECT_HOME / "binaries"
    env_home = str(os.environ.get("UNIDL_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser() / "binaries"
    checkout = _source_checkout_root()
    if checkout is not None:
        return checkout / "binaries"
    cwd_bin = Path.cwd() / "binaries"
    if cwd_bin.is_dir():
        return cwd_bin
    return Path.home() / ".unidl" / "binaries"


def _accepted_extension_filenames() -> tuple[str, ...]:
    """Return accepted extension filenames in priority order for the current platform."""
    names: list[str] = [target_extension_filename()]
    asset = prebuilt_asset_filename()
    if asset and asset not in names:
        names.append(asset)
    if not (os.name == "nt" or platform.system().lower().startswith("win")):
        plain_so = f"{RUST_EXTENSION_BASENAME}.so"
        if plain_so not in names:
            names.append(plain_so)
    return tuple(names)


def crypto_search_directories() -> tuple[Path, ...]:
    """Return directories searched for the Rust crypto kernel in priority order."""
    override = str(os.environ.get("UNIDL_CRYPTO_DIR") or "").strip()
    if override:
        return (Path(override).expanduser(),)
    raw: list[Path] = [user_crypto_install_dir()]
    if _PROJECT_HOME is not None and _PROJECT_HOME.exists():
        raw.append(_PROJECT_HOME / "binaries")
    env_home = str(os.environ.get("UNIDL_HOME") or "").strip()
    if env_home:
        raw.append(Path(env_home).expanduser() / "binaries")
    raw.append(Path.cwd() / "binaries")
    checkout = _source_checkout_root()
    if checkout is not None:
        raw.append(checkout / "binaries")
    raw.append(Path.home() / ".unidl" / "binaries")
    raw.append(legacy_user_crypto_install_dir())
    deduped: list[Path] = []
    seen: set[str] = set()
    for directory in raw:
        try:
            key = os.path.normcase(str(directory.resolve()))
        except OSError:
            key = os.path.normcase(str(directory.absolute()))
        if key not in seen:
            seen.add(key)
            deduped.append(directory)
    return tuple(deduped)


def rust_crate_dir() -> Path | None:
    """Locate the bundled rust/unidl_crypto Cargo workspace if present."""
    downloader_dir = Path(__file__).resolve().parent
    candidates = [
        downloader_dir.parents[2] / "rust" / "unidl_crypto",
        downloader_dir.parents[3] / "rust" / "unidl_crypto" if len(downloader_dir.parents) > 3 else None,
        Path.cwd() / "rust" / "unidl_crypto",
    ]
    for candidate in candidates:
        if candidate is not None and (candidate / "Cargo.toml").is_file():
            return candidate
    return None


def compiled_extension_candidates() -> list[Path]:
    """Return existing native extension artifacts across UniDL binaries, legacy cache, and package dirs."""
    found: list[Path] = []
    seen: set[str] = set()
    package_dir = Path(__file__).resolve().parent
    accepted = _accepted_extension_filenames()
    for directory in (*crypto_search_directories(), package_dir):
        if not directory.is_dir():
            continue
        direct = [directory / name for name in accepted if (directory / name).is_file()]
        globs = [
            *sorted(directory.glob(f"{RUST_EXTENSION_BASENAME}*.so")),
            *sorted(directory.glob(f"{RUST_EXTENSION_BASENAME}*.pyd")),
        ]
        for candidate in (*direct, *globs):
            key = os.path.normcase(str(candidate))
            if key not in seen:
                seen.add(key)
                found.append(candidate)
    return found


def find_cargo_binary() -> str | None:
    """Find cargo in PATH or the default ~/.cargo/bin toolchain location."""
    found = shutil.which("cargo")
    if found:
        return found
    home_cargo = Path.home() / ".cargo" / "bin" / ("cargo.exe" if os.name == "nt" else "cargo")
    if home_cargo.is_file():
        return str(home_cargo)
    return None


def target_extension_filename() -> str:
    """Return the platform-specific Python abi3 extension filename."""
    if os.name == "nt" or platform.system().lower().startswith("win"):
        return f"{RUST_EXTENSION_BASENAME}.pyd"
    return f"{RUST_EXTENSION_BASENAME}.abi3.so"


def _cargo_cdylib_filename() -> str:
    system = platform.system().lower()
    if system == "darwin":
        return f"lib{RUST_EXTENSION_BASENAME}.dylib"
    if os.name == "nt" or system.startswith("win"):
        return f"{RUST_EXTENSION_BASENAME}.dll"
    return f"lib{RUST_EXTENSION_BASENAME}.so"


def _find_extension_file() -> Path | None:
    """Find the highest-priority platform-matching kernel file on disk, activating staged updates."""
    target_name = target_extension_filename()
    accepted = _accepted_extension_filenames()
    for directory in crypto_search_directories():
        _activate_pending_kernel(directory / target_name)
        for filename in accepted:
            candidate = directory / filename
            if candidate.is_file():
                return candidate
    return None


def _import_extension_module() -> Any:
    abi_err = _abi3_runtime_error()
    if abi_err:
        raise ImportError(abi_err)
    package = __package__ or "unidl.downloader"
    fullname = f"{package}.{RUST_EXTENSION_BASENAME}"
    if fullname in sys.modules:
        return sys.modules[fullname]
    user_ext = _find_extension_file()
    if user_ext is None:
        return importlib.import_module(f".{RUST_EXTENSION_BASENAME}", package=package)
    spec = importlib.util.spec_from_file_location(fullname, user_ext)
    if spec is None or spec.loader is None:
        raise ImportError(f"could not create module spec for {user_ext}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _kernel_info(module)
    sys.modules[fullname] = module
    return module


def _kernel_info(module: Any) -> dict[str, Any]:
    info = module.info()
    if not isinstance(info, dict) or info.get("api_version") != RUST_CRYPTO_API_VERSION:
        raise ImportError("Rust crypto kernel API is incompatible; install a matching kernel and restart UniDL")
    if not all(callable(getattr(module, name, None)) for name in _REQUIRED_KERNEL_FUNCTIONS):
        raise ImportError("Rust crypto kernel is missing required functions")
    if not isinstance(info.get("version"), str) or type(info.get("threads")) is not int:
        raise ImportError("invalid Rust crypto kernel metadata")
    return info


def _pending_kernel_path(dest: Path) -> Path:
    return dest.with_name(f".pending-{dest.name}")


def _activate_pending_kernel(dest: Path) -> bool:
    """Promote an already-verified update before the process imports the kernel."""
    try:
        _pending_kernel_path(dest).replace(dest)
    except (FileNotFoundError, PermissionError):
        return False
    return True


def rust_kernel_install_path() -> Path:
    dest = user_crypto_install_dir() / target_extension_filename()
    pending = _pending_kernel_path(dest)
    return pending if pending.is_file() else dest


def load_rust_kernel(*, refresh: bool = False) -> Any | None:
    """Import and cache the optional PyO3 crypto extension, returning None if absent."""
    global _CACHED_MODULE, _CACHED_LOADED, _CACHED_ERROR
    with _LOAD_LOCK:
        if _CACHED_LOADED and not refresh:
            return _CACHED_MODULE
        if _CACHED_MODULE is not None and not refresh:
            return _CACHED_MODULE
        if refresh:
            importlib.invalidate_caches()
        try:
            module = _import_extension_module()
            _kernel_info(module)
        except Exception as exc:  # pragma: no cover - tested via monkeypatch/real import
            _CACHED_MODULE = None
            _CACHED_LOADED = True
            _CACHED_ERROR = str(exc) or type(exc).__name__
            return None
        _CACHED_MODULE = module
        _CACHED_LOADED = True
        _CACHED_ERROR = None
        return module


def require_rust_kernel() -> Any:
    """Return the loaded Rust crypto extension or raise an actionable CryptoBackendError."""
    module = load_rust_kernel()
    if module is not None:
        return module
    reason = _CACHED_ERROR or "extension module not installed"
    raise CryptoBackendError(
        f"Python + Rust decryption was selected, but the Rust kernel ({RUST_EXTENSION_BASENAME}) "
        f"is unavailable ({reason}). Install it in Readiness → Tools & setup or switch "
        "Settings → Download behavior → Decrypter to Built-in Python."
    )


def inspect_rust_crypto(*, use_cache: bool = True) -> RustCryptoStatus:
    """Return structured availability and capability information for UI and diagnostics."""
    global _CACHED_STATUS
    if use_cache and _CACHED_STATUS is not None:
        return _CACHED_STATUS

    crate = rust_crate_dir()
    cargo = find_cargo_binary()
    prebuilt = prebuilt_asset_filename() if _abi3_runtime_error() is None else None
    candidates = compiled_extension_candidates()
    ext_path = candidates[0] if candidates else None
    module = load_rust_kernel(refresh=not use_cache)
    if module is None:
        status = RustCryptoStatus(
            available=False,
            extension_path=ext_path,
            error=_CACHED_ERROR or "not installed",
            crate_dir=crate,
            cargo_path=cargo,
            prebuilt_asset=prebuilt,
        )
    else:
        raw_info = module.info()
        module_file = getattr(module, "__file__", None)
        resolved_ext = Path(module_file) if module_file else ext_path
        status = RustCryptoStatus(
            available=True,
            version=str(raw_info.get("version") or "0.1.0"),
            threads=int(raw_info.get("threads") or 0),
            aes_hw=bool(raw_info.get("aes_hw", False)),
            features=tuple(str(item) for item in raw_info.get("features") or ()),
            extension_path=resolved_ext,
            error=None,
            crate_dir=crate,
            cargo_path=cargo,
            prebuilt_asset=prebuilt,
        )
    _CACHED_STATUS = status
    return status


def reset_rust_crypto_cache() -> None:
    """Clear cached kernel load/status state (intended for tests or post-build refresh)."""
    global _CACHED_MODULE, _CACHED_LOADED, _CACHED_ERROR, _CACHED_STATUS
    with _LOAD_LOCK:
        _CACHED_MODULE = None
        _CACHED_LOADED = False
        _CACHED_ERROR = None
        _CACHED_STATUS = None


def _current_unidl_version() -> str:
    try:
        from .. import __version__ as unidl_version

        return str(unidl_version or "").strip().lstrip("vV")
    except Exception:
        return ""


def _release_base_urls(*, version: str | None = None, base_url: str | None = None) -> list[str]:
    override = str(base_url or os.environ.get("UNIDL_CRYPTO_RELEASE_URL") or "").strip()
    if override:
        return [override.rstrip("/")]
    urls: list[str] = []
    ver = str(version or _current_unidl_version() or "").strip().lstrip("vV")
    if ver:
        urls.append(f"https://github.com/{PREBUILT_RELEASE_REPO}/releases/download/v{ver}")
    urls.append(f"https://github.com/{PREBUILT_RELEASE_REPO}/releases/latest/download")
    return urls


def _validate_download_url(url: str) -> str:
    parsed = urlsplit(str(url or "").strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https" and host:
        return url
    if scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}:
        return url
    raise ValueError(f"Rust crypto download URL must use HTTPS (got {parsed.scheme or 'unknown'}://)")


def _fetch_bytes(url: str, *, timeout: float, max_bytes: int) -> bytes:
    _validate_download_url(url)
    ver = _current_unidl_version() or "0"
    request = Request(
        url,
        headers={
            "Accept": "application/octet-stream",
            "User-Agent": f"UniDL/{ver} rust-crypto-fetch",
        },
    )
    with urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed HTTPS release URLs or explicit override
        payload = response.read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise ValueError(f"download exceeded maximum allowed size ({max_bytes} bytes)")
    return payload


def _parse_sha256sums(text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        parts = cleaned.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0].strip().lower(), parts[1].strip().lstrip("*")
        if len(digest) == 64 and all(ch in "0123456789abcdef" for ch in digest):
            parsed[Path(name).name] = digest
    return parsed


def _probe_staged_kernel(path: Path, *, timeout: float) -> dict[str, Any]:
    # A fresh process verifies the exact binary, without sys.modules, package
    # search priority, or the OS native loader reusing an already-loaded image.
    script = """
import importlib.util
import json
import sys

name, path, api, *functions = sys.argv[1:]
spec = importlib.util.spec_from_file_location(name, path)
if spec is None or spec.loader is None:
    raise ImportError("cannot load the staged Rust kernel")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
info = module.info()
if not isinstance(info, dict) or info.get("api_version") != int(api):
    raise ImportError("incompatible Rust crypto kernel API")
if not all(callable(getattr(module, name, None)) for name in functions):
    raise ImportError("Rust crypto kernel is missing required functions")
print(json.dumps(info))
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script, RUST_EXTENSION_BASENAME, str(path.resolve()),
         str(RUST_CRYPTO_API_VERSION), *_REQUIRED_KERNEL_FUNCTIONS],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode:
        details = proc.stderr.strip().splitlines()
        raise ValueError(details[-1] if details else f"probe exited with status {proc.returncode}")
    info = json.loads(proc.stdout)
    if not isinstance(info.get("version"), str) or type(info.get("threads")) is not int:
        raise ValueError("invalid Rust crypto kernel metadata")
    return info


def _stage_rust_kernel(
    target_dir: Path,
    write_artifact: Callable[[Path], Any],
    *,
    label: str,
    timeout: float,
) -> tuple[bool, str]:
    filename = target_extension_filename()
    dest_path = target_dir / filename
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".unidl_crypto.", dir=target_dir) as staged_dir:
            path = Path(staged_dir) / filename
            write_artifact(path)
            path.chmod(0o755)
            try:
                info = _probe_staged_kernel(path, timeout=min(timeout, 30.0))
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                return False, f"{label} could not be loaded ({exc}); existing installation was kept"
            # Windows can lock the active native library until the last user of
            # it exits. Keep the verified replacement beside it in that case.
            path.replace(_pending_kernel_path(dest_path))
            promoted = _activate_pending_kernel(dest_path)
    except OSError as exc:
        return False, f"failed to install {dest_path}: {exc}"

    fullname = f"{__package__}.{RUST_EXTENSION_BASENAME}"
    restart = fullname in sys.modules
    importlib.invalidate_caches()
    reset_rust_crypto_cache()
    detail = f"{label} v{info['version']} ({info['threads']} threads)"
    if not promoted:
        detail += "; update staged, close all UniDL sessions and restart to activate it"
    elif restart:
        detail += "; restart UniDL to use the installed kernel"
    return True, detail


def download_rust_kernel(
    *,
    version: str | None = None,
    base_url: str | None = None,
    dest_dir: Path | None = None,
    timeout: float = 60.0,
) -> tuple[bool, str]:
    """Download, SHA-256 verify, and install the prebuilt abi3 Rust kernel from GitHub Releases."""
    abi_err = _abi3_runtime_error()
    if abi_err:
        return False, f"cannot install prebuilt _unidl_crypto: {abi_err}"
    asset_name = prebuilt_asset_filename()
    if asset_name is None:
        return (
            False,
            f"no prebuilt _unidl_crypto binary is published for {platform.system()}/{platform.machine()}",
        )

    urls = _release_base_urls(version=version, base_url=base_url)
    last_error = "release asset unavailable"
    expected_sha = ""
    chosen_base = ""
    for candidate_base in urls:
        sums_url = f"{candidate_base}/{PREBUILT_CHECKSUMS_FILENAME}"
        try:
            raw_sums = _fetch_bytes(sums_url, timeout=timeout, max_bytes=_MAX_CHECKSUMS_BYTES)
        except HTTPError as exc:
            last_error = f"HTTP {exc.code} fetching {PREBUILT_CHECKSUMS_FILENAME}"
            if exc.code == 404:
                continue
            return False, f"failed to download {PREBUILT_CHECKSUMS_FILENAME}: {last_error}"
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            last_error = str(exc) or type(exc).__name__
            return False, f"failed to download {PREBUILT_CHECKSUMS_FILENAME}: {last_error}"

        checksums = _parse_sha256sums(raw_sums.decode("utf-8", errors="replace"))
        digest = checksums.get(asset_name)
        if not digest:
            last_error = f"{asset_name} was not listed in {PREBUILT_CHECKSUMS_FILENAME}"
            continue
        expected_sha = digest
        chosen_base = candidate_base
        break

    if not expected_sha or not chosen_base:
        return False, f"prebuilt {asset_name} not found in GitHub Releases ({last_error})"

    asset_url = f"{chosen_base}/{asset_name}"
    try:
        payload = _fetch_bytes(asset_url, timeout=timeout, max_bytes=_MAX_BINARY_DOWNLOAD_BYTES)
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        return False, f"failed to download {asset_name}: {exc}"

    actual_sha = hashlib.sha256(payload).hexdigest().lower()
    if not hmac.compare_digest(actual_sha, expected_sha):
        return (
            False,
            f"SHA-256 mismatch for {asset_name} (expected {expected_sha[:12]}…, got {actual_sha[:12]}…)",
        )

    return _stage_rust_kernel(
        dest_dir if dest_dir is not None else user_crypto_install_dir(),
        lambda path: path.write_bytes(payload),
        label=f"downloaded {asset_name}",
        timeout=timeout,
    )


def _invoke_cargo_runner(
    runner: Callable[..., subprocess.CompletedProcess[str]],
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    try:
        sig = inspect.signature(runner)
    except (TypeError, ValueError):
        return runner(argv)
    params = sig.parameters
    has_var_kw = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())
    kwargs: dict[str, Any] = {}
    if has_var_kw or "cwd" in params:
        kwargs["cwd"] = str(cwd)
    if has_var_kw or "env" in params:
        kwargs["env"] = env
    return runner(argv, **kwargs)


def build_rust_kernel(
    *,
    timeout: float = 300.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[bool, str]:
    """Compile rust/unidl_crypto with Cargo and stage the extension atomically."""
    crate = rust_crate_dir()
    if crate is None:
        return False, "rust/unidl_crypto source crate was not found alongside this installation."
    cargo = find_cargo_binary()
    if not cargo and runner is None:
        return False, "cargo was not found in PATH or ~/.cargo/bin. Install Rust (rustup) first."

    manifest = crate / "Cargo.toml"
    env = os.environ.copy()
    if cargo:
        cargo_bin_dir = str(Path(cargo).resolve().parent)
        if cargo_bin_dir not in (env.get("PATH") or "").split(os.pathsep):
            env["PATH"] = f"{cargo_bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env.setdefault("PYO3_PYTHON", sys.executable)

    argv = [cargo or "cargo", "build", "--release", "--locked", "--manifest-path", str(manifest)]
    try:
        if runner is not None:
            proc = _invoke_cargo_runner(runner, argv, cwd=crate, env=env)
        else:
            proc = subprocess.run(
                argv,
                cwd=str(crate),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"cargo build failed: {exc}"

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        tail = detail.splitlines()[-1] if detail else f"exit {proc.returncode}"
        return False, f"cargo build failed: {tail}"

    built = crate / "target" / "release" / _cargo_cdylib_filename()
    if not built.is_file():
        return False, f"cargo build succeeded but expected library was missing: {built}"

    return _stage_rust_kernel(
        user_crypto_install_dir(),
        lambda path: shutil.copyfile(built, path),
        label=f"built {target_extension_filename()}",
        timeout=timeout,
    )


def install_rust_kernel(
    *,
    prefer_download: bool = True,
    timeout: float = 300.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[bool, str]:
    """Install _unidl_crypto by downloading the verified prebuilt binary, falling back to Cargo."""
    if runner is not None:
        return build_rust_kernel(timeout=timeout, runner=runner)
    download_error = ""
    if prefer_download and prebuilt_asset_filename() is not None and _abi3_runtime_error() is None:
        ok, detail = download_rust_kernel(timeout=min(timeout, 60.0))
        if ok:
            return True, detail
        download_error = detail
    if rust_crate_dir() is not None and find_cargo_binary() is not None:
        ok, detail = build_rust_kernel(timeout=timeout)
        if ok:
            return True, detail
        if download_error:
            return False, f"{download_error}; Cargo fallback failed: {detail}"
        return False, detail
    if download_error:
        return False, download_error
    return build_rust_kernel(timeout=timeout)
