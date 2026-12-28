"""Runtime settings.

Two tiers, deliberately kept apart:

* **service settings** - each service's own vocabulary (for example a
  provider's manifest profile or market selector).
  Declared by the service, only meaningful while that service is active, and
  they usually change *which manifest you get*.
* **track settings** - one shared vocabulary for every service
  (resolution / codec / range / audio / subs). Applied *after* the manifest is
  parsed, against the real ladder.

Both live in the same store and are editable from the TUI at any time, so a
change takes effect on the next request without restarting.

Static things (CDM paths, credentials) do **not** belong here - they live in
``unidl.yaml``.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from dataclasses import replace as field_replace
from pathlib import Path
from typing import Any

# Imported rather than restated: the default region list belongs to the JustWatch
# code, and two copies of it would drift apart.
from . import cdmrules, naming
from .justwatch import DEFAULT_REGIONS as _JUSTWATCH_DEFAULT_REGIONS
from .secureio import atomic_write_text, locked_path, private_file


@dataclass
class Option:
    value: Any
    label: str = ""
    help: str = ""
    # In a multi-select, this choice cannot coexist with other options.
    exclusive: bool = False

    def display(self) -> str:
        return self.label or str(self.value)


@dataclass
class Setting:
    key: str
    label: str
    kind: str = "choice"  # choice | bool | text | int | multi | vaults | action
    options: list[Option] = field(default_factory=list)
    default: Any = None
    help: str = ""
    #: changing this invalidates the cached session/login for the service
    resets_session: bool = False
    #: edit this with a dedicated screen instead of the generic list. ``"cdm"``,
    #: or ``"cdm:<system>"`` to restrict it to one system's devices. The options
    #: are still filled in, so the current value has a label and a check can read
    #: what was on offer without opening anything.
    picker: str = ""
    #: Runtime settings can remain addressable for compatibility while a unified
    #: editor owns their visible UI. Vault policy is the current example: its
    #: switches and target lists are one coherent decision rather than unrelated
    #: rows scattered through the settings screen.
    visible: bool = True
    #: Until explicitly saved, use the parent value instead of the local default.
    inherit_global: bool = False

    def option_labels(self) -> list[str]:
        return [o.display() for o in self.options]

    def coerce(self, value: Any) -> Any:
        if self.key == "title_delay":
            from .title_delay import normalize_title_delay

            try:
                return normalize_title_delay(value)
            except ValueError:
                return normalize_title_delay(self.default)
        if self.key in {"default_audio", "default_subtitle"}:
            from ..downloader.mux_audio import normalize_default_audio
            from ..downloader.mux_subtitle import normalize_default_subtitle

            return (
                normalize_default_audio(value)
                if self.key == "default_audio"
                else normalize_default_subtitle(value)
            )
        if self.kind == "bool":
            if isinstance(value, str):
                return value.strip().lower() in {"1", "true", "yes", "on"}
            return bool(value)
        if self.kind == "int":
            try:
                return int(value)
            except (TypeError, ValueError):
                return self.default
        if self.kind == "multi":
            # Multi-valued service settings are persisted as a tuple so callers
            # never have to guess whether a YAML/string/list representation was
            # loaded.  A comma/newline separated string remains convenient for
            # headless config and the TUI editor supplies a list/tuple directly.
            if isinstance(value, str):
                values = [part.strip() for part in value.replace("\n", ",").split(",")]
            elif isinstance(value, (list, tuple, set, frozenset)):
                values = list(value)
            else:
                values = [] if value in (None, "") else [value]
            allowed = {option.value for option in self.options}
            result = []
            for item in values:
                if item in allowed and item not in result:
                    result.append(item)
            if len(result) > 1:
                exclusive = {option.value for option in self.options if option.exclusive}
                result = [item for item in result if item not in exclusive] or result[:1]
            return tuple(result)
        if self.kind == "choice" and self.options and not self.picker:
            # Not for a picker-backed choice. Its options are a snapshot of what
            # existed when the service was built, while the picker reads the folder
            # live - so a device dropped in five minutes ago was offered, accepted,
            # and then coerced back to "" on the way into the store, silently.
            allowed = {o.value for o in self.options}
            return value if value in allowed else self.default
        return value


def _choice(
    key: str,
    label: str,
    options: list[tuple[Any, str]],
    default: Any,
    help: str = "",
    picker: str = "",
    visible: bool = True,
) -> Setting:
    return Setting(
        key=key,
        label=label,
        kind="choice",
        options=[Option(v, lbl) for v, lbl in options],
        default=default,
        help=help,
        picker=picker,
        visible=visible,
    )


def multi_choice_setting(
    key: str,
    label: str,
    options: list[tuple[Any, str]],
    default: tuple[Any, ...] = (),
    help: str = "",
    *,
    resets_session: bool = False,
) -> Setting:
    """Declare a service-owned multi-select API/profile setting.

    This is intended for facts a service sends to its playback API (several
    resolutions or profiles), not for UniDL's shared output-track selector.
    """
    return Setting(
        key=key,
        label=label,
        kind="multi",
        options=[Option(value, option_label) for value, option_label in options],
        default=tuple(default),
        help=help,
        resets_session=resets_session,
    )


#: how each audio container is described, for the ones UniDL knows about
_AUDIO_LABELS = {
    "mp3": "MP3 320 Kbps",
    "flac": "FLAC (lossless)",
    "alac": "ALAC in M4A (lossless)",
    "m4a": "M4A / AAC",
    "opus": "Opus",
    "wav": "WAV (uncompressed)",
}


def _audio_format_setting() -> Setting:
    """Audio container, offering exactly what this UniDL build can produce.

    Read from unidl.downloader rather than listed here, so the day it learns FLAC the
    option appears without a change on this side - and, more importantly, an
    option that cannot work never appears at all.
    """
    try:
        from unidl.downloader import api

        supported = [name for name in api.audio_formats() if name]
    except Exception:  # a broken or older UniDL must not stop the app starting
        supported = ["mp3"]

    options: list[tuple[Any, str]] = [("source", "Keep the original, do not re-encode")]
    options += [(name, _AUDIO_LABELS.get(name, name.upper())) for name in supported]
    return _choice(
        "audio_format",
        "Audio-only format",
        options,
        "mp3" if "mp3" in supported else "source",
        "Applies to audio-only titles - radio, podcasts - and is ignored for "
        "anything with a picture. Re-encoding also writes ID3 tags and cover art.",
    )


def _drm_system_setting(
    system_ids: list[str] | None = None,
    *,
    inheritable: bool = False,
    visible: bool = True,
) -> Setting:
    """The DRM system choice, built from whichever systems are registered.

    Two callers, one shape. The app-wide setting offers everything installed; a
    service that can use more than one system gets its own copy offering only
    those, plus an "app-wide setting" entry - because "this service always needs
    PlayReady" and "I generally prefer PlayReady" are different statements and
    the second should not have to be repeated per service.
    """
    from .drm import all_systems, get, register_custom_remote

    if system_ids:
        systems = []
        for sid in system_ids:
            found = get(sid)
            if found is None and str(sid or "").strip():
                found = register_custom_remote(str(sid))
            if found is not None:
                systems.append(found)
    else:
        systems = [s for s in all_systems() if s.requires_device]
    options: list[tuple[Any, str]] = []
    if inheritable:
        options.append(("", "Use the app-wide setting"))
    options += [(system.id, system.option_label()) for system in systems]
    default = "" if inheritable else (systems[0].id if systems else "widevine")
    help_text = (
        "Which system to use where a service offers more than one. Only affects "
        "this service."
        if inheritable
        else "Which CDM to use when a service offers a choice. Each system needs "
        "its own library and its own device file; one that is not installed says so."
    )
    return _choice("drm_system", "DRM system", options, default, help_text, visible=visible)


def drm_system_setting(system_ids: list[str]) -> Setting:
    """A service's own DRM choice, offering only the systems it supports."""
    return _drm_system_setting(system_ids, inheritable=True)


def proxy_setting() -> Setting:
    """A service's own proxy, overriding the app-wide one.

    Its own ``Setting`` object rather than the app-wide one, which is what puts it
    in this service's section of the screen and what lets empty mean "no opinion
    here" - :meth:`Settings.inherited` then falls through to the app-wide value.
    Per service because a proxy is usually needed for *one* geofenced service, and
    routing the rest of the catalogue through it is slower and, for a service that
    checks where the account signed in from, wrong.
    """
    return Setting(
        "proxy",
        "Proxy",
        "text",
        default="",
        help="Empty means whatever is set app-wide - including nothing, which is "
        "the default. A name from the `proxies` section of unidl.yaml, or a full "
        "URI. Applies to this service's API calls, its license request, the "
        "manifest and the download.",
    )


def cookie_profile_setting(
    service_id: str,
    config: Any = None,
    legacy_ids: tuple[str, ...] | list[str] = (),
) -> Setting:
    """The browser-cookie file this service is allowed to use.

    Values are profile names, not paths. Options come only from direct ``.txt``
    files under ``<cookies>/<service id>/``; this keeps a service setting from
    becoming a general-purpose path field capable of reaching another account.
    The empty value selects this service's ``default.txt``.
    """
    options = [
        Option(
            "",
            "Automatic · default.txt",
        )
    ]
    folder = None
    if config is not None:
        from .cookies import CookieStore

        store = CookieStore(config.paths.cookies)
        folder = store.root / service_id
        paths = []
        for name in (service_id, *legacy_ids):
            paths.extend(store.profile_files(name))
        seen_profiles: set[str] = set()
        for path in paths:
            if path.stem in seen_profiles:
                continue
            seen_profiles.add(path.stem)
            options.append(Option(path.stem, path.name))
    where = str(folder) if folder is not None else f"<cookies>/{service_id}"
    return Setting(
        key="cookie_profile",
        label="Browser cookie file",
        kind="choice",
        options=options,
        default="",
        help=(
            f"Only direct .txt files in {where} are offered. A named selection "
            "uses that exact file with no fallback to another account. Automatic "
            "uses default.txt in the same service folder. Reopen the service after "
            "changing this if it already "
            "created an API session."
        ),
        # The picker marker keeps a persisted file name visible even if that file
        # is temporarily absent; coercing it to automatic could sign into a
        # different account without saying so.
        picker="cookie",
    )


