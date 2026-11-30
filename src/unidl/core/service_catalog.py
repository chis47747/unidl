"""Service source discovery and user-controlled registration state.

Service modules still own their normal :class:`~unidl.core.service.Service`
registration.  This module only discovers the metadata needed by the TUI and
stores which already-imported services are enabled for a user.  In particular,
it never imports a service while the registration dialog is open: registering
code that needs a restart is deliberately a persistent, atomic choice.
"""

from __future__ import annotations

import ast
import logging
import os
import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import exports
from .settings import SettingsStore

GLOBAL_SCOPE = "@global"
REGISTERED_KEY = "registered_services"
HOME_KEY = "home_services"
REGISTRATION_STATE_VERSION_KEY = "registration_state_version"
REGISTRATION_STATE_VERSION = 2
SOURCE_IMPLEMENTATION = "source"
COMPILED_ONLY_IMPLEMENTATION = "compiled-only"
SUPPORTED_IMPLEMENTATIONS = frozenset({SOURCE_IMPLEMENTATION, COMPILED_ONLY_IMPLEMENTATION})

# A cheap textual gate avoids compiling large API/helper modules that cannot
# contain a service declaration.  ``__init__.py`` and the conventional
# ``service.py`` are always parsed so multiline base lists remain supported.
_SERVICE_CLASS_HINT = re.compile(
    r"^\s*class\s+\w+\s*\([^)]*\b(?:[A-Za-z_]\w*)?Service\b[^)]*\)", re.MULTILINE
)
_DISCOVERY_CACHE: dict[Path, tuple[tuple[tuple[str, int, int], ...], tuple[ServiceSource, ...]]] = {}
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ServiceSource:
    """Metadata read from one service package without executing its code."""

    service_id: str
    name: str
    package: str
    path: Path
    implementation: str = SOURCE_IMPLEMENTATION
    module: str = ""
    manifest: Path | None = None
    error: str = ""


def source_root() -> Path:
    """The package's ``services`` directory in a checkout or installation."""

    return Path(__file__).resolve().parents[1] / "services"


def user_service_root(home: Path | None = None) -> Path:
    """The writable service directory shared by pip and source installs.

    A pip installation and an editable checkout have different package paths.
    Keeping user-supplied services under the runtime state home gives both
    launchers one stable location and avoids asking Windows users to write into
    ``site-packages``.
    """
    if home is None:
        home = Path(os.environ.get("UNIDL_HOME", Path.home() / ".unidl"))
    return Path(home).expanduser() / "services"


def service_roots(
    home: Path | None = None,
    *,
    config: Any = None,
    repo_specs: list[Any] | tuple[Any, ...] | None = None,
) -> list[Path]:
    """Return package, checkout and user service roots in precedence order."""
    roots = [source_root()]
    configured = os.environ.get("UNIDL_SERVICES", "")
    if configured:
        roots.extend(Path(item).expanduser() for item in configured.split(os.pathsep) if item.strip())
    cwd = Path.cwd()
    roots.extend((cwd / "src" / "unidl" / "services", cwd / "services"))
    roots.append(user_service_root(home))
    from .service_repo import configured_repo_specs, service_repo_roots

    specs = list(repo_specs) if repo_specs is not None else configured_repo_specs(config)
    roots.extend(service_repo_roots(home, specs=specs))
    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        absolute = Path(os.path.abspath(root))
        key = str(absolute).casefold()
        if key not in seen:
            seen.add(key)
            unique.append(absolute)
    return unique


