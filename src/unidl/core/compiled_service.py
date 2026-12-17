"""Registration support for source-free, compiled-only service packages."""

from __future__ import annotations

import importlib
import importlib.machinery
import importlib.util
import platform
import re
import sys
import sysconfig
import tomllib
from pathlib import Path
from typing import Any

from .service import Service, registry

_VERSION_RE = re.compile(r"\d+")
_CPYTHON_ABI_RE = re.compile(r"^(?:cpython|cp)[_-]?(\d+(?:\.\d+)?)$")
_ABI3_PATTERNS = (
    re.compile(r"^abi3(?:[_-]?(?:(?:cpython|cp|py)[_-]?)?(\d+(?:\.\d+)?))?$"),
    re.compile(r"^(?:cpython|cp|py)[_-]?(\d+(?:\.\d+)?)[_-]?abi3$"),
)


class CompiledServiceError(ImportError):
    """A compiled-only service package is invalid or cannot be loaded."""


def _is_free_threaded_runtime() -> bool:
    if sysconfig.get_config_var("Py_GIL_DISABLED"):
        return True
    return "t" in str(getattr(sys, "abiflags", "") or "")


def runtime_abi() -> str:
    tag = str(getattr(sys.implementation, "cache_tag", "") or "")
    if tag and _is_free_threaded_runtime() and not tag.lower().endswith("t"):
        return f"{tag}t"
    return tag


def runtime_platform() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower().replace("amd64", "x86_64")
    if system == "darwin":
        return f"macos-{machine}"
    if system == "windows":
        return f"windows-{machine}"
    if system == "linux":
        return f"linux-{machine}"
    return f"{system}-{machine}"


def _parse_py_version(raw: str) -> tuple[int, int] | None:
    text = raw.strip()
    if "." in text:
        parts = text.split(".")
        if len(parts) == 2 and all(part.isdecimal() for part in parts):
            return (int(parts[0]), int(parts[1]))
        return None
    if text.isdecimal() and len(text) >= 2:
        return (int(text[0]), int(text[1:]))
    return None


def _parse_standard_cpython_version(abi_tag: str) -> tuple[int, int] | None:
    match = _CPYTHON_ABI_RE.match(str(abi_tag or "").strip().lower())
    if not match:
        return None
    return _parse_py_version(match.group(1))


def _parse_abi3_min_version(candidate: object) -> tuple[int, int] | None:
    raw = str(candidate or "").strip().lower()
    if not raw:
        return None
    for pattern in _ABI3_PATTERNS:
        match = pattern.match(raw)
        if match:
            group = match.group(1)
            return (3, 2) if group is None else _parse_py_version(group)
    return None


def _abi_match_rank(current: str, candidate: object) -> int:
    value = str(candidate or "").strip().lower().replace("-", "")
    active = str(current or "").strip().lower().replace("-", "")
    if not value or not active:
        return 0
    # Hand-written manifests commonly use ``cp312`` while Python exposes
    # ``cpython-312`` as its cache tag. Accept both spellings (and the bare
    # version) without accepting a neighbouring ABI.
    version = active.removeprefix("cpython").removeprefix("python")
    if value in {active, version, f"cp{version}"}:
        return 2
    min_version = _parse_abi3_min_version(candidate)
    if min_version is None:
        return 0
    current_version = _parse_standard_cpython_version(current)
    if current_version is None:
        return 0
    if current_version[0] == min_version[0] == 3 and current_version >= min_version:
        return 1
    return 0


def _abi_matches(current: str, candidate: object) -> bool:
    return _abi_match_rank(current, candidate) > 0


def _platform_match_rank(current: str, candidate: object) -> int:
    value = str(candidate or "").strip().lower().replace("-", "_")
    active = str(current or "").strip().lower().replace("-", "_")
    if not value or not active:
        return 0
    if value.replace("amd64", "x86_64") == active.replace("amd64", "x86_64"):
        return 2
    if value == "any":
        return 1
    if value == "macos_universal2" and active.startswith("macos_"):
        return 1
    return 0


def _platform_matches(current: str, candidate: object) -> bool:
    return _platform_match_rank(current, candidate) > 0


def _version_tuple(value: object) -> tuple[int, ...]:
    return tuple(int(part) for part in _VERSION_RE.findall(str(value or ""))) or (0,)


def _compatibility_error(metadata: dict[str, Any]) -> str:
    abis = metadata.get("python_abis")
    platforms = metadata.get("platforms")
    if not isinstance(abis, (list, tuple)) or not abis:
        return "service.toml must declare python_abis"
    if not isinstance(platforms, (list, tuple)) or not platforms:
        return "service.toml must declare platforms"
    abi = runtime_abi()
    if not any(_abi_matches(abi, item) for item in abis):
        return f"Python ABI {abi or 'unknown'} is not supported"
    platform_tag = runtime_platform()
    if not any(_platform_matches(platform_tag, item) for item in platforms):
        return f"platform {platform_tag} is not supported"
    from .. import __version__ as unidl_version

    current = _version_tuple(unidl_version)
    minimum = metadata.get("min_unidl")
    maximum = metadata.get("max_unidl")
    if minimum and current < _version_tuple(minimum):
        return f"UniDL {unidl_version} is older than the required {minimum}"
    if maximum and current > _version_tuple(maximum):
        return f"UniDL {unidl_version} is newer than the supported {maximum}"
    return ""