def _device_choices(system_id: str, config: Any) -> list[tuple[Any, str]]:
    """Every CDM that could answer ``system_id`` - local files and remote ones.

    Read from the live config rather than listed here, for the same reason the DRM
    choice is read from the registry: a device that is not installed must not be
    offered, and one that was dropped into the folder five minutes ago must be.
    Remote CDMs sit in the same list because "which CDM does this service use" is
    one question, and splitting it into "local or remote" and then "which"
    produces two settings that can disagree.
    """
    # Devices named in unidl.yaml belong in this list even when they live outside
    # the search paths, and one name means one row: both facts live in
    # `cdmrules.known_devices`, because the rules screen has to see exactly the
    # devices this list offers or a rule could name something unpickable.
    choices: list[tuple[Any, str]] = []
    for device in cdmrules.known_devices(config):
        if system_id and device.system != system_id:
            continue
        # the folder is left out on purpose: names are unique in this list, so it
        # would only lengthen a row that has to fit next to a setting's label. A
        # remote one still says so, because that changes where the license goes.
        remote = f"remote · {device.where}" if device.is_remote else ""
        bits = (device.name, device.display_level, remote)
        choices.append((device.name, "  ".join(b for b in bits if b)))
    return choices


def _cdm_device_setting(system_id: str, label: str, config: Any) -> Setting:
    options: list[tuple[Any, str]] = [("", "Use the app-wide choice")]
    found = _device_choices(system_id, config)
    options += found
    help_text = (
        "Which CDM this service uses. Only affects this service: every other one "
        "keeps following the app-wide choice - ^o on the main screen, or "
        "cdm.default in unidl.yaml - and empty here means exactly that, no opinion, "
        "so turning this on for one service never has to be undone for the rest. "
        "Remote CDMs are listed next to the local device files; picking one sends "
        "the challenge to that server instead of using a device on this machine."
    )
    if system_id and not found:
        help_text += (
            f" Nothing was found for {system_id} under the CDM search paths, so "
            "there is nothing to choose here yet."
        )
    return _choice(
        # not `cdm_device`: the main screen's picker already stores the app-wide
        # choice under that key, and two settings with one name that mean different
        # things in different scopes is a bug waiting for a reader to trip over
        f"cdm_{system_id}" if system_id else "cdm_any",
        label,
        options,
        "",
        help_text,
        # the real picker, with its search box: there are over a hundred device
        # files on this machine and a flat option list is not a way to choose one
        picker=f"cdm:{system_id}" if system_id else "cdm",
    )


def custom_drm_backend_setting(system_ids: list[str], config: Any = None) -> Setting:
    """Per-service Custom Remote DRM (URDP v1) server selection."""
    from .custom_remote_drm import configured_custom_drm_servers

    options: list[tuple[Any, str]] = [
        ("auto", "Auto (Remote UniDL Cloud / default)"),
    ]
    seen: set[str] = {"auto"}
    for srv in configured_custom_drm_servers(config):
        if any(srv.supports_system(sid) for sid in system_ids):
            key = srv.id
            if key not in seen:
                seen.add(key)
                label = f"{srv.name} ({', '.join(srv.systems) or 'all'})"
                options.append((key, label))
    sys_names = ", ".join(s.upper() for s in system_ids)
    return _choice(
        "custom_drm_backend",
        "Custom Remote DRM",
        options,
        "auto",
        f"Which URDP v1 server handles {sys_names} for this service. "
        "Auto uses Remote UniDL Cloud (zero local protocol logic or cert cache); "
        "self-hosted servers can be added under Remote Resources -> Custom DRMs.",
    )


def cdm_device_settings(system_ids: list[str] | None = None, config: Any = None) -> list[Setting]:
    """A service's own CDM / Custom Remote DRM settings per declared DRM system."""
    from .drm import get, register_custom_remote

    systems = []
    for sid in system_ids or []:
        found = get(sid)
        if found is None and str(sid or "").strip():
            found = register_custom_remote(str(sid))
        if found is not None:
            systems.append(found)
    if not systems:
        return [_cdm_device_setting("", "CDM device", config)]
    return [
        _cdm_device_setting(system.id, f"{system.label} CDM", config)
        for system in systems
        if system.requires_device
    ]


def live_settings() -> list[Setting]:
    """How this service's live channels are recorded.

    Only given to services that declare ``SUPPORTS_LIVE``. A recording length on a
    service that has no live streams is a setting that can be changed and never
    read, and the whole point of the per-service section is that everything in it
    does something.

    Length is per service rather than app-wide because it is a property of what is
    being recorded: a football match, a news channel and a radio station want three
    different numbers, and having to re-type one before every run is how a recording
    ends up truncated.
    """
    return [
        Setting(
            key="live_record_limit",
            label="Live recording length",
            kind="text",
            default="00:00:00",
            help="How long a recording runs before UniDL stops it: HH:MM:SS, or "
            "seconds, or 1h20m. The default 00:00:00 means no length limit: keep "
            "recording until Stop, Back or Esc. This is the default offered after "
            "final track selection and the value used by headless runs; one "
            "interactive recording can override it.",
        ),
        Setting(
            key="live_replay",
            label="Offer the replay window",
            kind="bool",
            default=False,
            help="Many live streams keep the last stretch available to rewind into - "
            "a replay or DVR window. This chooses the default after final track "
            "selection. When enabled, the delivery screen measures the selected "
            "tracks and offers three choices: capture the current replay window, "
            "start at its beginning and continue past the live edge, or choose a "
            "bounded range inside it. The window is measured only after the "
            "manifest has been read.",
        ),
    ]


def cdm_choice(settings: Settings, system: str = "") -> str:
    """The CDM this scope's own settings name, or "" when they name none.

    The system-specific key first, then the system-less one, so a service that
    declares its systems and one that does not are read the same way by callers
    that only know they want "this service's device".
    """
    keys = [f"cdm_{system.strip().lower()}"] if system else []
    keys.append("cdm_any")
    for key in keys:
        if key in settings.spec_by_key:
            value = str(settings.get(key) or "").strip()
            if value:
                return value
    return ""


#: Reserved store key for app-wide settings.
GLOBAL_SCOPE = "@global"


def _vault_target_settings(config: Any = None) -> list[Setting]:
    """Build the multi-vault settings from the current YAML entries."""
    from . import vaults

    descriptors = vaults.configured_vaults(config) if config is not None else []
    all_options = [
        Option(
            descriptor.name,
            f"{descriptor.name} · {'remote' if descriptor.remote else 'local'}"
            + (" · disabled" if not descriptor.enabled else ""),
        )
        for descriptor in descriptors
    ]
    writable_options = [
        option
        for option, descriptor in zip(all_options, descriptors, strict=True)
        if descriptor.writable
    ]
    searchable_descriptors = [descriptor for descriptor in descriptors if descriptor.searchable]
    searchable_options = [
        Option(
            descriptor.name,
            f"{descriptor.name} · {'remote key search' if descriptor.remote else 'local'}"
            + (" · disabled" if not descriptor.enabled else ""),
        )
        for descriptor in searchable_descriptors
    ]
    default_search_targets = vaults.serialize_targets(
        tuple(
            descriptor.name
            for descriptor in searchable_descriptors
            if not descriptor.remote and descriptor.enabled
        )
    )
    return [
        Setting(
            "vault_read_targets",
            "Vaults used for key lookup",
            kind="vaults",
            options=all_options,
            default="",
            picker="vaults:read",
            visible=False,
            help=(
                "Choose one or more configured vaults. Empty means all vaults in the "
                "local/remote categories enabled above; use the explicit empty "
                "selection to disable every destination. Read-only remote vaults "
                "remain available here."
            ),
        ),
        Setting(
            "vault_search_targets",
            "Search vaults",
            kind="vaults",
            options=searchable_options,
            default=default_search_targets,
            picker="vaults:search",
            visible=False,
            help=(
                "Choose local and explicitly searchable remote vaults. Local keys "
                "appear immediately; remote keys are queried only after you select "
                "Search remote vault from the results. Empty selection turns vault "
                "search off."
            ),
        ),
        Setting(
            "vault_write_targets",
            "Vaults receiving acquired keys",
            kind="vaults",
            options=writable_options,
            default="",
            picker="vaults:write",
            visible=False,
            help=(
                "Choose one or more writable vaults for license, rotation and "
                "manual keys. Empty means all writable configured vaults; a remote "
                "vault is still subject to the remote-vault safety switch during "
                "automatic playback."
            ),
        ),
    ]


def license_action_setting(*, custom: bool = False, visible: bool = True) -> Setting:
    options = [
        Option("before", "License before final track selection"),
        Option("after", "License after final track selection"),
    ]
    if custom:
        options.append(Option("custom", "Custom license"))
    return Setting(
        "license_action", "License action", options=options,
        default="custom" if custom else "before", visible=visible,
        inherit_global=True,
        help=(
            "Before: use the default Widevine PSSH or the full PlayReady inventory. "
            "After: query vaults and license only final selected encrypted tracks. "
            "Custom: let the service choose its license plan, when supported."
        ),
    )


def license_action(settings: Any, service: Any = None) -> str:
    """Read the new policy while accepting legacy settings/dictionary callers."""
    default = "custom" if getattr(service, "CUSTOM_LICENSE", False) else "before"
    value = settings.get("license_action") if settings is not None else None
    if value is None and settings is not None:
        old = settings.get("license_after_tracks")
        if old is not None:
            enabled = old.strip().lower() in {"true", "yes", "1", "on"} if isinstance(old, str) else bool(old)
            value = "after" if enabled else "before"
    action = str(value or default).strip().lower()
    if action == "custom" and not getattr(service, "CUSTOM_LICENSE", False):
        return "before"
    return action if action in {"before", "after", "custom"} else default


