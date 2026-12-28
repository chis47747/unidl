"""Track presentation is an overlay, never the identity used to resume media."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

# Only descriptive hints may reach StreamInfo.extra. Network, filesystem,
# segment, credential and service-ownership fields are always parser-owned.
_FLAGS = frozenset({"audio_atmos", "subtitle_original", "sdh", "forced", "cc", "dub", "commentary", "descriptive"})
_TEXT = frozenset({"subtitle_kind", "audio_descriptor"})
_LABELS = ("language", "role", "name")


def presentation_hints(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    try:
        if len(json.dumps(value, allow_nan=False)) > 8192:
            return {}
    except (TypeError, ValueError, RecursionError):
        return {}
    result = {}
    for key, item in value.items():
        if key in _FLAGS and type(item) is bool:
            result[key] = item
        elif key in _TEXT and isinstance(item, str) and item.strip():
            result[key] = item.strip()
        elif key == "parser_hint":
            # This field is passive JSON, not unpacked into runtime options.
            result[key] = item
    return result


@dataclass(frozen=True, slots=True)
class TrackOverlay:
    original: tuple[str | None, str | None, str | None]
    original_hints: dict[str, Any]
    hints: dict[str, Any]

    @classmethod
    def apply(cls, stream, labels: Mapping[str, Any]) -> TrackOverlay:
        previous = stream.overlay
        original = previous.original if previous else (stream.language, stream.role, stream.name)
        for key in _LABELS:
            value = labels.get(key)
            if isinstance(value, str) and value.strip():
                setattr(stream, key, value.strip())
        hints = presentation_hints(labels.get("extra"))
        if labels.get("original_language") is True:
            hints["original_language"] = True
        original_hints = dict(previous.original_hints) if previous else {}
        for key in hints:
            if (not previous or key not in previous.hints) and key in stream.extra:
                original_hints[key] = stream.extra[key]
        stream.extra.update(hints)
        return cls(original, original_hints, {**(previous.hints if previous else {}), **hints})

    def document(self, stream) -> dict[str, Any]:
        result = {
            key: getattr(stream, key) for key, old in zip(_LABELS, self.original, strict=True)
            if getattr(stream, key) != old
        }
        hints = dict(self.hints)
        if hints.pop("original_language", False):
            result["original_language"] = True
        if hints:
            result["extra"] = hints
        return result

    def source(self, stream):
        extra = {key: value for key, value in stream.extra.items() if key not in self.hints}
        extra.update(self.original_hints)
        return replace(stream, **dict(zip(_LABELS, self.original, strict=True)), extra=extra, overlay=None)


def rendition_features(stream) -> tuple:
    """Output-relevant distinctions for both profile merge and renewal."""
    extra = stream.extra
    if stream.media_type == "audio":
        return (
            bool(extra.get("audio_atmos")), bool(extra.get("descriptive")),
            str(extra.get("audio_descriptor") or "").casefold(),
            bool(extra.get("original_language") or extra.get("is_original")),
        )
    if stream.media_type in {"subtitle", "subtitles", "text"}:
        return (
            str(extra.get("subtitle_kind") or "").casefold(), bool(extra.get("subtitle_original")),
            bool(extra.get("forced")), bool(extra.get("sdh")), bool(extra.get("cc")),
            bool(extra.get("dub")), bool(extra.get("commentary")),
            str(extra.get("hls_instream_id") or ""),
        )
    return ()