def _manifest_metadata(path: Path, package_name: str) -> ServiceSource:
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, ValueError):
        return ServiceSource(
            package_name.lower(), package_name, package_name, path,
            manifest=path, error="Cannot read or parse service.toml.",
        )
    raw_id, raw_name = data.get("id"), data.get("name")
    raw_implementation = data.get("implementation", SOURCE_IMPLEMENTATION)
    service_id = raw_id.strip().lower() if isinstance(raw_id, str) else ""
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    implementation = raw_implementation.strip().lower() if isinstance(raw_implementation, str) else ""
    valid_id = re.fullmatch(r"[a-z0-9][a-z0-9_-]*", service_id)
    if not valid_id or not name or implementation not in SUPPORTED_IMPLEMENTATIONS:
        return ServiceSource(
            service_id if valid_id else package_name.lower(), name or package_name, package_name, path,
            manifest=path, error="Invalid id, name or implementation in service.toml.",
        )
    return ServiceSource(
        service_id,
        name,
        package_name,
        path,
        implementation=implementation,
        module=str(data.get("module", "") or "").strip(),
        manifest=path,
    )


def _literal_string(node: ast.AST | None) -> str:
    try:
        value = ast.literal_eval(node) if node is not None else ""
    except (ValueError, TypeError, SyntaxError):
        return ""
    return str(value).strip() if isinstance(value, str) else ""


def _class_metadata(tree: ast.AST) -> list[tuple[str, str]]:
    """Return every statically-declared service identity in *tree*.

    A module may contain more than one registered service (for example a
    shared API module with several brand subclasses).  Returning a list keeps
    discovery lossless; classes whose identity is assigned in
    ``__init_subclass__`` are intentionally left for the registry fallback in
    the TUI.
    """
    found: list[tuple[str, str]] = []
    # Service declarations are module-level classes.  Walking every expression
    # in large API/helper modules made startup disproportionately expensive;
    # inspecting the module body retains all native declarations while avoiding
    # millions of AST node visits.
    for node in getattr(tree, "body", ()):
        if not isinstance(node, ast.ClassDef):
            continue
        bases = []
        for base in node.bases:
            if isinstance(base, ast.Name):
                bases.append(base.id)
            elif isinstance(base, ast.Attribute):
                bases.append(base.attr)
        if not any(base == "Service" or base.endswith("Service") for base in bases):
            continue
        values: dict[str, str] = {}
        for statement in node.body:
            if isinstance(statement, ast.Assign):
                targets = statement.targets
            elif isinstance(statement, ast.AnnAssign):
                targets = [statement.target]
            else:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id in {"ID", "NAME"}:
                    values[target.id] = _literal_string(
                        statement.value if isinstance(statement, ast.Assign) else statement.value
                    )
        service_id = values.get("ID", "").lower()
        name = values.get("NAME", "")
        if service_id and name:
            pair = (service_id, name)
            if pair not in found:
                found.append(pair)
    return found


