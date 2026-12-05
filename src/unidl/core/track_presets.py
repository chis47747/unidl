"""Named track-selection presets (built-in + user-saved custom presets)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .settings import GLOBAL_SCOPE, TRACK_SETTINGS, Settings

TRACK_PRESET_KEYS = tuple(spec.key for spec in TRACK_SETTINGS)


@dataclass(frozen=True, slots=True)
class TrackPreset:
    """One named bundle of track-selection setting overrides."""

    id: str
    name: str
    description: str
    values: dict[str, Any]
    builtin: bool = False


BUILTIN_PRESETS: tuple[TrackPreset, ...] = (
    TrackPreset(
        id="archival_4k",
        name="Archival 4K",
        description="Best available resolution, HDR/DV, best audio, all matching subtitles.",
        values={
            "output_scope": "package",
            "video_selection": "best",
            "video_quality": "best",
            "video_range": "any",
            "audio_selection": "best",
            "subtitle_selection": "all",
        },
        builtin=True,
    ),
    TrackPreset(
        id="compact_1080p",
        name="Compact 1080p",
        description="Cap video at 1080p SDR with single best audio and subtitle.",
        values={
            "output_scope": "package",
            "video_selection": "best",
            "video_quality": "1080",
            "video_range": "sdr",
            "audio_selection": "best",
            "subtitle_selection": "best",
        },
        builtin=True,
    ),
    TrackPreset(
        id="subtitles_only",
        name="Subtitles only",
        description="Download all matching subtitles without video or audio.",
        values={
            "output_scope": "subtitle",
            "subtitle_selection": "all",
        },
        builtin=True,
    ),
    TrackPreset(
        id="audio_best",
        name="Audio only (Best)",
        description="Download only the highest-ranked matching audio track.",
        values={
            "output_scope": "audio",
            "audio_selection": "best",
        },
        builtin=True,
    ),
)


def _sanitize_values(raw: Mapping[str, Any]) -> dict[str, Any]:
    allowed = set(TRACK_PRESET_KEYS)
    return {k: v for k, v in raw.items() if k in allowed}


def load_custom_presets(store: Any) -> list[TrackPreset]:
    if store is None:
        return []
    inner = getattr(store, "store", None)
    target = inner if inner is not None else store
    values_for = getattr(target, "values_for", None)
    if not callable(values_for):
        return []
    raw = values_for(GLOBAL_SCOPE).get("track_presets")
    if not isinstance(raw, list):
        return []
    presets: list[TrackPreset] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        pid = str(item.get("id") or "").strip()
        name = str(item.get("name") or pid).strip()
        vals = item.get("values")
        if not pid or not name or not isinstance(vals, Mapping):
            continue
        clean = _sanitize_values(vals)
        if not clean:
            continue
        presets.append(
            TrackPreset(
                id=pid,
                name=name,
                description=str(item.get("description") or "Custom preset").strip(),
                values=clean,
                builtin=False,
            )
        )
    return presets


def list_presets(store: Any) -> list[TrackPreset]:
    return [*BUILTIN_PRESETS, *load_custom_presets(store)]


def save_custom_preset(store: Any, name: str, values: Mapping[str, Any], *, description: str = "") -> TrackPreset:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("Preset name cannot be empty.")
    clean_vals = _sanitize_values(values)
    if not clean_vals:
        raise ValueError("Preset must contain at least one track setting.")
    slug = "custom_" + "".join(ch.lower() if ch.isalnum() else "_" for ch in clean_name).strip("_")
    if slug == "custom_":
        slug = "custom_preset"
    existing = [p for p in load_custom_presets(store) if p.id != slug and p.name.casefold() != clean_name.casefold()]
    created = TrackPreset(
        id=slug,
        name=clean_name,
        description=description.strip() or "Custom saved preset",
        values=clean_vals,
        builtin=False,
    )
    existing.append(created)
    _write_custom_presets(store, existing)
    return created


def delete_custom_preset(store: Any, preset_id: str) -> bool:
    target = str(preset_id or "").strip()
    existing = load_custom_presets(store)
    kept = [p for p in existing if p.id != target]
    if len(kept) == len(existing):
        return False
    _write_custom_presets(store, kept)
    return True


def _write_custom_presets(store: Any, presets: list[TrackPreset]) -> None:
    inner = getattr(store, "store", None)
    target = inner if inner is not None else store
    put = getattr(target, "put", None)
    save = getattr(target, "save", None)
    if not callable(put):
        return
    serialized = [
        {"id": p.id, "name": p.name, "description": p.description, "values": dict(p.values)}
        for p in presets
    ]
    put(GLOBAL_SCOPE, "track_presets", serialized)
    if callable(save):
        save()


def snapshot_scope_track_values(scope: Settings) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in TRACK_PRESET_KEYS:
        if key in scope.spec_by_key:
            out[key] = scope.get(key)
    return out


def apply_preset_to_scope(scope: Settings, preset: TrackPreset, *, persist: bool = True) -> int:
    """Apply ``preset`` values onto ``scope`` and return how many settings were updated."""
    applied = 0
    for key, value in preset.values.items():
        if key not in scope.spec_by_key:
            continue
        scope.set(key, value, persist=persist)
        applied += 1
    return applied


__all__ = [
    "BUILTIN_PRESETS",
    "TRACK_PRESET_KEYS",
    "TrackPreset",
    "apply_preset_to_scope",
    "delete_custom_preset",
    "list_presets",
    "load_custom_presets",
    "save_custom_preset",
    "snapshot_scope_track_values",
]