def service_license_settings(config: Any = None, *, custom_license: bool = False) -> list[Setting]:
    """Per-service metadata, probing, licensing and vault policy settings."""
    targets = _vault_target_settings(config)
    by_key = {spec.key: spec for spec in targets}
    read_targets = field_replace(
        by_key["vault_read_targets"], visible=True, inherit_global=True
    )
    write_targets = field_replace(
        by_key["vault_write_targets"], visible=True, inherit_global=True
    )
    return [
        Setting(
            "fetch_chapters",
            "Fetch chapter metadata",
            "bool",
            default=True,
            inherit_global=True,
            help=(
                "When enabled, this service may request optional chapter metadata. "
                "When disabled, its optional chapter endpoints and fields are skipped; "
                "a chapter failure never stops playback or downloading."
            ),
        ),
        Setting(
            "fetch_attachments",
            "Fetch title attachments",
            "bool",
            default=True,
            help=(
                "When enabled, this service may request optional posters, thumbnails "
                "and artwork metadata for preview and export. Downloading those "
                "attachments is a separate Tracks and output setting."
            ),
        ),
        Setting(
            "fetch_actual_bitrate",
            "Fetch actual video bitrate",
            "bool",
            default=True,
            inherit_global=True,
            help=(
                "After final video selection, sample media response sizes to show "
                "an actual bitrate and correct available color metadata. Off skips "
                "the probe and keeps manifest metadata. Follows the global default "
                "until this service saves an override."
            ),
        ),
        license_action_setting(custom=custom_license),
        Setting(
            "verify_content_keys", "Verify content keys before download", "bool", default=False,
            inherit_global=True,
            help="Sample only selected encrypted VOD tracks before downloading. Try other enabled vaults, then the configured CDM once. Unsupported samples are inconclusive; live, export and command-only modes are skipped.",
        ),
        Setting("license_after_tracks", "License after final track selection", "bool", default=False, visible=False,
                inherit_global=True,
                help="Wait for this service's final tracks, then query/license only their KIDs and PSSH values."),
        Setting(
            "dolby_vision_hybrid",
            "Dolby Vision + HDR10 hybrid output",
            "bool",
            default=False,
            inherit_global=True,
            help="Combine matching selected DV and HDR10/HDR10+ video tracks with dovi_tool. Empty follows the global setting.",
        ),
        Setting("local_vault", "Use the local key vault", "bool", default=True, inherit_global=True,
                help="Allow this service to read local key vaults; acquired keys still use the selected write targets."),
        Setting("remote_vault", "Use remote key vaults", "bool", default=False, inherit_global=True,
                help="Allow this service's automatic remote vault reads and writes."),
        Setting("remote_vault_auto_lookup", "Check remote vaults before licensing", "bool", default=True,
                inherit_global=True,
                help="Query selected remote vaults for this service's KIDs before licensing."),
        Setting("remote_vault_auto_store", "Store licensed keys in remote vaults", "bool", default=True,
                inherit_global=True,
                help="Store this service's acquired keys in selected remote writable vaults."),
        read_targets,
        write_targets,
    ]


#: App-wide settings, editable from the main screen and inside any service.
BETA_AUTO_RESULT_TYPES = (
    "services",
    "remote_services",
    "exports",
    "vault",
    "settings",
    "justwatch",
    "catalog",
    "url",
)