def _safe_glob(directory: Path, pattern: str) -> tuple[Path, ...]:
    """Expand one service package glob without letting a denied child abort discovery."""
    try:
        return tuple(directory.glob(pattern))
    except OSError as exc:
        _LOG.warning(
            "Skipping inaccessible service package %s (%s)",
            directory,
            exc.strerror or type(exc).__name__,
        )
        return ()


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists() or path.is_symlink()
    except OSError:
        return False


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _discover_sources_in_root(directory: Path) -> list[ServiceSource]:
    """Read one service root without importing its packages."""

    try:
        is_directory = directory.is_dir()
    except OSError as exc:
        _LOG.warning(
            "Skipping inaccessible service directory %s (%s)",
            directory,
            exc.strerror or type(exc).__name__,
        )
        return []
    if not is_directory:
        return []
    # ``load_all`` discovers once before Textual starts; the registration screen
    # asks for the same catalog again. Reuse it when source mtimes/sizes are
    # unchanged, while still noticing a newly added or edited service package.
    signature_parts: list[tuple[str, int, int]] = []
    try:
        entries = sorted(directory.iterdir(), key=lambda path: path.name.casefold())
    except OSError:
        return []
    for entry in entries:
        if entry.name.startswith("_") or entry.name.casefold() == "example":
            continue
        try:
            stat = entry.stat()
        except OSError:
            continue
        try:
            is_dir = entry.is_dir()
            is_file = entry.is_file()
        except OSError:
            continue
        if is_dir:
            signature_parts.append((str(entry), stat.st_mtime_ns, stat.st_size))
            candidates = _safe_glob(entry, "*.py")
            candidates += _safe_glob(entry, "*.so") + _safe_glob(entry, "*.pyd")
            manifest = entry / "service.toml"
            try:
                manifest_stat = manifest.lstat()
            except OSError:
                pass
            else:
                signature_parts.append((str(manifest), manifest_stat.st_mtime_ns, manifest_stat.st_size))
        elif is_file and entry.suffix.casefold() == ".py":
            signature_parts.append((str(entry), stat.st_mtime_ns, stat.st_size))
            candidates = (entry,)
        else:
            continue
        for path in candidates:
            try:
                child = path.stat()
            except OSError:
                continue
            signature_parts.append((str(path), child.st_mtime_ns, child.st_size))
    signature = tuple(signature_parts)
    cached = _DISCOVERY_CACHE.get(directory)
    if cached is not None and cached[0] == signature:
        return list(cached[1])
    found: dict[str, ServiceSource] = {}
    for package in entries:
        # Native services are normally packages, but a single ``foo.py`` file
        # is also a valid and useful extension shape. Treat both identically;
        # ``__init__.py`` and private helpers remain excluded.
        if package.name.startswith("_") or package.name.casefold() == "example":
            continue
        try:
            is_dir = package.is_dir()
            is_file = package.is_file()
        except OSError:
            continue
        if is_dir:
            package_name = package.name
            files = sorted(_safe_glob(package, "*.py"), key=lambda path: path.name.casefold())
            manifest = package / "service.toml"
        elif is_file and package.suffix.casefold() == ".py":
            package_name = package.stem
            files = [package]
            manifest = None
        else:
            continue
        if manifest is not None and _safe_exists(manifest):
            metadata = _manifest_metadata(manifest, package_name)
            found.setdefault(metadata.service_id, metadata)
            if metadata.error or metadata.implementation == COMPILED_ONLY_IMPLEMENTATION:
                continue
        elif manifest is not None and (
            _safe_is_dir(package / "variants")
            or any(_safe_glob(package, "_service_native.*.so"))
            or any(_safe_glob(package, "_service_native*.pyd"))
            or _safe_is_file(package / "_service_native.so")
        ):
            # A damaged compiled-only installation must not run an adjacent
            # source checkout merely because its manifest is missing.
            metadata = ServiceSource(
                package_name.lower(), package_name, package_name, package,
                manifest=manifest, error="Compiled service package is missing service.toml.",
            )
            found.setdefault(metadata.service_id, metadata)
            continue
        for path in files:
            try:
                source = path.read_text("utf-8")
                if (
                    path.name not in {"__init__.py", "service.py"}
                    and not _SERVICE_CLASS_HINT.search(source)
                ):
                    continue
                tree = ast.parse(source, filename=str(path))
            except (OSError, SyntaxError, UnicodeError):
                continue
            for service_id, name in _class_metadata(tree):
                found.setdefault(service_id, ServiceSource(service_id, name, package_name, path))
    result = tuple(sorted(found.values(), key=lambda item: item.name.casefold()))
    _DISCOVERY_CACHE[directory] = (signature, result)
    return list(result)


def discover_sources(
    root: Path | None = None,
    *,
    home: Path | None = None,
    config: Any = None,
    repo_specs: list[Any] | tuple[Any, ...] | None = None,
) -> list[ServiceSource]:
    """Read service metadata from all supported install roots.

    Passing ``root`` keeps the isolated test/development behaviour.  The normal
    path merges the active package directory with an optional explicit root,
    source checkouts and the writable user service directory; package-root
    entries win when an id is duplicated.
    """
    roots = [Path(root)] if root is not None else service_roots(home, config=config, repo_specs=repo_specs)
    found: dict[str, ServiceSource] = {}
    seen_packages: set[str] = set()
    for directory in roots:
        sources = _discover_sources_in_root(directory)
        for source in sources:
            if source.package not in seen_packages:
                found.setdefault(source.service_id, source)
        seen_packages.update(source.package for source in sources)
    return sorted(found.values(), key=lambda item: item.name.casefold())


