from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from .track_identity import TrackOverlay

DASH_SUBTITLE_PERIOD_ALIGNED = "dash_subtitle_period_aligned"
DASH_BOUNDED_AAC_PERIOD = "urn:unidl:dash:bounded-aac-period:1"


@dataclass(frozen=True, slots=True)
class DashSubtitlePeriod:
    start: float
    end: float | None
    presentation_offset: float


@dataclass(slots=True)
class SegmentInfo:
    url: str
    duration: float | None = None
    index: int | None = None
    byte_range: tuple[int, int] | None = None
    allow_range_status_200: bool = False
    data: bytes | None = None
    encrypted: bool = False
    encryption_scheme: str | None = None
    key_id: str | None = None
    key_uri: str | None = None
    key_iv: bytes | None = None
    program_date_time: str | None = None
    gap: bool = False
    discontinuity_after: bool = False
    timeline_time: int | None = None
    timeline_presentation_time: float | None = None
    # Internal: a URL handoff from a different origin must not regain the
    # original request's credentials when a range is later fetched directly.
    restrict_request_headers: bool = False
    # Timing belongs to this init, not to its position in the unfiltered MPD.
    dash_subtitle_period: DashSubtitlePeriod | None = None
    # Opt-in window of a zero-origin, independently playable AAC section.
    dash_audio_period_duration: float | None = None
    # Runtime-only markers keep pipe synchronization separate from native
    # sequence numbers (which HLS may use to derive its IV).
    live_generation: int = 0
    live_clock: tuple[str, float] | None = None
    vod_key_fingerprint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "duration": self.duration,
            "index": self.index,
            "timeline_time": self.timeline_time,
            "timeline_presentation_time": self.timeline_presentation_time,
            "byte_range": list(self.byte_range) if self.byte_range else None,
            "allow_range_status_200": self.allow_range_status_200,
            "inline_bytes": len(self.data) if self.data is not None else None,
            "encrypted": self.encrypted,
            "encryption_scheme": self.encryption_scheme,
            "key_id": self.key_id,
            "key_uri": self.key_uri,
            "key_iv": self.key_iv.hex() if self.key_iv else None,
            "program_date_time": self.program_date_time,
            "gap": self.gap,
            "discontinuity_after": self.discontinuity_after,
        }