GLOBAL_SETTINGS: list[Setting] = [
    Setting(
        "download_manager",
        "Download behavior",
        "action",
        default="",
        picker="download_behavior",
        help=(
            "Choose what happens after a title is resolved, native transfer options "
            "that are not per-service track settings, whether live streams are "
            "recorded, and whether "
            "batch downloads ask for confirmation."
        ),
    ),
    Setting(
        "services_manager",
        "Services",
        "action",
        default="",
        picker="services_manager",
        help=(
            "Manage service registration, homepage visibility, chapter metadata, "
            "title attachments, actual video bitrate and export manifest type. "
            "New registrations take effect after restarting UniDL."
        ),
    ),
    Setting(
        "fetch_chapters",
        "Fetch chapter metadata",
        "bool",
        default=True,
        help=(
            "When enabled, services may request and parse optional chapter metadata. "
            "When disabled, chapter endpoints and optional chapter fields are skipped. "
            "A chapter failure is auxiliary and never stops playback, DRM, downloading "
            "or final muxing. This legacy default is inherited until a service saves "
            "its own chapter policy. 'Embed chapters in the final file' controls only muxing."
        ),
        visible=False,
    ),
    Setting(
        "fetch_actual_bitrate",
        "Fetch actual video bitrate",
        "bool",
        default=True,
        help=(
            "After the final video tracks are selected and the download screen is "
            "open, sample media response sizes from distributed segments to show "
            "an actual bitrate. A range prefix is counted only when the server "
            "reports the complete segment size; unreliable probes are omitted. "
            "Turning this off keeps the manifest bitrate only and skips the probe."
        ),
        visible=False,
    ),
    license_action_setting(visible=False),
    Setting(
        "verify_content_keys", "Verify content keys before download", "bool", default=False, visible=False,
        help="Sample only selected encrypted VOD tracks before downloading. Try other enabled vaults, then the configured CDM once. Unsupported samples are inconclusive; live, export and command-only modes are skipped.",
    ),
    Setting(
        "license_after_tracks",
        "License after final track selection",
        "bool",
        default=False,
        help=(
            "Global default for services that have not saved their own "
            "licensing policy. When enabled, licensing and vault lookup wait for "
            "the final selected encrypted tracks."
        ),
        visible=False,
    ),
    Setting(
        "dolby_vision_hybrid",
        "Dolby Vision + HDR10 hybrid output",
        "bool",
        default=False,
        help=(
            "When enabled, a selected Dolby Vision video and its matching HDR10/HDR10+ "
            "base video are combined with dovi_tool into one DV+HDR10-compatible track. "
            "Both source tracks must be available; otherwise the ordinary selected track "
            "is kept. Requires dovi_tool."
        ),
        visible=False,
    ),
    Setting(
        "probe_hdr_metadata",
        "Probe HDR10+ / DV bitstream metadata",
        "bool",
        default=False,
        help=(
            "Before track selection, inspect clear HEVC HDR samples for ST 2094-40 HDR10+ "
            "SEI and Dolby Vision RPU NAL units to upgrade stream dynamic range labels."
        ),
        visible=False,
    ),
    Setting(
        "generate_dv_from_hdr10p",
        "Generate Dolby Vision P8.1 from HDR10+",
        "bool",
        default=False,
        help=(
            "When an HDR10+ track has no matching Dolby Vision donor, synthesize Dolby "
            "Vision Profile 8.1 RPU metadata using hdr10plus_tool and dovi_tool."
        ),
        visible=False,
    ),
    Setting(
        "normalize_vui",
        "Normalize HDR SPS VUI metadata",
        "bool",
        default=False,
        help=(
            "Losslessly patch missing or mismatched BT.2020 PQ/HLG VUI color tags on "
            "downloaded HDR video bitstreams using FFmpeg bitstream filters."
        ),
        visible=False,
    ),
    Setting(
        "post_download_hook",
        "Post-download hook command",
        "text",
        default="",
        help=(
            "Optional command executed after a download finishes. Supports {output_path}, "
            "{output_dir}, {title}, {service}, {save_name}, {status} placeholders and UNIDL_* "
            "environment variables."
        ),
        visible=False,
    ),
    Setting(
        "post_download_hook_on_failure",
        "Run post-download hook on failure",
        "bool",
        default=False,
        help="Also run the post-download hook command when a download fails (never on cancel).",
        visible=False,
    ),
    Setting(
        "write_media_nfo",
        "Write media library .nfo metadata",
        "bool",
        default=False,
        help=(
            "Write Kodi / Jellyfin / Emby / Plex compatible UTF-8 .nfo metadata files "
            "(movie or episode + tvshow.nfo) beside finished video downloads."
        ),
        visible=False,
    ),
    Setting(
        "save_media_artwork",
        "Save media library poster/thumb artwork",
        "bool",
        default=False,
        help=(
            "Save poster.jpg / episode thumb artwork beside finished video downloads when "
            "metadata provides an artwork URL (credential-free fetch, reuses poster cache)."
        ),
        visible=False,
    ),
    _choice(
        "disk_warn_gb",
        "Low disk-space warning",
        [
            ("0", "Off"),
            ("2", "Below 2 GB"),
            ("5", "Below 5 GB"),
            ("10", "Below 10 GB"),
            ("20", "Below 20 GB"),
            ("50", "Below 50 GB"),
        ],
        "5",
        "Warn before starting a download when free space on the output filesystem falls below this threshold.",
        visible=False,
    ),
    _choice(
        "subtitle_output",
        "Subtitle output",
        [("muxed", "Mux into final file"), ("external", "External sidecar files"), ("none", "Do not download subtitles")],
        "muxed",
        "Choose whether selected subtitles are embedded in the final container, kept as external files beside it, or skipped.",
        visible=False,
    ),
    _choice(
        "after_resolve",
        "After you pick a title",
        [
            ("download", "Download the file now"),
            ("command", "Don't download, just save the command"),
            ("list", "Just list the tracks, ask for no keys"),
            ("export", "Save an export file: the manifest, the tracks and the keys"),
            ("ask", "Ask me each time"),
        ],
        "download",
        "Downloading and saving the command both need a license, and both leave the "
        "command file and any keys behind. Listing asks for nothing: it reads the "
        "manifest, shows what is in it, and stops. An export is the license written "
        "down: one file that can be imported here or by someone else, and finished "
        "without an account, a CDM or a second license request. It holds the content "
        "keys, so treat it like one.",
        visible=False,
    ),
    Setting(
        "live_record",
        "Record live streams",
        "bool",
        default=False,
        help="Off, a live channel is resolved, parsed, keyed and its command saved - "
        "everything except the recording, which is what you want when you are "
        "collecting streams rather than sitting through them. On, UniDL records, "
        "for as long as the service's own 'Live recording length' default says "
        "(00:00:00 means until you stop it). In "
        "the TUI both choices are confirmed after tracks are selected; these values "
        "are the preselected defaults and remain authoritative for headless runs. Off "
        "by default because a recording does not end on its own.",
        visible=False,
    ),
    _drm_system_setting(visible=False),
    Setting(
        key="cdm_rules",
        label="CDM rules by quality",
        kind="text",
        default="",
        help="Which device answers, decided by the resolution being taken - an L1 "
        "for 1080p and above, an L3 for the rest, say. Built by picking a "
        "threshold and then a device, and shown in the order they are tried, so "
        "the first one that matches is the one you can see. A rule naming a device "
        "for the other DRM system is skipped rather than tried, which is how one "
        "Widevine rule and one PlayReady rule live at the same threshold. Empty "
        "means what it always meant: one device for everything. The resolution "
        "read here is the automatic selection's, since that is what is settled "
        "when the license is asked for.",
        # a screen, not a text field: these are device names, and typing one is
        # how you get a rule that points at nothing
        picker="cdm_rules",
        visible=False,
    ),
    _choice(
        "theme",
        "Color theme",
        [
            ("dark", "Dark"),
            ("light", "Light"),
            ("tokyo_night", "Tokyo Night"),
            ("catppuccin", "Catppuccin Mocha"),
            ("nord", "Nord"),
            ("gruvbox", "Gruvbox"),
            ("high_contrast", "High Contrast"),
        ],
        "dark",
        "Takes effect immediately and repaints the current screen.",
        visible=False,
    ),
    _choice(
        "accent_color",
        "System color",
        [
            ("default", "Theme default"),
            ("violet", "Violet"),
            ("colorful", "Colorful"),
            ("blue", "Blue"),
            ("cyan", "Cyan"),
            ("green", "Green"),
            ("amber", "Amber"),
            ("orange", "Orange"),
            ("rose", "Rose"),
            ("mono", "Monochrome"),
        ],
        "default",
        "Controls the system accent color for buttons, highlights and shortcuts. "
        "Theme default follows the active theme's native accent; Colorful adds multi-hue shortcuts and pairs with a rainbow title by default. "
        "Previews live as you browse options.",
        visible=False,
    ),
    _choice(
        "title_color",
        "Title color",
        [
            ("accent", "Follow system color"),
            ("rainbow", "Rainbow"),
            ("aurora", "Aurora"),
            ("sunset", "Sunset"),
            ("ocean", "Ocean"),
            ("violet", "Violet"),
            ("blue", "Blue"),
            ("cyan", "Cyan"),
            ("green", "Green"),
            ("amber", "Amber"),
            ("orange", "Orange"),
            ("rose", "Rose"),
            ("mono", "Monochrome"),
        ],
        "accent",
        "Sets the color or gradient used for the unidl wordmark and service banners. "
        "Previews live as you browse options.",
        visible=False,
    ),
    _choice(
        "layout_density",
        "Layout density",
        [
            ("auto", "Auto (follow window height)"),
            ("comfortable", "Comfortable"),
            ("compact", "Compact"),
        ],
        "auto",
        "Controls vertical spacing, banner height, and compact padding across screens. "
        "Auto switches to compact layout in short terminal windows.",
        visible=False,
    ),
    _choice(
        "semantic_colors",
        "Status colors",
        [
            ("default", "Default"),
            ("colorblind", "Colorblind-friendly (Okabe-Ito)"),
        ],
        "default",
        "Controls success, warning, and error colors across screens and logs. "
        "Colorblind-friendly replaces red/green cues with high-contrast teal, amber, and magenta.",
        visible=False,
    ),
    _choice(
        "completion_alert",
        "Completion notification",
        [
            ("off", "Off"),
            ("auto", "Desktop notification (auto)"),
            ("bell", "Terminal bell"),
        ],
        "off",
        "Notify through your terminal when a download batch finishes or stops with errors. "
        "Auto uses OSC notifications in supported terminals and falls back to the terminal bell.",
        visible=False,
    ),
    _choice(
        "poster_preview",
        "Poster preview",
        [
            ("auto", "Auto (native image terminals)"),
            ("always", "Always (include text-cell fallback)"),
            ("off", "Off"),
        ],
        "auto",
        "Show 2:3 movie and series posters beside scheduled downloads, upcoming radar, "
        "and JustWatch results. Auto enables posters only on terminals with native "
        "image protocols (Kitty, Ghostty, iTerm2, WezTerm) and hides them on macOS "
        "Terminal.app or narrow windows.",
        visible=False,
    ),
    Setting(
        "upcoming_sources",
        "Upcoming release sources",
        "multi",
        options=[
            Option("justwatch", "JustWatch"),
            Option("tvmaze", "TVMaze"),
            Option("anilist", "AniList"),
            Option("tmdb", "TMDB (API key)"),
        ],
        default=("justwatch", "tvmaze", "anilist"),
        help=(
            "Data sources queried by the Upcoming Radar. Pick one or combine several: "
            "JustWatch covers global streaming platforms, TVMaze adds exact episode UTC times, "
            "AniList adds anime schedules, and TMDB adds extra movie/TV metadata when an API key is set."
        ),
        visible=False,
    ),
    Setting(
        "tmdb_api_key",
        "TMDB API key",
        "text",
        default="",
        help=(
            "Optional TMDB v3 API key or v4 Read Access Token used when TMDB is enabled "
            "in Upcoming release sources. Stored privately in settings.json and never shown in logs."
        ),
        visible=False,
    ),
    Setting(
        "upcoming_installed_only",
        "Installed services only",
        "bool",
        default=False,
        help="Filter Upcoming radar to titles matching a service currently installed in UniDL.",
        visible=False,
    ),
    _choice(
        "interface_locale",
        "Interface language",
        [
            ("system", "Follow the system"),
            ("en", "English"),
            ("zh-Hans", "Simplified Chinese"),
            ("zh-Hant", "Traditional Chinese"),
            ("es", "Spanish"),
            ("fr", "French"),
            ("pt", "Portuguese"),
            ("it", "Italian"),
            ("ja", "Japanese"),
            ("ko", "Korean"),
            ("ru", "Russian"),
            ("de", "Deutsch"),
            ("ar", "العربية"),
        ],
        "system",
        "Language of UniDL's own labels, prompts and settings. Service names, "
        "titles, URLs and API locales are not translated. Follow the system reads "
        "LC_ALL, LC_MESSAGES, then LANG.",
        visible=False,
    ),
    Setting(
        "beta_interface",
        "Beta interface",
        "bool",
        default=False,
        help="Use the experimental search-first home. The classic home remains the default. Takes effect on returning home; active sessions are not interrupted.",
        visible=False,
    ),
    Setting(
        "beta_auto_results",
        "Beta home Auto result types",
        "multi",
        options=[Option(value, label) for value, label in (
            ("services", "Services"), ("remote_services", "Remote services"),
            ("exports", "Export files"),
            ("vault", "Local vault keys"), ("settings", "Settings"),
            ("justwatch", "JustWatch"), ("catalog", "Search within a service"),
            ("url", "Link matching"),
        )],
        default=BETA_AUTO_RESULT_TYPES,
        help="Choose which result types appear and are searched automatically on the beta home in Auto mode. All are enabled by default; an empty selection disables all Auto results. Explicit search modes remain available. Remote vault searches still require an explicit action.",
        visible=False,
    ),
    _choice(
        "service_list_view",
        "Service list view",
        [
            ("alphabetical", "Alphabetical"),
            ("country", "By country"),
            ("type", "By media type"),
            ("drm", "By DRM system"),
        ],
        "alphabetical",
        "How the home screen groups services. Country uses the first declared "
        "GEOFENCE code as the primary market; empty GEOFENCE means International. "
        "Media type is declared by each service and may be audio, video or both. "
        "DRM groups use each service's declared support, not the active DRM or CDM.",
        visible=False,
    ),
    Setting(
        "resource_manager",
        "DRM & vaults",
        "action",
        default="",
        picker="resources",
        help=(
            "Manage app-wide DRM/CDM choices, local and remote CDM devices, and "
            "key-vault backends in one place. "
            "Remote definitions are saved to the project unidl.yaml; enabled state "
            "and lookup/write/search policy remain in the app settings."
        ),
    ),
    Setting(
        "remote_unidl_manager",
        "Remote UniDL",
        "action",
        default="",
        picker="remote_unidl",
        help=(
            "Official Remote UniDL API settings (CDM, Vaults, and Services), "
            "separate from your own custom remote CDM and vault entries. "
            "Pre-configured for the official server; paste your personal API key to activate."
        ),
    ),
    Setting(
        "storage_manager",
        "Files & naming",
        "action",
        default="",
        picker="storage",
        help=(
            "Manage output folders and file-name templates in one place. "
            "Sensitive runtime paths are shown there for reference but remain read-only."
        ),
    ),
    Setting(
        "local_vault",
        "Use the local key vault",
        "bool",
        default=True,
        help="On, a title whose key IDs are all already in the local vault is "
        "served from there and no license request is made - which is why a second "
        "download of the same title is instant. Off, every title goes through a "
        "real license exchange, which is what you want when a stored key is "
        "suspect, when the CDM or the license server is what is being tested, or "
        "when a service has re-encrypted something under the same key IDs. Keys "
        "are still written to selected local write targets either way: switching "
        "this off means you do not trust what is stored, not that you want to "
        "stop recording it.",
        visible=False,
    ),
    Setting(
        "remote_vault",
        "Use remote key vaults",
        "bool",
        default=False,
        help="The same thing for the vaults configured under `key_vaults` that "
        "live on a server. Off by default because it is a network call and because "
        "it sends your keys somewhere: unlike the local switch, this one governs "
        "**writes as well as reads** - a switch that is off should not be pushing "
        "anything. With both on, selected local vaults are always asked first and "
        "only the key IDs they did not have reach the network; a key that comes "
        "back is copied into selected writable local targets.",
        visible=False,
    ),
    Setting(
        "remote_vault_home_search",
        "Allow home-screen remote key search",
        "bool",
        default=True,
        help=(
            "Allow the Home screen to offer an explicit Search remote vault action "
            "for KID queries. This never searches while typing; it still requires "
            "a selected searchable backend. The explicit search permission is "
            "independent from the automatic playback/write master gate."
        ),
        visible=False,
    ),
    Setting(
        "remote_vault_manual_add",
        "Allow manual writes to remote vaults",
        "bool",
        default=True,
        help=(
            "Allow Add keys from the Home/search screen to send manually entered "
            "KID:key pairs to selected remote vaults. Local vault writes remain "
            "available when this is off."
        ),
        visible=False,
    ),
    Setting(
        "remote_vault_auto_store",
        "Store licensed keys in remote vaults",
        "bool",
        default=True,
        help=(
            "After a service license succeeds, push its KID:key pairs to selected "
            "remote writable vaults. Each destination is independent; a failed "
            "remote write is logged as a warning and never fails the download."
        ),
        visible=False,
    ),
    Setting(
        "remote_vault_auto_lookup",
        "Check remote vaults before licensing",
        "bool",
        default=True,
        help=(
            "Before a service's own license request, query selected remote vaults "
            "for missing KIDs. A complete hit skips that service license; a partial "
            "hit is merged with the service response. The service remains the only "
            "license transport."
        ),
        visible=False,
    ),
    # Options are filled with the configured vault names by global_settings().
    # Keeping the declarations here means service scopes know these are truly
    # app-wide settings and existing checks can inspect the stable vocabulary.
    *_vault_target_settings(),
    Setting(
        "proxy_manager",
        "Proxy & VPN",
        "action",
        default="",
        picker="proxy_manager",
        help=(
            "Choose the app-wide route, decide whether segment downloads use it, "
            "and manage named proxy endpoints and supported VPN proxy providers. "
            "A service can still override this route in its own settings."
        ),
    ),
    Setting(
        "notifications_manager",
        "Remote notifications",
        "action",
        default="",
        picker="notifications_manager",
        help=(
            "Configure Telegram, Discord, Bark, ntfy, or generic HTTPS webhooks for "
            "download completion, failures, and scheduled auth-expiry alerts."
        ),
    ),
    Setting(
        "proxy",
        "Proxy",
        "text",
        default="",
        help="Empty means direct, which is the default: a proxy is offered, never "
        "imposed. A value is either a name from the `proxies` section of unidl.yaml "
        "or a full URI - http://host:port, socks5://host:port, with credentials in "
        "it if the proxy needs them. It applies to everything a service does: its "
        "API calls, the manifest, the license request and the download. A service "
        "can name its own in its own settings, which is what a single geofenced "
        "service wants without routing the other 34 through it.",
        visible=False,
    ),
    Setting(
        "proxy_downloads",
        "Send downloads through the proxy",
        "bool",
        default=True,
        help="Only read when a proxy is set. On, the UniDL run uses it too. Off, "
        "UniDL goes direct - which is what you want when the proxy is slow and "
        "the CDN is open worldwide, and wrong when the manifest host is the thing "
        "that is geofenced, because UniDL fetches the manifest again itself. "
        "unidl's own reads - the manifest it inspects for DRM init data, the "
        "playlists, and the license request - stay on the proxy either way, so the "
        "keys always come from the same region the session was opened in.",
        visible=False,
    ),
    Setting(
        "download_dir",
        "Where files are saved",
        "text",
        default="",
        help="No YAML editing is required. Empty uses paths.downloads when configured, "
        "otherwise the default output folder, grouped by service. "
        "The folder is created if it does not exist; ~ works.",
        visible=False,
    ),
    Setting(
        "download_location_confirmed",
        "Download location introduction acknowledged",
        "bool",
        default=False,
        visible=False,
    ),
    Setting(
        "debug",
        "Debug mode",
        "bool",
        default=False,
        help="Verbose logging, keeps temp files, writes stream metadata and a session log. "
        "It also enables the explicit Ctrl+R service-code reload on the main screen; "
        "nothing is watched or reloaded automatically.",
        visible=False,
    ),
    Setting(
        "confirm_batch",
        "Confirm before batch downloads",
        "bool",
        default=False,
        help="Ask once before processing a multi-episode selection.",
        visible=False,
    ),
    Setting(
        "retries",
        "Segment retries",
        "int",
        default=5,
        help="How many times a failed segment is retried before the track fails.",
        visible=False,
    ),
    Setting(
        "http_timeout",
        "HTTP timeout (seconds)",
        "int",
        default=30,
        help="Timeout for each native downloader HTTP request.",
        visible=False,
    ),
    Setting(
        "max_speed",
        "Speed limit",
        "text",
        default="",
        help="Cap segment download speed, e.g. 15M, 100K, 2Mbps. Empty means unlimited.",
        visible=False,
    ),
    Setting(
        "title_delay",
        "Delay between titles",
        "text",
        default="off",
        help=(
            "Optional batch-only delay before the next title starts. Use off, a fixed number "
            "of seconds, or MIN-MAX such as 20-40. It never delays tracks within one title "
            "or live recording segments."
        ),
        visible=False,
    ),
    _choice(
        "muxer",
        "Muxer",
        [("auto", "Auto"), ("ffmpeg", "FFmpeg"), ("mkvmerge", "mkvmerge"), ("mp4box", "MP4Box (MP4)"), ("none", "No mux (original tracks)")],
        "auto",
        "Which tool writes the final container. Auto prefers mkvmerge for MKV. MP4Box writes MP4 for ordinary video/audio too; 3D VOD automatically uses MP4Box and MP4 to preserve stereo metadata. Install GPAC/MP4Box to use it. No mux saves joined, decrypted original tracks separately, without audio/subtitle conversion or Hybrid processing. Container is ignored in No mux mode.",
        visible=False,
    ),
    _choice(
        "segment_downloader",
        "Segment downloader",
        [("python", "Built-in Python"), ("aria2c", "aria2c")],
        "python",
        "The native engine's segment backend. aria2c is used only when chosen and installed.",
        visible=False,
    ),
    _choice(
        "decrypter",
        "Decrypter",
        [("python", "Pure Python"), ("rust", "Python + Rust (accelerated)")],
        "python",
        "Decryption engine for DRM media: Pure Python (built-in) or Python + Rust (uses optional _unidl_crypto kernel when built). Orchestration stays in Python.",
        visible=False,
    ),
    Setting(
        "resume_parts",
        "Reuse downloaded segments",
        "bool",
        default=True,
        help="On, reuse verified segments and completed download/decrypt/processing checkpoints after failure or cancellation. Off starts every track from scratch.",
        visible=False,
    ),
    Setting(
        "check_segments_count",
        "Verify segment count",
        "bool",
        default=True,
        help="Fail a track when the number of downloaded parts does not match the manifest.",
        visible=False,
    ),
    Setting(
        "keep_temp",
        "Keep temporary files",
        "bool",
        default=False,
        help="Keep segment and track-stage caches after a successful download. Debug mode also keeps them. This is not required for failure recovery.",
        visible=False,
    ),
    Setting(
        "keep_failed_intermediates",
        "Keep failed intermediates",
        "bool",
        default=False,
        help=(
            "Keep staged video, audio, subtitle and failed mux files in the task "
            "workspace after a failed delivery for debugging. Verified resume "
            "checkpoints remain independent and follow Reuse downloaded segments."
        ),
        visible=False,
    ),
    Setting(
        "delete_temp_after_done",
        "Delete temp after success",
        "bool",
        default=True,
        help="Remove temporary segment directories when a title finishes successfully.",
        visible=False,
    ),
    Setting(
        "auto_subtitle_fix",
        "Clean converted subtitles",
        "bool",
        default=True,
        help="De-duplicate and tidy text cues while converting subtitles.",
        visible=False,
    ),
    Setting(
        "live_real_time_merge",
        "Merge live segments while recording",
        "bool",
        default=True,
        help="Append live segments to the output as they arrive instead of waiting until stop.",
        visible=False,
    ),
    Setting(
        "live_keep_segments",
        "Keep live segment files",
        "bool",
        default=False,
        help="Keep per-segment live files in tmp after recording.",
        visible=False,
    ),
    Setting(
        "live_mux_format",
        "Live recording container",
        "choice",
        options=[Option("ts", "TS"), Option("mkv", "MKV"), Option("mp4", "MP4 (finalized on stop)")],
        default="ts",
        help="Live recordings only. TS and MKV can be written directly. With live pipe mux, MP4 records to MKV first and remuxes without re-encoding when stopped.",
        visible=False,
    ),
    Setting(
        "live_pipe_mux",
        "Live pipe mux",
        "bool",
        default=True,
        help="Mux live audio/video in real time while recording (when off, muxes after recording stops). Ignored for audio-only titles.",
        visible=False,
    ),
    Setting(
        "name_template_episode",
        "Episode file name",
        "text",
        default=naming.TITLE_TEMPLATES["episode"],
        help="The shape of an episode's name. {title} {season_episode} {episode_name} "
        "{season} {episode} {year}, and a ? on a field - {episode_name?} - drops it "
        "and one separator when it is empty. The resolution, platform and tag are "
        "added afterwards, by the release template below.",
        visible=False,
    ),
    Setting(
        "episode_folder_template",
        "Episode folder layout",
        "text",
        default="",
        help=(
            "Optional relative folders for episodes. Empty keeps the current flat layout. "
            "Use {series}, {season}, {season_number}, {year}, {season_episode} and {service}; "
            "for example {series}/{season}."
        ),
        visible=False,
    ),
    Setting(
        "filename_style",
        "Filename format",
        "choice",
        options=[Option(value, label) for value, label in naming.name_style_options()],
        default=naming.DEFAULT_NAME_STYLE,
        help="Choose dots, spaces, or hyphens between filename sections. Custom templates remain available below.",
        visible=False,
    ),
    Setting(
        "name_template_movie",
        "Film file name",
        "text",
        default=naming.TITLE_TEMPLATES["movie"],
        help="The same fields, for something with no episode number: {title} {year} "
        "{episode_name}. A ? on a field drops it and one separator when it is empty.",
        visible=False,
    ),
    Setting(
        "name_template_extra",
        "Extras / Clips file name",
        "text",
        default=naming.TITLE_TEMPLATES["extra"],
        help="Template for extras, featurettes, and clips (TitleKind.EXTRA / CLIP). "
        "Fields: {title}, {year}, {season}, {episode}, {season_episode}, {episode_name}, {air_date}, {edition}.",
        visible=False,
    ),
    Setting(
        "name_template_sports",
        "Sports / Event file name",
        "text",
        default=naming.TITLE_TEMPLATES["sports"],
        help="Template for sports and live-event VOD titles (TitleKind.EVENT). "
        "Fields: {league}, {date}, {year}, {title}, {session}, {round}, {season_episode}, {edition}, {service}.",
        visible=False,
    ),
    Setting(
        "sports_folder_template",
        "Sports folder layout",
        "text",
        default="",
        help=(
            "Optional relative folders for sports/event downloads (TitleKind.EVENT). "
            "Empty keeps the flat layout. Use {league}, {year}, {date}, {title}, {season} and {service}; "
            "for example {league}/{year}."
        ),
        visible=False,
    ),
    Setting(
        "name_template_live",
        "Live recording file name",
        "text",
        default=naming.TITLE_TEMPLATES["live"],
        help="Template for live channel, program, and radio recordings. "
        "Fields: {channel}, {title}, {date}, {time}, {time_sec}, {datetime}, {mode}, {service}.",
        visible=False,
    ),
    Setting(
        "live_release_suffix",
        "Live technical suffix",
        "bool",
        default=False,
        help="Append quality, fps, audio, and video release tags to live recordings using LIVE or DVR as {source}.",
        visible=False,
    ),
    Setting(
        "release_template",
        "What is added after the name",
        "text",
        default=naming.RELEASE_TEMPLATE,
        help="{quality} {fps} {platform} {source} {audio} {audio_channels} {audio_full} "
        "{atmos} {video} {range} {three_d} {tag}. Audio and video fields come from the tracks "
        "finally selected for download: for example AAC2.0, DDP5.1.Atmos or H.265. This is where the order "
        "lives; {source} is WEB-DL (or LIVE/DVR for live recordings when enabled).",
        visible=False,
    ),
    Setting(
        "release_tag",
        "Release tag",
        "text",
        default="",
        help="What goes after the dash at the end of a file name - "
        "Show.S01E01.1080p.DSNP.WEB-DL-YOURTAG. Yours to choose, and left off "
        "entirely when empty. Films and episodes only.",
        visible=False,
    ),
    Setting(
        "unicode_filenames",
        "Preserve Unicode characters in filenames",
        "bool",
        default=True,
        help="On keeps accents and non-ASCII scripts. Off transliterates filenames to safe ASCII.",
        visible=False,
    ),
    Setting(
        "repack_tag",
        "Append REPACK release tag",
        "bool",
        default=False,
        help="Include REPACK in the generated release suffix for films and episodes.",
        visible=False,
    ),
    _choice(
        "audio_lang_tag",
        "Multi-audio language tag",
        [
            ("off", "Off"),
            ("auto", "DUAL (2) / MULTI (3+)"),
            ("multi_only", "MULTI (2+)"),
        ],
        "off",
        "Automatically add DUAL or MULTI to release filenames when multiple audio languages are selected.",
        visible=False,
    ),
    Setting(
        "justwatch_manager",
        "Search & scheduled downloads",
        "action",
        default="",
        picker="justwatch",
        help=(
            "Configure JustWatch search and availability regions, upcoming release "
            "sources, TMDB API key, and background scheduling."
        ),
    ),
    Setting(
        "interface_manager",
        "Interface & diagnostics",
        "action",
        default="",
        picker="interface",
        help=(
            "Choose the color theme, interface language and diagnostic logging. "
            "Debug mode also enables the explicit service-code reload shortcut; "
            "it never watches files."
        ),
    ),
    # Two region settings, and they answer different questions. Searching for a
    # title happens in one country's catalogue - that is what decides which titles
    # come back and what they are called. Asking who carries a title happens in as
    # many countries as you like, one request each. Sharing a single setting for
    # both meant widening the second silently changed the first.
    Setting(
        "justwatch_search_region",
        "Title search region",
        "text",
        default=_JUSTWATCH_DEFAULT_REGIONS[0],
        help="Whose catalog the title list comes from - one ISO country code. "
        "It decides which titles a search finds and what they are called, not "
        "where they can be watched. Editable from the search screen too.",
        visible=False,
    ),
    Setting(
        "justwatch_regions",
        "Availability regions",
        "text",
        default=",".join(_JUSTWATCH_DEFAULT_REGIONS),
        help="Which regions are asked who carries a title, in order. Comma "
        "separated ISO country codes. Each one is a separate request, so a long "
        "list is a slow lookup. Editable from the results screen too.",
        visible=False,
    ),
]