def merge_registry_sources(
    sources: Iterable[ServiceSource], services: Iterable[type[Any]], root: Path | None = None
) -> list[ServiceSource]:
    """Add already-loaded services that cannot be identified by AST alone.

    Some shared service bases assign ``ID``/``NAME`` in ``__init_subclass__``;
    those values do not exist as literals in the source file.  The registry is
    authoritative after startup, so use it only as a metadata fallback while
    retaining the no-import behaviour of :func:`discover_sources`.
    """
    directory = Path(root) if root is not None else source_root()
    merged = {source.service_id: source for source in sources}
    for service in services:
        service_id = str(getattr(service, "ID", "") or "").strip().lower()
        name = str(getattr(service, "NAME", "") or "").strip()
        if not service_id or not name or service_id in merged:
            continue
        module = str(getattr(service, "__module__", "") or "")
        relative = module.removeprefix("unidl.services.")
        parts = relative.split(".") if relative else []
        package = parts[0] if parts else service_id
        module_path = (
            directory / Path(*parts).with_suffix(".py")
            if parts
            else directory / package / "__init__.py"
        )
        if len(parts) == 1:
            module_path = directory / package / "__init__.py"
        merged[service_id] = ServiceSource(service_id, name, package, module_path)
    return sorted(merged.values(), key=lambda item: item.name.casefold())


def _ids(value: Any) -> list[str]:
    if isinstance(value, str):
        values: Iterable[Any] = value.replace("\n", ",").split(",")
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = value
    else:
        values = ()
    result: list[str] = []
    for item in values:
        service_id = str(item or "").strip().lower()
        if service_id and service_id not in result:
            result.append(service_id)
    return result


def _stored_ids(store: SettingsStore, key: str) -> tuple[list[str], bool]:
    values = store.values_for(GLOBAL_SCOPE)
    return _ids(values.get(key)), key in values


def _backup_ids(store: SettingsStore, key: str) -> list[str]:
    """Read one registration list from the atomic settings backup, if valid."""
    try:
        backup = store._read(store.backup_path)  # type: ignore[attr-defined]
    except (OSError, AttributeError):
        return []
    values = backup.get(GLOBAL_SCOPE, {}) if isinstance(backup, dict) else {}
    return _ids(values.get(key)) if isinstance(values, dict) else []


def ensure_state(store: SettingsStore, service_ids: Iterable[str]) -> tuple[set[str], set[str]]:
    """Initialize or sanitize registration/home selections.

    Existing installs have no registration keys yet. Treat all currently loaded
    services as registered once, preserving the pre-2.0.6 experience. Future
    service packages are then absent from the persisted list until explicitly
    registered in the TUI. Once a user registers an ID, keep it even when the
    package is temporarily unavailable; discovery is allowed to recover later.
    """

    available = {str(value).strip().lower() for value in service_ids if str(value).strip()}
    registered, had_registered = _stored_ids(store, REGISTERED_KEY)
    home, had_home = _stored_ids(store, HOME_KEY)
    state_version = store.values_for(GLOBAL_SCOPE).get(REGISTRATION_STATE_VERSION_KEY)
    changed = False
    # UniDL 2.0.6–2.3.0 could overwrite a valid list with [] when discovery
    # returned no classes. Recover that state once from the atomic backup.
    if had_registered and not registered and state_version is None:
        recovered = _backup_ids(store, REGISTERED_KEY)
        if recovered:
            registered = recovered
            store.put(GLOBAL_SCOPE, REGISTERED_KEY, registered)
            changed = True
        if had_home and not home:
            recovered_home = _backup_ids(store, HOME_KEY)
            if recovered_home:
                home = recovered_home
                store.put(GLOBAL_SCOPE, HOME_KEY, home)
                changed = True
    if not had_registered:
        # A first launch with no discoverable packages is not evidence that the
        # user wants an empty registration list. Leave the key absent until a
        # real package scan succeeds; otherwise a transient install/path issue
        # becomes indistinguishable from an intentional reset.
        if available:
            registered = sorted(available)
            store.put(GLOBAL_SCOPE, REGISTERED_KEY, registered)
            changed = True
    else:
        # Keep registered IDs even when a service root is temporarily missing
        # or a package failed to load during startup. Registration is a user
        # choice, not a mirror of this launch's discovery result; pruning
        # against ``available`` made a transient empty scan unregister every
        # service and forced the user through the manager again.
        clean = list(dict.fromkeys(registered))
        if clean != registered:
            registered = clean
            store.put(GLOBAL_SCOPE, REGISTERED_KEY, registered)
            changed = True
    if not had_home:
        if registered:
            home = list(registered)
            store.put(GLOBAL_SCOPE, HOME_KEY, home)
            changed = True
    else:
        clean_home = sorted(set(home) & set(registered))
        if clean_home != sorted(home):
            home = clean_home
            store.put(GLOBAL_SCOPE, HOME_KEY, home)
            changed = True
    if (available or had_registered or had_home) and state_version != REGISTRATION_STATE_VERSION:
        store.put(GLOBAL_SCOPE, REGISTRATION_STATE_VERSION_KEY, REGISTRATION_STATE_VERSION)
        changed = True
    if changed:
        store.save()
    return set(registered), set(home)