def _manifest(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CompiledServiceError(f"could not read {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise CompiledServiceError(f"{path.name} must contain a TOML table")
    return data


def _variant_manifest(
    package: str,
    root_path: Path,
    root_metadata: dict[str, Any],
) -> tuple[str, Path, dict[str, Any]]:
    """Choose one ABI/platform bundle from a multi-variant service package."""

    raw_dir = str(root_metadata.get("variants_dir", "") or "").strip()
    if not raw_dir:
        return package, root_path, root_metadata
    variants_root = root_path.parent / raw_dir
    if not variants_root.is_dir():
        raise CompiledServiceError(f"compiled service variants directory is missing: {variants_root}")
    candidates: list[tuple[tuple[int, int], tuple[str, Path, dict[str, Any]]]] = []
    reasons: list[str] = []
    abi = runtime_abi()
    platform_tag = runtime_platform()
    for child in sorted(variants_root.iterdir(), key=lambda path: path.name.casefold()):
        if not child.is_dir() or not child.name.isidentifier():
            continue
        manifest = child / "service.toml"
        if not manifest.is_file():
            continue
        try:
            metadata = _manifest(manifest)
        except CompiledServiceError as exc:
            reasons.append(f"{child.name}: {exc}")
            continue
        if str(metadata.get("implementation", "")).strip().lower() != "compiled-only":
            reasons.append(f"{child.name}: not compiled-only")
            continue
        compatibility = _compatibility_error(metadata)
        if compatibility:
            reasons.append(f"{child.name}: {compatibility}")
            continue
        abi_rank = max((_abi_match_rank(abi, item) for item in metadata.get("python_abis", ())), default=0)
        platform_rank = max((_platform_match_rank(platform_tag, item) for item in metadata.get("platforms", ())), default=0)
        candidates.append(((abi_rank, platform_rank), (package, manifest, metadata)))
    if not candidates:
        detail = "; ".join(reasons[:4])
        suffix = f" ({detail})" if detail else ""
        raise CompiledServiceError(
            f"no compiled service variant matches Python ABI {runtime_abi() or 'unknown'} "
            f"and platform {runtime_platform()}{suffix}"
        )
    best_rank = max(rank for rank, _entry in candidates)
    best_candidates = [entry for rank, entry in candidates if rank == best_rank]
    if len(best_candidates) > 1:
        names = ", ".join(item[1].parent.name for item in best_candidates)
        raise CompiledServiceError(f"multiple compiled service variants match this runtime: {names}")
    return best_candidates[0]


def register_compiled_services(
    package: str,
    manifest_name: str = "service.toml",
    manifest_path: Path | None = None,
) -> tuple[type[Service], ...]:
    """Load and register classes from a compiled-only service package."""

    if manifest_path is None:
        package_module = __import__(package, fromlist=["__path__"])
        locations = list(getattr(package_module, "__path__", ()))
        if not locations:
            raise CompiledServiceError(f"compiled service package {package} has no filesystem path")
        manifest_path = Path(locations[0]) / manifest_name
    metadata = _manifest(Path(manifest_path))
    custom_license = metadata.get("custom_license", False)
    if not isinstance(custom_license, bool):
        raise CompiledServiceError("custom_license must be a boolean")
    if str(metadata.get("implementation", "")).strip().lower() != "compiled-only":
        raise CompiledServiceError("service.toml does not declare compiled-only")
    package, selected_manifest, metadata = _variant_manifest(package, Path(manifest_path), metadata)
    compatibility = "" if metadata.get("variants_dir") else _compatibility_error(metadata)
    if compatibility:
        raise CompiledServiceError(compatibility)
    module_name = str(metadata.get("module", "_service_native")).strip()
    entries = metadata.get("entry_classes", metadata.get("entry_class", ()))
    if isinstance(entries, str):
        entries = [entries]
    if not isinstance(entries, (list, tuple)) or not entries:
        raise CompiledServiceError("service.toml must declare entry_classes")
    module_name_full = f"{package}.{module_name}"
    variant_dir = selected_manifest.parent
    suffix_order = tuple(importlib.machinery.EXTENSION_SUFFIXES)
    ranked_extensions: dict[str, tuple[int, Path]] = {}
    for candidate_path in sorted(variant_dir.iterdir(), key=lambda path: path.name.casefold()):
        if not candidate_path.is_file():
            continue
        stem, dot, ext = candidate_path.name.partition(".")
        if not stem or not dot:
            continue
        suffix = f".{ext}"
        try:
            rank = suffix_order.index(suffix)
        except ValueError:
            continue
        existing_ext = ranked_extensions.get(stem)
        if existing_ext is None or rank < existing_ext[0]:
            ranked_extensions[stem] = (rank, candidate_path)
    extension_paths: dict[str, Path] = {stem: path for stem, (_rank, path) in ranked_extensions.items()}
    module_path = extension_paths.get(module_name)
    try:
        if module_path is not None:
            # A variant's extensions are loaded under canonical package names.
            # Importing them below ``variants.<name>`` would change relative
            # imports such as ``from .profiles import ...``. Load dependencies
            # first and the declared service module last.
            # A compiled-only directory may still contain a developer checkout's
            # ``__init__.py``. Never execute that source package: compiled-only
            # registration must be source-independent. Install a namespace
            # package pointing at the selected bundle directory instead.
            package_spec = importlib.machinery.ModuleSpec(package, loader=None, is_package=True)
            # The selected manifest lives inside the ABI/platform variant.
            # Point the namespace package at that directory, rather than the
            # root service directory.  This matters on Windows where a
            # compiled module's relative imports are resolved by the package
            # search path as well as by sys.modules (Prime Video imports the
            # sibling ``profiles`` extension from ``_service_native``).
            package_spec.submodule_search_locations = [str(variant_dir)]
            package_module = importlib.util.module_from_spec(package_spec)
            sys.modules[package] = package_module
            module: Any | None = None
            load_order = sorted(
                extension_paths,
                key=lambda stem: (stem == module_name, stem == "api", stem),
            )
            for stem in load_order:
                full_name = f"{package}.{stem}"
                loaded = sys.modules.get(full_name)
                if loaded is None:
                    extension_path = extension_paths[stem]
                    spec = importlib.util.spec_from_file_location(full_name, extension_path)
                    if spec is None or spec.loader is None:
                        raise CompiledServiceError(f"compiled module {full_name} is unavailable")
                    loaded = importlib.util.module_from_spec(spec)
                    sys.modules[full_name] = loaded
                    spec.loader.exec_module(loaded)
                setattr(package_module, stem, loaded)
                if stem == module_name:
                    module = loaded
            if module is None:
                raise CompiledServiceError(f"compiled module {module_name_full} is unavailable")
        else:
            module = importlib.import_module(module_name_full)
    except Exception as exc:
        raise CompiledServiceError(f"compiled module {module_name_full} is unavailable: {exc}") from exc
    origin = str(getattr(module, "__file__", "") or "")
    if not any(origin.endswith(suffix) for suffix in importlib.machinery.EXTENSION_SUFFIXES):
        raise CompiledServiceError(f"compiled module {package}.{module_name} is not a Python extension")
    registered: list[type[Service]] = []
    manifest_id = str(metadata.get("id", "") or "").strip().lower()
    manifest_name_value = str(metadata.get("name", "") or "").strip()
    for raw_name in entries:
        name = str(raw_name or "").strip()
        candidate = getattr(module, name, None)
        if not isinstance(candidate, type) or not issubclass(candidate, Service):
            raise CompiledServiceError(f"compiled module does not export Service {name!r}")
        service_id = str(getattr(candidate, "ID", "") or "").strip().lower()
        service_name = str(getattr(candidate, "NAME", "") or "").strip()
        if not service_id or not service_name or (manifest_id and service_id != manifest_id):
            raise CompiledServiceError("compiled Service identity does not match service.toml")
        if manifest_name_value and service_name != manifest_name_value:
            raise CompiledServiceError("compiled Service name does not match service.toml")
        if custom_license:
            candidate.CUSTOM_LICENSE = True
        existing = registry.get(service_id)
        if existing is not None and existing is not candidate:
            raise CompiledServiceError(f"service id {service_id!r} is already registered")
        if existing is None:
            registry.register(candidate)
        registered.append(candidate)
    if not registered:
        raise CompiledServiceError("compiled-only package exported no Service")
    # Keep the package-level import contract available for source-free bundles:
    # ``from unidl.services.<id> import ServiceClass`` should work just as it
    # does for a source-backed service.  The extension itself remains loaded
    # under its canonical private module name so relative imports keep working.
    try:
        package_module = importlib.import_module(package)
        package_module.__dict__.update(
            {
                name: value
                for name, value in vars(module).items()
                if name not in {"__name__", "__package__", "__loader__", "__spec__", "__file__", "__builtins__"}
            }
        )
        for candidate in registered:
            setattr(package_module, candidate.__name__, candidate)
        exported = list(getattr(package_module, "__all__", ()))
        for candidate in registered:
            if candidate.__name__ not in exported:
                exported.append(candidate.__name__)
        package_module.__all__ = exported
        package_module.__unidl_service_root__ = Path(manifest_path).parent
    except Exception as exc:
        raise CompiledServiceError(f"compiled service package {package} is unavailable: {exc}") from exc
    return tuple(registered)


__all__ = ["CompiledServiceError", "register_compiled_services", "runtime_abi", "runtime_platform"]