#: The first spelling shipped as the default and may already be persisted in a
#: settings file. Its bare ``trick`` alternative also matched ordinary title
#: text such as ``Strickland`` when UniDL considered a stream URL.
LEGACY_DROP_VIDEO_PATTERN = "trick|thumbnail|image"
DEFAULT_DROP_VIDEO_PATTERN = (
    r"(?:^|[^a-z])(?:trick(?:play|mode)?|thumbnails?|images?)(?:[^a-z]|$)"
)


def normalize_drop_video_pattern(value: object) -> str | None:
    """Return the video-drop regex, upgrading the unsafe original default."""
    pattern = str(value or "").strip()
    if not pattern:
        return None
    if pattern == LEGACY_DROP_VIDEO_PATTERN:
        return DEFAULT_DROP_VIDEO_PATTERN
    return pattern


#: Shared track vocabulary, identical for every service.
TRACK_SETTINGS: list[Setting] = [
    _choice(
        "track_mode",
        "Track selection",
        [("interactive", "Interactive - pick from the ladder"), ("auto", "Automatic - apply rules below")],
        "interactive",
        "Whether to show the track picker or select silently using these rules.",
    ),
    _choice(
        "output_scope",
        "Output scope",
        [
            ("package", "Normal package"),
            ("video", "Video only"),
            ("audio", "Audio only"),
            ("subtitle", "Subtitle only"),
            ("custom", "Custom"),
        ],
        "package",
        "Choose which media types automatic selection should output. Normal package keeps the existing video, audio and subtitle behavior.",
    ),
    Setting(
        "output_types",
        "Custom output types",
        "text",
        default="video,audio,subtitle",
        help="Used when Output scope is Custom. Comma separated: video, audio, subtitle.",
    ),
    _choice(
        "video_selection",
        "Video selection",
        [("best", "Best one"), ("all", "All matching tracks")],
        "best",
        "Best one chooses the highest-quality video after filters. All keeps every video matching the selected constraints.",
    ),
    _choice(
        "video_quality",
        "Video quality",
        [
            ("best", "Best available"),
            ("4320", "4320p / 8K"),
            ("2160", "2160p / 4K"),
            ("1440", "1440p"),
            ("1080", "1080p"),
            ("720", "720p"),
            ("480", "480p"),
            ("worst", "Worst available"),
        ],
        "best",
    ),
    _choice(
        "video_codec",
        "Video codec",
        [("any", "Any"), ("h264", "H.264"), ("h265", "H.265 / HEVC"), ("h266", "H.266 / VVC"), ("av1", "AV1"), ("vp9", "VP9")],
        "any",
    ),
    _choice(
        "video_range",
        "Dynamic range",
        [("any", "Any"), ("sdr", "SDR"), ("hdr10", "HDR10"), ("hdr10+", "HDR10+"), ("hdrvivid", "HDR Vivid"), ("hlg", "HLG"), ("dv", "Dolby Vision")],
        "any",
    ),
    _choice(
        "audio_codec",
        "Audio codec",
        [
            ("any", "Any"),
            ("aac", "AAC"),
            ("ac3", "AC-3"),
            ("eac3", "E-AC-3"),
            ("ac4", "AC-4"),
            ("opus", "Opus"),
            ("flac", "FLAC"),
            ("alac", "ALAC"),
            ("mp3", "MP3"),
            # Kept for old settings files; Core interprets it as the Atmos
            # profile and new users should use audio_profile instead.
            ("atmos", "Atmos (legacy profile)"),
        ],
        "any",
    ),
    _choice(
        "audio_profile",
        "Audio profile",
        [
            ("any", "Any"),
            ("original", "Original / unprocessed"),
            ("drc", "Stable Volume (DRC)"),
            ("voice_boost", "Voice Boost"),
            ("atmos", "Atmos"),
            ("main", "Main / primary"),
            ("description", "Audio description"),
            ("commentary", "Commentary"),
            ("dialog", "Dialog"),
        ],
        "any",
        "A profile is an audio feature or role, not the codec. Atmos is normally E-AC-3 plus a JOC/Atmos marker.",
    ),
    _choice(
        "audio_quality",
        "Audio quality",
        [("best", "Best available"), ("worst", "Worst available")],
        "best",
        "Quality is ranked only after language, codec, profile and channel filters have matched.",
    ),
    _choice(
        "audio_channels",
        "Audio channels",
        [("any", "Any"), ("2", "Stereo"), ("6", "5.1"), ("8", "7.1")],
        "any",
    ),
    Setting(
        "audio_langs",
        "Audio languages",
        "text",
        default="",
        help="Comma separated BCP-47/ISO tags or original, e.g. original,en. Original requires an explicit track marker. Empty = best available language.",
    ),
    Setting(
        "default_audio",
        "Default audio language",
        "text",
        options=[Option("auto", "Auto"), Option("original", "Original")],
        default="auto",
        help="Choose the default muxed audio from selected tracks only: Auto, Original, or one language tag. This does not download extra tracks.",
    ),
    Setting(
        "default_subtitle",
        "Default subtitle language",
        "text",
        options=[Option("auto", "Auto"), Option("original", "Original")],
        default="auto",
        help="Choose the default muxed subtitle from selected tracks only: Auto, Original, or one language tag. This does not download extra tracks.",
    ),
    Setting(
        "subtitle_output",
        "Subtitle output",
        "choice",
        options=[
            Option("", "Use the app-wide setting"),
            Option("muxed", "Mux into final file"),
            Option("external", "External sidecar files"),
            Option("none", "Do not download subtitles"),
        ],
        default="",
        help="Choose whether selected subtitles are embedded in the final container, kept as external files beside it, or skipped.",
        inherit_global=True,
    ),
    _choice(
        "audio_selection",
        "Audio selection",
        [("best", "Best one per language"), ("all", "All matching tracks")],
        "best",
        "Best one per language keeps commentary and duplicate renditions out unless All is chosen.",
    ),
    Setting(
        "sub_langs",
        "Subtitle languages",
        "text",
        default="all",
        help="Comma separated BCP-47/ISO tags or original, e.g. original,en; 'all', or empty to skip. Original requires an explicit track marker.",
    ),
    Setting(
        "subtitle_kinds",
        "Subtitle types",
        "text",
        default="normal,forced",
        help="Comma separated: normal, forced, sdh, dub, commentary, audio_description, or all. Prefix with - to exclude (e.g. all,-dub).",
    ),
    _choice(
        "dub_subtitles",
        "Dubbing subtitles",
        [
            ("all", "Include all matching"),
            ("audio", "Selected audio languages only"),
            ("none", "Exclude all"),
        ],
        "all",
        "Filter dubbing (dubtitle) subtitles during track selection. Selected audio languages only keeps dubbing subtitles matching your selected audio languages and unchecks them for other languages.",
    ),
    _choice(
        "subtitle_selection",
        "Subtitle selection",
        [("all", "All matching tracks"), ("best", "Best one per language")],
        "all",
        "Normal and forced may both be selected. Choose Best one when only one subtitle per language is wanted.",
    ),
    Setting(
        "audio_codec_priority",
        "Audio codec priority",
        "text",
        default="",
        help="Optional comma-separated codec preference when selecting best audio, e.g. atmos,eac3,ac3,aac.",
    ),
    Setting(
        "subtitle_type_priority",
        "Subtitle type priority",
        "text",
        default="",
        help="Optional comma-separated subtitle kind preference when picking best subtitle, e.g. normal,forced,sdh,dub.",
    ),
    Setting(
        "merge_video",
        "Merge multi-language video variants",
        "bool",
        default=False,
        help="Include distinct-language video variants sharing the same resolution, dynamic range and codec in one container.",
    ),
    Setting(
        "require_video",
        "Require matching video track",
        "bool",
        default=False,
        help="Fail (or wait in scheduled retry window) instead of falling back if requested video quality or language is unavailable.",
    ),
    Setting(
        "require_audio",
        "Require all requested audio languages",
        "bool",
        default=False,
        help="Fail (or wait in scheduled retry window) if any requested audio language or constraint is missing.",
    ),
    Setting(
        "require_subtitles",
        "Require all requested subtitle languages",
        "bool",
        default=False,
        help="Fail (or wait in scheduled retry window) if any requested subtitle language or kind is missing.",
    ),
    Setting(
        "drop_video",
        "Ignore video tracks matching",
        "text",
        default=DEFAULT_DROP_VIDEO_PATTERN,
        help=(
            "Regex. Keeps trick-play and thumbnail ladders out of quality selection "
            "without matching those letters inside an ordinary title."
        ),
    ),
    _choice(
        "sub_format", "Subtitle format",
        [("srt", "SRT"), ("vtt", "WebVTT"), ("ass", "ASS"), ("raw", "Original")], "srt",
        "ASS with MKV preserves common subtitle positions. SRT keeps top-alignment tags where supported; WebVTT retains cue settings and styles. MP4 may lose positioning.",
    ),
    _choice("mux_format", "VOD container", [("mkv", "MKV"), ("mp4", "MP4")], "mkv"),
    Setting(
        "live_mux_format",
        "Live recording container",
        "choice",
        options=[
            Option("", "Use the app-wide setting"),
            Option("ts", "TS"),
            Option("mkv", "MKV"),
            Option("mp4", "MP4 (finalized on stop)"),
        ],
        default="",
        help=(
            "Live recordings only. TS and MKV can be written directly. With live pipe mux, "
            "MP4 records to MKV first and remuxes without re-encoding when stopped."
        ),
        inherit_global=True,
    ),
    Setting(
        "embed_chapters",
        "Embed chapters in the final file",
        "bool",
        default=True,
        help=(
            "When the service provides chapter metadata, write it into the final "
            "MKV/MP4 container. Turning this off keeps chapters in the report, "
            "saved command metadata and export, but does not mux them into media."
        ),
    ),
    Setting(
        "download_attachments",
        "Download title attachments",
        "bool",
        default=True,
        help=(
            "After a successful media download, save available attachments beside "
            "the media. Off keeps attachment metadata, previews and exports but "
            "does not save attachment files. Fetch title attachments is separate."
        ),
    ),
    Setting(
        "embed_lyrics",
        "Embed lyrics in the final audio file",
        "bool",
        default=True,
        help=(
            "When a service provides lyrics, write a plain-text lyrics tag into "
            "compatible audio containers. Timed lyrics remain available for display "
            "and export when this is turned off."
        ),
    ),
    _audio_format_setting(),
    Setting("workers", "Download workers", "int", default=16),
    Setting("concurrent_tracks", "Download tracks in parallel", "bool", default=True),
    Setting(
        "check_segments_count",
        "Verify segment count",
        "bool",
        default=True,
        inherit_global=True,
        help=(
            "Fail a track when the number of downloaded parts does not match "
            "the manifest. Follows the global setting until this service saves "
            "an override."
        ),
    ),
]