@dataclass(slots=True)
class StreamInfo:
    manifest_type: str
    media_type: str = "unknown"
    url: str = ""
    original_url: str = ""
    id: str | None = None
    group_id: str | None = None
    name: str | None = None
    language: str | None = None
    role: str | None = None
    bandwidth: int | None = None
    codecs: str | None = None
    resolution: str | None = None
    frame_rate: float | None = None
    channels: str | None = None
    extension: str | None = None
    video_range: str | None = None
    duration: float | None = None
    size_bytes: int | None = None
    encrypted: bool = False
    encryption_scheme: str | None = None
    is_live: bool = False
    segments: list[SegmentInfo] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    #: Explicit stereoscopic video metadata, independent of HDR/Dolby Vision.
    is_3d: bool = False
    # Internal VOD authorization identity; never read from manifest JSON.
    vod_resume_id: str = ""
    vod_resume_generation: str = ""
    # Runtime only: remote identity is assigned before filtering, not loaded
    # from a provider document. Keep the pre-annotation labels for renewal.
    remote_track_id: str = ""
    remote_source_index: int | None = None
    overlay: TrackOverlay | None = field(default=None, repr=False, compare=False)
    preferred_source: bool = False

    def label_identity(self, *, exact: bool = False) -> str:
        # Scoped to one source record. Do not export session IDs, auth headers
        # or signed URLs as part of a label correction.
        url = self.url or ""
        parts = (self.media_type, self.id or "", self.group_id or "", url if exact else url.partition("?")[0])
        return hashlib.sha256(repr(parts).encode()).hexdigest()

    def apply_labels(self, labels: dict[str, Any]) -> None:
        self.overlay = TrackOverlay.apply(self, labels)

    def annotated_labels(self) -> dict[str, Any]:
        return self.overlay.document(self) if self.overlay else {}

    def source_track(self) -> StreamInfo:
        return self.overlay.source(self) if self.overlay else self

    @property
    def segments_count(self) -> int:
        return sum(1 for segment in self.segments if segment.index != -1)

    @property
    def total_duration(self) -> float | None:
        segment_total = sum(segment.duration or 0 for segment in self.segments)
        if segment_total > 0:
            return segment_total
        return self.duration

    @property
    def estimated_size_bytes(self) -> int | None:
        if self.size_bytes is not None:
            return self.size_bytes
        duration = self.total_duration
        if self.bandwidth and duration:
            return int(self.bandwidth * duration / 8)
        return None

    def display_prefix(self) -> str:
        media_type = self.media_type.lower()
        if media_type == "audio":
            return "Aud"
        if media_type in {"subtitle", "subtitles", "text"}:
            return "Sub"
        if media_type == "video":
            return "Vid"
        return "Med"

    def format_line(self, index: int | None = None, *, include_region: bool = True) -> str:
        """Describe a track; filters can omit computed language/region labels."""
        from .utils import (
            compact_join,
            format_bitrate,
            format_frame_rate,
            format_size,
            format_time,
            language_name,
            pretty_codec,
            track_language_label,
        )

        prefix = self.display_prefix()
        if self.encrypted:
            prefix = f"{prefix} *{self.encryption_scheme or 'ENC'}"

        language_label = (
            track_language_label(
                self.language, self.extra.get("audioTrackId"), self.group_id, self.id, self.name,
            )
            if include_region and self.media_type in {"audio", "subtitle", "subtitles", "text"}
            else None
        )
        provider_name = self.name
        if language_label and str(provider_name or "").strip().casefold() in {
            language_label.casefold(), str(language_name(self.language) or "").casefold(),
        }:
            provider_name = None
        descriptor = self.role or (self.name if self.media_type == "video" else None)
        common_tail: list[str | None] = [
            self.segment_summary(),
            descriptor,
            format_time(self.total_duration),
            self.video_range if self.media_type == "video" else None,
            format_size(self.estimated_size_bytes),
            "Encrypted" if self.encrypted else None,
        ]

        if self.media_type == "audio":
            display_id = self.group_id or self.id
            if (
                self.manifest_type == "dash"
                and self.id
                and self.group_id
                and self.id != self.group_id
                and self.group_id.lower() in self.id.lower()
            ):
                display_id = self.id
            display_name = provider_name if provider_name not in {display_id, self.group_id, self.id} else None
            codec_label = pretty_codec(self.codecs, self.media_type)
            if self.extra.get("audio_atmos") and codec_label in {"AC-3", "E-AC-3"}:
                codec_label = "E-AC-3 Atmos"
            parts = [
                display_id,
                format_bitrate(self.bandwidth),
                display_name,
                codec_label,
                self.language,
                language_label,
                f"{self.channels}CH" if self.channels else None,
                *common_tail,
            ]
        elif self.media_type in {"subtitle", "subtitles", "text"}:
            display_name = provider_name if provider_name not in {self.group_id, self.id} else None
            subtitle_kind = _subtitle_kind_label(self)
            descriptor_text = str(descriptor or "").casefold()
            if display_name:
                name_fold = display_name.casefold()
                if name_fold == descriptor_text or name_fold == subtitle_kind.casefold():
                    display_name = None
                elif descriptor_text and re.search(rf"\b{re.escape(name_fold)}\b", descriptor_text):
                    display_name = None
            parts = [
                self.group_id or self.id,
                self.language,
                language_label,
                display_name,
                pretty_codec(self.codecs, self.media_type),
                *common_tail,
            ]
            kind_tokens = [tok.strip().casefold() for tok in subtitle_kind.split("+") if tok.strip()]
            if not (descriptor_text and kind_tokens and all(tok in descriptor_text for tok in kind_tokens)):
                parts.append(subtitle_kind)
        else:
            actual_bitrate = self.extra.get("actual_bitrate")
            actual_bitrate_text = (
                f"actual {format_bitrate(int(actual_bitrate))}"
                if actual_bitrate
                else None
            )
            parts = [
                self.resolution,
                format_bitrate(self.bandwidth),
                actual_bitrate_text,
                format_frame_rate(self.frame_rate),
                pretty_codec(self.codecs, self.media_type),
                "3D" if self.media_type == "video" and self.is_3d else None,
                "Muxed Audio" if self.extra.get("muxed_audio") else None,
                *common_tail,
            ]

        line = f"{prefix} {compact_join(parts)}".strip()
        return f"[{index}] {line}" if index is not None else line

    def segment_summary(self) -> str | None:
        from .utils import format_segments

        count = self.segments_count
        if count <= 0:
            return None
        media_segments = [segment for segment in self.segments if segment.index != -1]
        byte_range_urls = {segment.url for segment in media_segments if segment.byte_range and segment.url}
        if (
            self.manifest_type in {"dash", "json", "direct"}
            and count > 1
            and media_segments
            and len(byte_range_urls) == 1
            and all(segment.byte_range for segment in media_segments)
            and not self.extra.get("dash_full_base_url_mode")
        ):
            return f"1 File / {count} Range" if count == 1 else f"1 File / {count} Ranges"
        return format_segments(count)

    def as_dict(self, include_segments: bool = False) -> dict[str, Any]:
        data = {
            "manifest_type": self.manifest_type,
            "media_type": self.media_type,
            "url": self.url,
            "original_url": self.original_url,
            "id": self.id,
            "group_id": self.group_id,
            "name": self.name,
            "language": self.language,
            "role": self.role,
            "bandwidth": self.bandwidth,
            "codecs": self.codecs,
            "resolution": self.resolution,
            "frame_rate": self.frame_rate,
            "channels": self.channels,
            "extension": self.extension,
            "video_range": self.video_range,
            "is_3d": self.is_3d,
            "duration": self.total_duration,
            "size_bytes": self.estimated_size_bytes,
            "encrypted": self.encrypted,
            "encryption_scheme": self.encryption_scheme,
            "is_live": self.is_live,
            "segments_count": self.segments_count,
            "extra": self.extra,
        }
        if include_segments:
            data["segments"] = [segment.as_dict() for segment in self.segments]
        return data