def registered_ids(store: SettingsStore) -> set[str]:
    return set(_stored_ids(store, REGISTERED_KEY)[0])


def home_ids(store: SettingsStore) -> set[str]:
    return set(_stored_ids(store, HOME_KEY)[0])


def update_registration(store: SettingsStore, service_id: str, enabled: bool) -> None:
    """Persist one service registration without changing other global settings."""

    current = registered_ids(store)
    service_id = str(service_id or "").strip().lower()
    if enabled:
        current.add(service_id)
    else:
        current.discard(service_id)
    store.put(GLOBAL_SCOPE, REGISTERED_KEY, sorted(current))
    store.put(GLOBAL_SCOPE, REGISTRATION_STATE_VERSION_KEY, REGISTRATION_STATE_VERSION)
    home = home_ids(store)
    if enabled:
        home.add(service_id)
    else:
        home.discard(service_id)
    store.put(GLOBAL_SCOPE, HOME_KEY, sorted(home))
    store.save()


def update_home(store: SettingsStore, service_ids: Iterable[str]) -> None:
    """Persist the selected homepage services, constrained to registrations."""

    registered = registered_ids(store)
    chosen = {str(value).strip().lower() for value in service_ids if str(value).strip()}
    store.put(GLOBAL_SCOPE, HOME_KEY, sorted(chosen & registered))
    store.put(GLOBAL_SCOPE, REGISTRATION_STATE_VERSION_KEY, REGISTRATION_STATE_VERSION)
    store.save()


def export_manifest_type(store: SettingsStore, service_id: str) -> str:
    """The native export representation selected for one service."""
    value = store.values_for(str(service_id or "").strip().lower()).get(
        exports.EXPORT_MANIFEST_TYPE_KEY
    )
    return exports.normalize_manifest_type(value)


def update_export_manifest_type(
    store: SettingsStore,
    service_id: str,
    value: Any,
) -> None:
    """Persist one service's native export representation immediately."""
    service_id = str(service_id or "").strip().lower()
    if not service_id:
        raise ValueError("a service id is required")
    store.put(
        service_id,
        exports.EXPORT_MANIFEST_TYPE_KEY,
        exports.normalize_manifest_type(value),
    )
    store.save()


__all__ = [
    "HOME_KEY",
    "REGISTRATION_STATE_VERSION",
    "REGISTRATION_STATE_VERSION_KEY",
    "COMPILED_ONLY_IMPLEMENTATION",
    "REGISTERED_KEY",
    "SOURCE_IMPLEMENTATION",
    "ServiceSource",
    "SUPPORTED_IMPLEMENTATIONS",
    "discover_sources",
    "merge_registry_sources",
    "service_roots",
    "ensure_state",
    "export_manifest_type",
    "home_ids",
    "registered_ids",
    "source_root",
    "user_service_root",
    "update_home",
    "update_export_manifest_type",
    "update_registration",
]