class SettingsStore:
    """Persists setting values per service under one JSON file.

    Every change is written the moment it is made, and written in a way that
    survives the process not coming back: a temporary file replaced into place, and
    the previous file kept beside it. The three ways a settings file gets lost are
    all handled here rather than accepted:

    * **a half-written file.** ``write_text`` truncates first, so being killed
      mid-write leaves invalid JSON - and the loader used to answer that by
      starting from an empty dict, which reads as "everything went back to
      default". Now the write is atomic and the last good file is a fallback.
    * **a second writer.** The store holds the whole file in memory and rewrites
      it, so anything another process wrote in between was overwritten. Now disk is
      re-read and merged at save time, with this process's own changes on top.
    * **a write that fails.** A read-only home or a full disk raised out of a
      keypress handler. Now it is recorded in :attr:`problem` so the interface can
      say the setting was not kept, which is the one thing worse to get wrong
      silently.
    """

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._data: dict[str, dict[str, Any]] = {}
        #: values changed by this instance since its last load/save. Keeping the
        #: delta separate prevents a stale in-memory value from overwriting a
        #: different key another process changed.
        self._dirty: set[tuple[str, str]] = set()
        # Keep only the scopes touched since the last successful transaction.
        self._before_edit: dict[str, dict[str, Any]] = {}
        #: keys removed since the last save, so a merge does not resurrect them
        self._removed: set[tuple[str, str]] = set()
        #: empty when the file is healthy; a sentence for the interface when not
        self.problem = ""
        private_file(self.path)
        private_file(self.backup_path)
        self.load()

    @property
    def backup_path(self) -> Path:
        return self.path.with_name(self.path.name + ".bak")

    def load(self) -> None:
        with self._lock:
            self.problem = ""
            self._data = {}
            self._before_edit.clear()
            self._dirty.clear()
            self._removed.clear()
            if not self.path.exists():
                # No file is not the same as a broken file. Deleting settings.json is how
                # a reset is done - by a person and by a check - so the backup must not
                # quietly undo it. It exists for the case below.
                return
            current = self._read(self.path)
            if current is not None:
                self._data = current
                return
            previous = self._read(self.backup_path)
            if previous:
                self._data = previous
                self.problem = (
                    "the settings file could not be read, so the previous one was used"
                )
                return
            self.problem = f"{self.path.name} could not be read and there is no backup"

    @staticmethod
    def _read(path: Path) -> dict[str, dict[str, Any]] | None:
        """The file as a dict, or None when it is missing or not readable as one."""
        try:
            if not path.exists():
                return {}
            raw = json.loads(path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        return {k: dict(v) for k, v in raw.items() if isinstance(v, dict)}

    def save(self) -> None:
        with self._lock:
            try:
                # The merge and the replace are one transaction. Re-reading before a
                # lock only narrows a race; re-reading *under* the lock closes it.
                with locked_path(self.path):
                    current = self._read(self.path)
                    base = current
                    if base is None:
                        # Preserve the same recovery used by load(): a damaged current
                        # file must not turn the next one-key edit into a reset.
                        base = self._read(self.backup_path) or self._data
                    merged = {service: dict(values) for service, values in base.items()}
                    for service_id, key in tuple(self._dirty):
                        if key in self._data.get(service_id, {}):
                            merged.setdefault(service_id, {})[key] = self._data[service_id][key]
                    for service_id, key in tuple(self._removed):
                        merged.get(service_id, {}).pop(key, None)

                    text = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
                    if current is not None and self.path.is_file():
                        # Keep the last good bytes, atomically and owner-only. A damaged
                        # current file is never copied over the usable backup.
                        previous = self.path.read_text("utf-8")
                        atomic_write_text(self.backup_path, previous)
                    atomic_write_text(self.path, text)
            except OSError as exc:
                # A rejected edit must not be displayed as active or silently
                # ride along with the next unrelated save.
                self._data.update(self._before_edit)
                self._before_edit.clear()
                self._dirty.clear()
                self._removed.clear()
                self.problem = f"could not save settings to {self.path}: {exc}"
                return
            self.problem = ""
            self._data = merged
            self._before_edit.clear()
            self._dirty.clear()
            self._removed.clear()

    def values_for(self, service_id: str) -> dict[str, Any]:
        with self._lock:
            return dict(self._data.get(service_id, {}))

    def put(self, service_id: str, key: str, value: Any) -> None:
        with self._lock:
            if service_id not in self._before_edit:
                self._before_edit[service_id] = self.values_for(service_id)
            self._data.setdefault(service_id, {})[key] = value
            self._dirty.add((service_id, key))
            self._removed.discard((service_id, key))

    def clear(self, service_id: str, key: str) -> None:
        with self._lock:
            if service_id not in self._before_edit:
                self._before_edit[service_id] = self.values_for(service_id)
            self._data.get(service_id, {}).pop(key, None)
            self._dirty.discard((service_id, key))
            self._removed.add((service_id, key))

    def rename_cdm_device_references(self, old_name: str, new_name: str) -> int:
        """Update saved *service* CDM choices after a managed endpoint rename.

        A remote CDM is named in several independent places: the app-wide picker,
        the optional YAML ``cdm.by_service`` map, and a service's own
        ``cdm_widevine`` / ``cdm_playready`` setting.  The resource manager owns
        the endpoint name, so it must not leave the last kind pointing at a name
        that no longer exists.

        This intentionally handles only direct device-choice settings.  ``cdm``
        quality rules have their own editor and syntax, while ``cdm_device`` is
        the app-wide choice and is updated by ``UnidlApp.set_device``.  On delete
        the value is kept as an explicit empty override rather than removed: that
        prevents a renamed service from falling back to a stale legacy namespace.
        """
        old = str(old_name or "").strip().casefold()
        if not old:
            return 0
        replacement = str(new_name or "").strip()
        changed = 0
        for service_id, values in tuple(self._data.items()):
            for key, value in tuple(values.items()):
                is_service_cdm_choice = (
                    key == "cdm_any"
                    or (
                        key.startswith("cdm_")
                        and key not in {"cdm_device", "cdm_rules"}
                    )
                )
                if not is_service_cdm_choice:
                    continue
                if str(value or "").strip().casefold() != old:
                    continue
                self.put(service_id, key, replacement)
                changed += 1
        if changed:
            self.save()
        return changed

    def rename_vault_target_references(self, old_name: str, new_name: str) -> int:
        """Update saved per-service vault target lists after a vault rename or delete."""
        from . import vaults

        old = str(old_name or "").strip().casefold()
        if not old:
            return 0
        replacement = str(new_name or "").strip()
        target_keys = ("vault_read_targets", "vault_write_targets", "vault_search_targets")
        changed = 0
        for service_id, values in tuple(self._data.items()):
            if service_id == GLOBAL_SCOPE:
                continue
            for key in target_keys:
                if key not in values:
                    continue
                selected = vaults.parse_targets(values.get(key, ""))
                if selected is None:
                    continue
                rewritten: list[str] = []
                hit = False
                for name in selected:
                    if name.casefold() == old:
                        hit = True
                        if replacement:
                            rewritten.append(replacement)
                    else:
                        rewritten.append(name)
                if hit:
                    self.put(service_id, key, vaults.serialize_targets(tuple(rewritten)))
                    changed += 1
        if changed:
            self.save()
        return changed


class Settings:
    """Live view of one service's settings. Reads and writes go to the store."""

    def __init__(
        self,
        service_id: str,
        specs: list[Setting],
        store: SettingsStore,
        overrides: dict[str, Any] | None = None,
        parent: Settings | None = None,
        legacy_ids: tuple[str, ...] | list[str] = (),
    ):
        self.service_id = service_id
        self.legacy_ids = tuple(
            key for key in (str(value).strip() for value in legacy_ids) if key and key != service_id
        )
        self.specs = specs
        keys = [spec.key for spec in specs]
        repeated = sorted({key for key in keys if keys.count(key) > 1})
        if repeated:
            raise ValueError(
                f"{service_id}: duplicate setting key(s): {', '.join(repeated)}"
            )
        self.spec_by_key = {s.key: s for s in specs}
        self._store = store
        self._overrides = dict(overrides or {})
        #: app-wide settings, consulted for keys this scope does not define
        self.parent = parent

    def replace_specs(self, specs: list[Setting]) -> None:
        """Replace dynamic declarations without discarding stored values.

        Vault names come from YAML, so saving a resource from the TUI changes the
        option lists while this same global Settings object is still referenced by
        open screens and service scopes. Updating its declarations in place keeps
        those references coherent.
        """
        keys = [spec.key for spec in specs]
        repeated = sorted({key for key in keys if keys.count(key) > 1})
        if repeated:
            raise ValueError(
                f"{self.service_id}: duplicate setting key(s): {', '.join(repeated)}"
            )
        self.specs = specs
        self.spec_by_key = {spec.key: spec for spec in specs}

    # ------------------------------------------------------------------ read
    @property
    def store(self) -> SettingsStore:
        """Backing store for app-wide configuration shared by service scopes."""
        return self._store

    def get(self, key: str, fallback: Any = None) -> Any:
        if key == "license_action":
            spec = self.spec_by_key.get(key)
            for values in [
                self._overrides,
                *(self._store.values_for(scope) for scope in (self.service_id, *self.legacy_ids)),
            ]:
                if key in values:
                    return spec.coerce(values[key]) if spec else values[key]
                if "license_after_tracks" in values:
                    old = values["license_after_tracks"]
                    enabled = old.strip().lower() in {"true", "yes", "on", "1"} if isinstance(old, str) else bool(old)
                    return "after" if enabled else "before"
            if self.parent is not None and self.parent.has_override(key):
                return self.parent.get(key, fallback)
            return spec.default if spec is not None else fallback
        if key == "license_after_tracks" and "license_action" in self.spec_by_key:
            return self.get("license_action") == "after"
        if key in self._overrides:
            return self._overrides[key]
        stored = self._store.values_for(self.service_id)
        if key not in stored:
            for legacy_id in self.legacy_ids:
                legacy = self._store.values_for(legacy_id)
                if key in legacy:
                    stored = legacy
                    break
        if key in stored:
            spec = self.spec_by_key.get(key)
            return spec.coerce(stored[key]) if spec else stored[key]
        spec = self.spec_by_key.get(key)
        if spec is not None:
            if spec.inherit_global and self.parent is not None:
                return self.parent.get(key, spec.default)
            return spec.default
        if self.parent is not None and (key in self.parent.spec_by_key or key in self.parent._overrides):
            return self.parent.get(key, fallback)
        return fallback

    def __getitem__(self, key: str) -> Any:
        return self.get(key)

    def as_dict(self) -> dict[str, Any]:
        return {s.key: self.get(s.key) for s in self.specs}

    def label_for(self, key: str) -> str:
        spec = self.spec_by_key.get(key)
        if spec is None:
            return str(self.get(key))
        value = self.get(key)
        if spec.kind == "multi":
            chosen = tuple(value or ())
            labels = [
                option.display()
                for option in spec.options
                if option.value in chosen
            ]
            return ", ".join(labels) if labels else "none"
        for option in spec.options:
            if option.value == value:
                return option.display()
        return str(value)

    # ----------------------------------------------------------------- write
    def set(self, key: str, value: Any, *, persist: bool = True) -> bool:
        """Store a value. Returns True when the change should reset the session."""
        spec = self.spec_by_key.get(key)
        previous = self.get(key)
        previous_overrides = self._overrides.copy()
        if key == "license_action":
            self.clear(key, persist=False)
        coerced = spec.coerce(value) if spec else value
        if (
            spec is not None
            and spec.key in {"subtitle_output", "live_mux_format"}
            and spec.inherit_global
            and self.parent is not None
            and coerced == ""
        ):
            self.clear(key, persist=persist)
            return bool(spec.resets_session and self.get(key) != previous)
        self._overrides.pop(key, None)
        self._store.put(self.service_id, key, coerced)
        if persist:
            self._store.save()
            if self._store.problem:
                self._overrides = previous_overrides
                return False
        return bool(spec and spec.resets_session and coerced != previous)

    def clear(self, key: str, *, persist: bool = True) -> None:
        """Remove a service override so an inheriting setting uses its parent."""
        previous_overrides = self._overrides.copy()
        if key == "license_action":
            self.clear("license_after_tracks", persist=False)
        self._overrides.pop(key, None)
        self._store.clear(self.service_id, key)
        # Renamed services must not resurrect an older override on reset.
        for legacy_id in self.legacy_ids:
            self._store.clear(legacy_id, key)
        if persist:
            self._store.save()
            if self._store.problem:
                self._overrides = previous_overrides

    def has_override(self, key: str) -> bool:
        """Whether this scope explicitly chooses a value, including false/empty."""
        if key == "license_action" and self.has_override("license_after_tracks"):
            return True
        return key in self._overrides or any(
            key in self._store.values_for(service_id)
            for service_id in (self.service_id, *self.legacy_ids)
        )

    def override(self, key: str, value: Any) -> None:
        """Set a value for this run only (used by non-interactive CLI flags)."""
        spec = self.spec_by_key.get(key)
        self._overrides[key] = spec.coerce(value) if spec else value

    def inherited(self, key: str, fallback: Any = None) -> Any:
        """This scope's value if it states one, otherwise the app-wide value.

        Different from :meth:`get`, which stops as soon as this scope *declares*
        the key - which is right for a normal setting and wrong for one that can
        mean "no opinion here". An empty value is how a per-service override says
        that, and it has to fall through rather than resolve to "".
        """
        value = self.get(key)
        if value not in (None, ""):
            return value
        if self.parent is not None:
            return self.parent.get(key, fallback)
        return fallback

    def scoped(self, key: str, fallback: Any = None) -> Any:
        """Return an explicit value in this scope, otherwise its parent.

        Unlike :meth:`inherited`, this distinguishes a missing persisted value
        from a setting's default.  It is used by newly per-service policies so
        existing app-wide values remain compatible until a service is saved.
        """
        spec = self.spec_by_key.get(key)
        if spec is not None and spec.inherit_global:
            # UI, provider code and Core must use the same effective value,
            # including renamed service namespaces and explicitly empty targets.
            return self.get(key, fallback)
        if key in self._overrides:
            return self._overrides[key]
        stored = self._store.values_for(self.service_id)
        if key in stored:
            spec = self.spec_by_key.get(key)
            return spec.coerce(stored[key]) if spec else stored[key]
        if self.parent is not None:
            return self.parent.get(key, fallback)
        spec = self.spec_by_key.get(key)
        return spec.default if spec is not None else fallback

    # ------------------------------------------------------------- grouping
    def service_specs(self) -> list[Setting]:
        """This service's own settings.

        Compared by identity, not by key: a service may declare its own version
        of an app-wide key - a DRM choice that applies to it alone - and that is
        a different ``Setting`` object with its own options. Excluding by key
        would have hidden it, leaving a setting that could be read and never
        changed.
        """
        shared = {id(s) for s in TRACK_SETTINGS} | {id(s) for s in GLOBAL_SETTINGS}
        return [s for s in self.specs if id(s) not in shared]

    def track_specs(self) -> list[Setting]:
        track_keys = {s.key for s in TRACK_SETTINGS}
        return [s for s in self.specs if s.key in track_keys]


def global_settings(
    store: SettingsStore,
    overrides: dict[str, Any] | None = None,
    config: Any = None,
) -> Settings:
    """The app-wide settings scope."""
    dynamic = {setting.key: setting for setting in _vault_target_settings(config)}
    specs = [dynamic.get(setting.key, setting) for setting in GLOBAL_SETTINGS]
    return Settings(GLOBAL_SCOPE, specs, store, overrides)