def subtitle_flags(stream: StreamInfo) -> set[str]:
    """Shared classification for display, selection, muxing and export. Never inspect URLs."""
    extra = getattr(stream, "extra", None) or {}
    raw = extra.get("raw") if isinstance(extra.get("raw"), dict) else {}

    def flag(key: str) -> bool | None:
        value = extra.get(key, raw.get(key))
        if value is None:
            return None
        if isinstance(value, str):
            return value.strip().casefold() in {"true", "yes", "1", "on", "y"}
        return bool(value)

    role = str(getattr(stream, "role", "") or "").strip().casefold()
    text = " ".join(
        str(item) for item in (
            getattr(stream, "id", ""), getattr(stream, "group_id", ""), getattr(stream, "name", ""),
            role, extra.get("characteristics"),
        ) if item and "://" not in str(item)
    ).casefold().replace("-", " ").replace("_", " ")
    compact = re.sub(r"[^a-z0-9]+", "", text)
    kind = str(extra.get("subtitle_kind") or "").strip().casefold().replace("-", "_")
    flags = set()
    if flag("forced") or flag("forced_track") or kind == "forced" or "forced" in compact:
        flags.add("forced")
    if flag("cc") or flag("closed_captions") or kind == "cc" or "closedcaption" in compact:
        flags.add("cc")
    if flag("sdh") or kind == "sdh" or (flag("sdh") is not False and (
        any(marker in compact for marker in ("sdh", "hearingimpaired", "describesmusicandsound", "transcribesspokendialog"))
        or "accessibility" in text
    )):
        flags.add("sdh")
    if (flag("dub") or flag("dubtitle") or role == "dub"
            or kind in {"dub", "dubbing", "dubtitle", "dubtitles", "dubbed"}
            or re.search(r"\b(?:dubtitle|dubtitles|dubbing|dubbed)\b|\(\s*dub\s*\)|\[\s*dub\s*\]", text)):
        flags.add("dub")
    if flag("commentary") or kind == "commentary" or "commentary" in compact:
        flags.add("commentary")
    if "audiodescription" in compact or "descriptive" in compact or kind == "audio_description":
        flags.add("audio_description")
    return flags


def subtitle_kinds(stream: StreamInfo) -> set[str]:
    kinds = subtitle_flags(stream)
    if "cc" in kinds:
        kinds.remove("cc")
        kinds.add("sdh")
    return kinds or {"normal"}


def _subtitle_kind_label(stream: StreamInfo) -> str:
    kinds = subtitle_kinds(stream)
    labels = (
        ("forced", "Forced"), ("sdh", "SDH"), ("dub", "Dubbing"),
        ("commentary", "Commentary"), ("audio_description", "Audio Description"),
    )
    return " + ".join(label for key, label in labels if key in kinds) or "Normal"
