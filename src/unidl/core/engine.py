"""UniDL Core orchestration and the native delivery boundary.

Everything download-shaped goes through the typed native backend, so services
never touch implementation details and the TUI never builds command lines by hand. This replaces the ~200 line
``format_command_bundle`` that had been copy-pasted into 90 scripts.
"""

from __future__ import annotations

import base64
import binascii
import contextvars
import hashlib
import json
import math
import mimetypes
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

from unidl.downloader import NativeDownloaderBackend, NativeManifestError, api
from unidl.downloader.captions import CAPTION_PROGRESS, CAPTION_WAITING
from unidl.downloader.models import SegmentInfo, StreamInfo
from unidl.downloader.mux_audio import normalize_default_audio, resolve_default_audio
from unidl.downloader.mux_subtitle import (
    normalize_default_subtitle,
    original_subtitle,
    resolve_default_subtitle,
)
from unidl.downloader.selection import SelectionOptions, SelectionResult, select_streams, select_streams_detailed
from unidl.downloader.utils import is_url, looks_like_h266, source_path

from ..downloader.cbcs_media.adapters import extract_sample_aes_kid
from ..downloader.sample_aes import uses_legacy_sample_aes
from . import cdmrules, exports, key_verification, vaults
from . import drm as drm_registry
from .cdm import WIDEVINE, CdmError
from .chapters import normalize_chapters
from .chapters import timestamp as chapter_timestamp
from .config import Config
from .delivery import (
    ArtifactEvent,
    CancellationToken,
    DeliveryHooks,
    DeliveryPlan,
    DeliverySource,
    DeliveryStatus,
    DownloadPolicy,
    LivePolicy,
    LiveSourceExpired,
    LiveSourceRenewal,
    MessageEvent,
    ParsedManifest,
    ParsePolicy,
    ParseRequest,
    PauseToken,
    PlaybackSourceRenewal,
    StageEvent,
    TrackDescriptor,
    TrackProgressEvent,
    VodSourceExpired,
)
from .delivery import (
    LiveKeyRequest as CoreLiveKeyRequest,
)
from .diagnostics import DebugRecorder, activate, safe_log_text
from .manifest_sources import manifest_json, merge_source_metadata, subtitle_source_identity, with_subtitle_sources
from .network import network_checkpoint, network_get
from .output_paths import finished_download_root, render_episode_folder, render_sports_folder
from .playback import Playback, inspectable_key_rows, normalize_live_record_limit
from .redact import redact
from .secureio import atomic_write_bytes, atomic_write_text, locked_path, private_directory, private_file, safe_filename
from .settings import Settings, license_action, normalize_drop_video_pattern
from .vault import KeyVault, normalize_hex, playready_kid_alias, split_pair, vault_service_id

LineSink = Callable[[str], None]
FrameSink = Callable[[list[str]], None]
LiveKeyInput = Callable[[str | None, object, object, str, str], str | None]

_DIRECT_AUDIO_EXTENSIONS = {".aac", ".ac3", ".eac3", ".flac", ".m4a", ".m4b", ".mp3", ".ogg", ".opus", ".wav"}
_MAX_ATTACHMENT_BYTES = 32 * 1024 * 1024

_OSC_ESCAPE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_C1_OSC_ESCAPE = re.compile(r"\x9d[^\x07\x9c]*(?:\x07|\x9c)")
_CSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_C1_CSI_ESCAPE = re.compile(r"\x9b[0-?]*[ -/]*[@-~]")
_ESCAPE = re.compile(r"\x1b[ -/]*[@-~]")


def _resolution_height(value: object) -> int:
    match = re.search(r"x(\d+)$", str(value or ""))
    return int(match.group(1)) if match else 0


def _optional_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    text = str(value or "").strip().lower()
    if text in {"true", "yes", "on", "1"}:
        return True
    if text in {"false", "no", "off", "0"}:
        return False
    return None


def _explicit_stream_encryption_state(stream: StreamInfo) -> bool | None:
    """Return a service-declared encryption state, if the manifest has one."""
    extra = getattr(stream, "extra", None)
    if not isinstance(extra, dict):
        return None
    raw = extra.get("raw")
    sources = [raw, extra] if isinstance(raw, dict) else [extra]
    for source in sources:
        for key in ("encrypted", "is_encrypted", "isEncrypted"):
            if key in source:
                state = _optional_bool(source.get(key))
                if state is not None:
                    return state
    return None


def _plain_terminal_text(value: object) -> str:
    """Remove terminal state changes from an embedded downloader message."""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _OSC_ESCAPE.sub("", text)
    text = _C1_OSC_ESCAPE.sub("", text)
    text = _CSI_ESCAPE.sub("", text)
    text = _C1_CSI_ESCAPE.sub("", text)
    text = _ESCAPE.sub("", text)
    return "".join(
        character
        for character in text
        if character in {"\n", "\t"}
        or (32 <= ord(character) < 127)
        or ord(character) >= 160
    )


@dataclass
class _DeliveryOverrides:
    append_url_params: bool = False
    ad_keywords: list[str] = field(default_factory=list)
    decode_audio_vivid: bool = False
    audio_vivid_decoder: str | None = None
    audio_vivid_decoder_args: str | None = None
    live_real_time_merge: bool | None = None
    live_keep_segments: bool | None = None
    live_pipe_mux: bool | None = None
    live_perform_as_vod: bool = False
    custom_range: str | None = None
    allow_hls_multi_ext_map: bool = False
    vgc: bool = False
    vgc_keep_opaque: bool = False


def _delivery_overrides(values: Sequence[str]) -> _DeliveryOverrides:
    """Turn the remaining service argv bridge into typed Core policy values."""
    result = _DeliveryOverrides()
    args = [str(value) for value in values]
    boolean_fields = {
        "--live-real-time-merge": "live_real_time_merge",
        "--live-keep-segments": "live_keep_segments",
        "--live-pipe-mux": "live_pipe_mux",
    }
    value_fields = {
        "--ad-keyword": "ad_keywords",
        "--audio-vivid-decoder": "audio_vivid_decoder",
        "--audio-vivid-decoder-args": "audio_vivid_decoder_args",
        "--custom-range": "custom_range",
    }
    index = 0
    while index < len(args):
        raw = args[index]
        flag, equals, inline = raw.partition("=")
        if flag in boolean_fields:
            value = True
            if equals:
                value = inline.strip().lower() not in {"0", "false", "no", "off"}
            elif index + 1 < len(args) and args[index + 1].strip().lower() in {
                "0",
                "1",
                "false",
                "no",
                "off",
                "on",
                "true",
                "yes",
            }:
                index += 1
                value = args[index].strip().lower() in {"1", "on", "true", "yes"}
            setattr(result, boolean_fields[flag], value)
        elif flag.startswith("--no-live-"):
            positive = "--live-" + flag.removeprefix("--no-live-")
            field_name = boolean_fields.get(positive)
            if field_name:
                setattr(result, field_name, False)
            else:
                raise ValueError(f"unsupported service delivery option: {raw}")
        elif flag in value_fields:
            if not equals:
                if index + 1 >= len(args):
                    raise ValueError(f"{flag} needs a value")
                index += 1
                inline = args[index]
            field_name = value_fields[flag]
            if field_name == "ad_keywords":
                result.ad_keywords.append(inline)
            else:
                setattr(result, field_name, inline)
        elif flag == "--append-url-params":
            result.append_url_params = True
        elif flag == "--decode-audio-vivid":
            result.decode_audio_vivid = True
        elif flag in {"--live-perform-as-vod", "--live-dvr-as-vod"}:
            result.live_perform_as_vod = True
        elif flag == "--allow-hls-multi-ext-map":
            result.allow_hls_multi_ext_map = True
        elif flag == "--vgc":
            result.vgc = True
        elif flag == "--vgc-keep-opaque":
            result.vgc_keep_opaque = True
        elif flag == "--force-ansi-console":
            # Rendering belongs to DeliveryHooks, never to a service policy.
            pass
        else:
            raise ValueError(
                f"unsupported service delivery option: {raw}; add a typed Core field"
            )
        index += 1
    return result


def _progress_size(value: int | None) -> str:
    if value is None:
        return "?"
    amount = float(max(0, value))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            precision = 0 if unit == "B" or amount >= 100 else 1
            return f"{amount:.{precision}f}{unit}"
        amount /= 1024
    return f"{amount:.1f}TB"


def _progress_clock(seconds: float | None) -> str:
    value = int(max(0, round(seconds or 0)))
    hours, remainder = divmod(value, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _progress_label(stream) -> str:
    media_type = str(getattr(stream, "media_type", "") or "track").lower()
    prefix = {
        "video": "Vid",
        "audio": "Aud",
        "subtitle": "Sub",
        "subtitles": "Sub",
        "text": "Sub",
    }.get(media_type, media_type[:3].title() or "Trk")
    if media_type == "video":
        details = [
            getattr(stream, "resolution", None), getattr(stream, "codecs", None),
            "3D" if getattr(stream, "is_3d", False) else None,
        ]
    elif media_type == "audio":
        details = [
            getattr(stream, "language", None),
            getattr(stream, "channels", None),
            getattr(stream, "codecs", None),
        ]
    else:
        details = [
            getattr(stream, "language", None),
            getattr(stream, "embedded_caption", None) or getattr(stream, "name", None),
        ]
    body = " ".join(str(value) for value in details if value)
    return f"{prefix} {body}".strip()


class _StructuredProgressScreen:
    """Render typed Core progress events without parsing terminal output."""

    def __init__(
        self,
        frame: FrameSink,
        width: Callable[[], int | None],
        tracks: Sequence[TrackDescriptor] = (),
        initial_updates: Sequence[TrackProgressEvent] = (),
    ) -> None:
        self._frame = frame
        self._width = width
        self._lock = threading.Lock()
        self._order: list[str] = []
        self._tracks = {track.track_id: track for track in tracks}
        # Publish a real initial picture as soon as delivery starts.  The native
        # downloader normally emits a zero-byte progress sample, but a concurrent
        # job can spend an arbitrary amount of time preparing its first request
        # (key setup, cache checks, or network discovery).  Without this seed the
        # TUI has enough state to show the bordered card while its body is empty.
        # That is particularly confusing when the user can already see the
        # ``Downloading`` status line above it.
        self._updates: dict[str, TrackProgressEvent] = {
            track.track_id: TrackProgressEvent(
                track_id=track.track_id,
                total_segments=1,
                live=bool(track.is_live),
                duration_seconds=(track.duration if track.is_live else None),
                status=CAPTION_WAITING if track.embedded_caption else ("Waiting" if track.is_live else "Downloading"),
            )
            for track in tracks
        }
        self._updates.update({update.track_id: update for update in initial_updates})
        self._status_rows: list[str] = []
        for track in tracks:
            if track.track_id not in self._order:
                self._order.append(track.track_id)
        if self._updates:
            self._frame(self._rows())

    def update(self, update: TrackProgressEvent) -> None:
        with self._lock:
            if update.track_id not in self._order:
                self._order.append(update.track_id)
            self._updates[update.track_id] = update
            rows = self._rows()
        self._frame(rows)

    def finish(self) -> None:
        self._frame([])

    def status(self, rows: Sequence[str]) -> None:
        """Show native post-processing state without replacing transfer rows."""
        clean = [_plain_terminal_text(row).strip() for row in rows]
        with self._lock:
            self._status_rows = [row for row in clean if row][-2:]
            rendered = self._rows()
        self._frame(rendered)

    def _rows(self) -> list[str]:
        updates = [self._updates[key] for key in self._order if key in self._updates]
        if not updates:
            return list(self._status_rows)
        width = max(40, int(self._width() or 100))
        records: list[tuple[str, float, str, str, str, str, str]] = []
        for update in updates:
            track = self._tracks.get(update.track_id)
            if update.status in CAPTION_PROGRESS:
                records.append((
                    _progress_label(track), 0.0, "", "", "", "", update.status,
                ))
                continue
            total, estimated = self._estimated_total(update, track)
            percent = self._percent(update, total)
            if not update.done:
                percent = min(99.0, percent)
            if update.live:
                total_clock = (
                    _progress_clock(update.duration_seconds)
                    if update.duration_seconds
                    else "--:--"
                )
                size = f"{_progress_clock(update.recorded_seconds)}/{total_clock}"
            else:
                downloaded = _progress_size(update.downloaded_bytes)
                estimate_mark = "~" if estimated and total is not None else ""
                size = f"{downloaded}/{estimate_mark}{_progress_size(total)}"
            segments = f"{update.completed_segments}/{update.total_segments or '?'}"
            speed = f"{_progress_size(int(update.speed_bytes_per_second or 0))}/s"
            eta_seconds = None if update.done else self._eta(update, total)
            eta = (
                f"ETA {_progress_clock(eta_seconds)}"
                if eta_seconds is not None
                else ""
            )
            records.append(
                (
                    _progress_label(track),
                    percent,
                    size,
                    segments,
                    speed,
                    eta,
                    ("Recorded ✓" if update.live else "Downloaded ✓") if update.done else (
                        ("Downloading ⣾" if update.status == "Downloading" else update.status)
                        if track is not None and track.manifest_type == "service" else ""
                    ),
                )
            )

        bar_width = 16 if width >= 104 else 10 if width >= 68 else 6
        size_width = max(len(record[2]) for record in records)
        longest_label = max(len(record[0]) for record in records)
        # Keep the VOD essentials even when the window is narrow. Segments,
        # speed and ETA are appended only when there is room for each whole field.
        fixed_tail = bar_width + 2 + 4 + 1 + size_width
        label_width = max(4, min(longest_label, 28, width - fixed_tail - 2))
        # Speed is the one live value that tells the user whether transfer is
        # actually moving.  On a narrow terminal the old append-only ordering
        # spent the remaining cells on the segment counter and then dropped
        # speed entirely.  Reserve room for it by shortening the label first;
        # ETA and the counter remain optional when the row is crowded.
        longest_speed = max((len(record[4]) for record in records), default=0)
        if longest_speed:
            speed_room = longest_speed + 1
            label_width = max(
                4,
                min(label_width, width - fixed_tail - 2 - speed_room),
            )
        rows: list[str] = []
        for label, percent, size, segments, speed, eta, done in records:
            if done in CAPTION_PROGRESS:
                icon = CAPTION_PROGRESS[done]
                state = f"{done} {icon}".rstrip()
                rows.append(f"{label[:max(4, width - len(state) - 3)]} | {state}")
                continue
            if len(label) > label_width:
                label = label[: max(1, label_width - 1)] + "…"
            filled = max(0, min(bar_width, round(bar_width * percent / 100)))
            bar = "━" * filled + "─" * (bar_width - filled)
            state = done.split(" ", 1)[0]
            percent_text = f"{percent:3.0f}%" if percent or state not in {"Downloading", "Failed", "Stopped", "Paused"} else " --%"
            row = f"{label:<{label_width}}  {bar} {percent_text} {size:<{size_width}}"
            # Keep completion / active status visible even on narrow cards;
            # speed stays ahead of optional counters for live rows.
            if state in {"Downloaded", "Recorded", "Done"}:
                reserve = (1 + len(done)) if done else 0
                for extra in (speed, segments):
                    if extra and len(row) + 1 + len(extra) + reserve <= width:
                        row += f" {extra}"
                if done and len(row) + 1 + len(done) <= width:
                    row += f" {done}"
            else:
                extras = (
                    (done, speed, segments, eta)
                    if state in {"Downloading", "Failed", "Stopped", "Paused"}
                    else (speed, segments, eta, done)
                )
                for extra in extras:
                    if extra and len(row) + 1 + len(extra) <= width:
                        row += f" {extra}"
            rows.append(row[:width])
        for status_row in self._status_rows:
            if len(status_row) > width and " | " in status_row:
                prefix, sep, tail = status_row.rpartition(" | ")
                keep = max(4, width - len(sep) - len(tail))
                if len(prefix) > keep:
                    prefix = prefix[: max(1, keep - 1)] + "…"
                rows.append(f"{prefix}{sep}{tail}"[:width])
            else:
                rows.append(status_row)
        return rows

    @staticmethod
    def _estimated_total(
        update: TrackProgressEvent,
        track: TrackDescriptor | None,
    ) -> tuple[int | None, bool]:
        if (
            update.total_bytes is not None
            and update.total_bytes > 0
            and update.downloaded_bytes <= update.total_bytes
        ):
            return update.total_bytes, False
        if update.done and update.downloaded_bytes > 0:
            return update.downloaded_bytes, False
        if (
            update.downloaded_bytes > 0
            and update.completed_segments > 0
            and update.total_segments
            and update.total_segments > 0
        ):
            estimated = round(
                update.downloaded_bytes
                * update.total_segments
                / update.completed_segments
            )
            return max(update.downloaded_bytes, estimated), True
        if track is not None and track.size_bytes is not None and track.size_bytes > 0:
            return max(update.downloaded_bytes, track.size_bytes), True
        return None, False

    @staticmethod
    def _percent(update: TrackProgressEvent, total_bytes: int | None) -> float:
        if update.done:
            return 100.0
        if update.live:
            if update.duration_seconds:
                return min(
                    100.0,
                    (update.recorded_seconds or 0)
                    / update.duration_seconds
                    * 100,
                )
            return 0.0
        if total_bytes:
            return min(100.0, update.downloaded_bytes / total_bytes * 100)
        if update.total_segments:
            return min(
                100.0,
                update.completed_segments / update.total_segments * 100,
            )
        return 0.0

    @staticmethod
    def _eta(update: TrackProgressEvent, total_bytes: int | None) -> float | None:
        if update.done:
            return 0.0
        if update.eta_seconds is not None:
            return max(0.0, update.eta_seconds)
        speed = float(update.speed_bytes_per_second or 0)
        if (
            total_bytes is not None
            and speed > 0
            and total_bytes >= update.downloaded_bytes
        ):
            return (total_bytes - update.downloaded_bytes) / speed
        if update.completed_segments > 0 and update.total_segments:
            seconds_per_segment = update.elapsed_seconds / update.completed_segments
            return (
                max(0, update.total_segments - update.completed_segments)
                * seconds_per_segment
            )
        return None


@dataclass
class TrackSet:
    """A parsed ladder plus what is currently chosen."""

    streams: list[StreamInfo] = field(default_factory=list)
    selected: list[StreamInfo] = field(default_factory=list)
    manifest: ParsedManifest | None = field(default=None, repr=False)
    #: The fully authorized service playback that produced each native stream.
    #: This is deliberately keyed by object identity: the backend keeps those
    #: native objects intact while merging/deduplicating manifests, and Core must
    #: be able to send a selected track back through the matching DRM token,
    #: endpoint and client session.  It never crosses the delivery boundary.
    origins: dict[int, Playback] = field(default_factory=dict, repr=False)
    #: Whether two or more service-authorized manifest profiles were actually
    #: parsed and merged into this ladder. This is provenance metadata only;
    #: Hybrid also supports a single manifest containing both layers.
    merged_profiles: bool = False
    #: The output-visible subset supplied by a service's post-parse filter.
    #: Keep the complete ``streams`` ladder intact for DRM, vault lookup and
    #: export provenance; only selection and the interactive picker use this
    #: view. ``None`` means that every parsed stream is visible.
    output_streams: list[StreamInfo] | None = field(default=None, repr=False)
    #: Service-owned tracks whose bytes are fetched by ``prepare_download``
    #: rather than by the native manifest downloader. They still participate
    #: in the normal picker and shared auto-selection rules.
    sidecars: list[StreamInfo] = field(default_factory=list, repr=False)
    #: Explanation kept when automatic hard constraints matched no track. The
    #: TUI uses it to reopen the manual picker instead of silently widening the
    #: user's request or cancelling the delivery.
    selection_error: str = field(default="", repr=False)

    @property
    def selectable_streams(self) -> list[StreamInfo]:
        """Streams eligible for output selection and the track picker."""
        visible = [*self.streams, *self.sidecars]
        return visible if self.output_streams is None else self.output_streams

    @property
    def video(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.media_type == "video"]

    @property
    def audio(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.media_type == "audio"]

    @property
    def subtitles(self) -> list[StreamInfo]:
        return [s for s in self.selectable_streams if s.media_type in {"subtitle", "subtitles", "text"}]

    def summary(self) -> str:
        streams = self.selectable_streams
        return (
            f"{len(self.selected)} selected / {len(streams)} total | "
            f"{sum(s.media_type == 'video' for s in streams)} video | "
            f"{sum(s.media_type == 'audio' for s in streams)} audio | "
            f"{sum(s.media_type in {'subtitle', 'subtitles', 'text'} for s in streams)} subtitle"
        )


#: the conventional exit code for "interrupted", which is what a cancel is
CANCELLED_EXIT = 130


@dataclass
class DownloadResult:
    exit_code: int
    output_dir: Path
    command: str
    artifacts: tuple[Path, ...] = ()
    failure: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    @property
    def cancelled(self) -> bool:
        """Stopped on request. Not a failure, and must not be reported as one."""
        return self.exit_code == CANCELLED_EXIT


def _folder_name(service: str) -> str:
    """A validated service id, or "" when there is nothing to name one."""
    raw = str(service or "").strip()
    if not raw:
        return ""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", raw):
        raise ValueError(f"invalid service folder name: {service!r}")
    return raw


def _service_debug_logging_enabled(service: object | None) -> bool:
    """Return the service author's debug-log policy without importing plugins."""
    if service is None:
        return True
    checker = getattr(service, "debug_logging_enabled", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:  # noqa: BLE001 - a plugin policy must never break a run
            return True
    return bool(getattr(service, "DEBUG_LOGGING", True))


def _live_pipe_mux_supported() -> bool:
    """Whether the real-time live muxer can create its input pipes."""

    # Windows is supported by the downloader's ctypes-backed named-pipe
    # adapter; POSIX hosts use ``os.mkfifo``.
    return os.name == "nt" or hasattr(os, "mkfifo")


def _spread_bitrate_samples(segments: Sequence[object], max_samples: int = 8) -> list[object]:
    """Return evenly spaced media segments, preserving their source order."""
    if not segments:
        return []
    limit = max(2, min(int(max_samples or 8), len(segments)))
    if len(segments) <= limit:
        selected = list(segments)
    else:
        positions = {
            round(index * (len(segments) - 1) / (limit - 1))
            for index in range(limit)
        }
        selected = [segments[index] for index in sorted(positions)]
    unique: list[object] = []
    seen: set[tuple[object, object]] = set()
    for segment in selected:
        key = (getattr(segment, "url", ""), getattr(segment, "byte_range", None))
        if key in seen:
            continue
        seen.add(key)
        unique.append(segment)
    return unique


def _measured_segment_size(response: object, expected_range: int | None) -> int | None:
    """Extract a complete segment size without mistaking a probe prefix for it."""
    if expected_range:
        return expected_range
    headers = getattr(response, "headers", {}) or {}
    content_range = str(headers.get("Content-Range", ""))
    match = re.search(r"bytes\s+\d+-\d+/(\d+)\s*$", content_range, flags=re.IGNORECASE)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    if getattr(response, "status_code", None) == 200:
        value = str(headers.get("Content-Length", ""))
        return int(value) if value.isdigit() else None
    return None


class Engine:
    def __init__(
        self,
        config: Config,
        log: LineSink | None = None,
        vault: KeyVault | None = None,
        vault_collection: vaults.Vaults | None = None,
    ):
        self.config = config
        self._log_sink: LineSink = log or (lambda _line: None)
        # A download can be embedded in Textual (and more than one task may be
        # queued).  Keep the diagnostic destination context-local instead of
        # swapping ``self.log`` for the duration of a run; swapping a shared
        # Engine's callback would make one task's URLs/headers land in another
        # task's log.  The normal TUI sink remains unchanged.
        self._debug_log_path: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
            "unidl_debug_log_path", default=None
        )
        self._debug_task_id: contextvars.ContextVar[str] = contextvars.ContextVar(
            "unidl_debug_task_id", default=""
        )
        self._debug_log_lock = threading.RLock()
        #: UniDL's native downloader implementation. Core execution below speaks
        #: only in DeliveryPlan/DeliveryEvent/DeliveryResult values.
        self.downloader = NativeDownloaderBackend()
        #: Where structured progress frames go. Without one, permanent messages
        #: still reach :attr:`log` and no terminal renderer is involved.
        self.frame: FrameSink | None = None
        #: How wide the progress panel is. The native formatter reads this through
        #: a context-local hook on every render, including after a window resize.
        self.frame_columns: int | None = None
        #: Manual fallback for a real live key rotation. The TUI supplies this;
        #: headless callers leave it empty and get a clear error after automatic
        #: vault/service resolution is exhausted.
        self.live_key_input: LiveKeyInput | None = None
        #: the local store. Still a single object because it is also the
        #: provenance record behind the key screen and the ``keys`` command,
        #: which a remote vault cannot answer.
        self.vault = vault if vault is not None else KeyVault(config.paths.keys_db)
        #: every configured vault, in preference order, for lookups and writes.
        #: With no ``key_vaults`` section this is exactly the local one.
        self.vaults = vault_collection or vaults.build(
            config,
            local=self.vault,
            log=lambda line: self.log(line),
        )
        # A shared TUI collection was built before this Engine got its live log
        # sink. Route later backend diagnostics to the current delivery screen.
        self.vaults.log = lambda line: self.log(line)

    @property
    def log(self) -> LineSink:
        """The public log callback, retaining the debug-file wrapper."""
        return self._emit_log

    @log.setter
    def log(self, sink: LineSink | None) -> None:
        # A few service/session paths replace ``engine.log`` after construction.
        # Keep that supported, but change only the host sink; replacing the
        # wrapper itself would silently disable debug persistence in the TUI.
        self._log_sink = sink or (lambda _line: None)

    def _emit_log(self, line: str) -> None:
        """Send a line to the host and, in debug mode, persist full diagnostics.

        The native downloader already writes its lower-level progress to the
        path in ``DownloadOptions.log_file_path``.  Core messages (service
        requests, DRM/vault decisions and manifest probing) used to bypass that
        path entirely, which made the debug switch appear ineffective.  Keep
        this deliberately independent of the TUI so headless and embedded runs
        receive the same evidence.
        """
        # A few offline/service tests construct ``Engine`` with
        # ``object.__new__`` and install only the public ``log`` callback.  Keep
        # that lightweight construction compatible with the diagnostic wrapper.
        sink = getattr(self, "_log_sink", None)
        if sink is not None:
            sink(line)
        path_var = getattr(self, "_debug_log_path", None)
        if path_var is None:
            return
        path = path_var.get()
        if path is None:
            return
        self._append_debug_line(path, line)

    def _append_debug_line(self, path: Path, line: str) -> None:
        """Append one or more diagnostic lines, tolerating unavailable storage."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            text = safe_log_text(line).replace("\r\n", "\n").replace("\r", "\n")
            with self._debug_log_lock, path.open("a", encoding="utf-8") as file:
                for entry in text.splitlines() or [""]:
                    task = self._debug_task_id.get()
                    marker = f" [{task}]" if task else ""
                    file.write(f"[{stamp}]{marker} {entry}\n")
        except OSError:
            # Diagnostics must never make an otherwise valid download fail (for
            # example, a read-only logs directory on a portable installation).
            return

    def _debug_log_start(self, path: Path, playback: Playback) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        from .binaries import collect_tool_versions
        from .diagnostics import current_recorder

        tool_versions = collect_tool_versions()
        with self._debug_log_lock, path.open("a", encoding="utf-8") as file:
            task = self._debug_task_id.get()
            marker = f" [{task}]" if task else ""
            file.write(f"[{stamp}]{marker} UniDL debug task start: {playback.save_name}\n")
            if tool_versions:
                summary = ", ".join(f"{name}={ver}" for name, ver in sorted(tool_versions.items()))
                file.write(f"[{stamp}]{marker} External tools: {summary}\n")
        recorder = current_recorder()
        if recorder is not None:
            recorder.record_event(
                "session.start",
                stage="init",
                save_name=playback.save_name,
                service=getattr(getattr(playback, "title", None), "service", ""),
                is_live=bool(getattr(playback, "is_live", False)),
                tools=tool_versions,
            )

    def _debug_log_end(self, path: Path, result: DownloadResult) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        status = "ok" if result.ok else ("cancelled" if result.cancelled else "failed")
        task = self._debug_task_id.get()
        marker = f" [{task}]" if task else ""
        with self._debug_log_lock, path.open("a", encoding="utf-8") as file:
            file.write(f"[{stamp}]{marker} UniDL debug task end: {status}\n")

    def shutdown_active_download(self) -> None:
        """Immediately release the native delivery owned by this engine."""
        shutdown = getattr(self.downloader, "shutdown_active_download", None)
        if callable(shutdown):
            shutdown()

    def interrupt_live_capture(self) -> bool:
        interrupt = getattr(self.downloader, "interrupt_live_capture", None)
        return bool(callable(interrupt) and interrupt())

    # ------------------------------------------------------------------- keys
    def fetch_manifest(self, playback: Playback) -> bytes | None:
        if playback.inline_manifest:
            return str(playback.inline_manifest).encode("utf-8")
        if not playback.manifest_url:
            return None
        if not is_url(str(playback.manifest_url)):
            return source_path(str(playback.manifest_url)).read_bytes()
        proxies = {"http": playback.proxy, "https": playback.proxy} if playback.proxy else None
        response = network_get(playback.manifest_url, headers=playback.headers, proxies=proxies, timeout=30)
        response.raise_for_status()
        return response.content

    def playback_input(self, playback: Playback) -> str:
        """Return the concrete input handed to UniDL.

        Some services receive an adaptive track inventory
        rather than an MPD/HLS URL.  ``Playback`` keeps that inventory as a dict,
        while UniDL deliberately accepts JSON through the same file-oriented
        input as every other manifest.  Materialising it here keeps services out
        of temp-file management and, importantly, gives parsing, command export
        and downloading the exact same input path.
        """
        if playback.inline_manifest:
            payload = str(playback.inline_manifest)
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
            stem = re.sub(r"[^A-Za-z0-9._-]+", ".", playback.save_name).strip(".") or "playback"
            directory = self.config.paths.temp / "manifests"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{stem}.{digest}.mpd"
            if not path.exists() or path.read_text("utf-8") != payload:
                path.write_text(payload, "utf-8")
            return str(path)
        if playback.json_manifest is not None:
            payload = manifest_json(playback.json_manifest)
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
            stem = re.sub(r"[^A-Za-z0-9._-]+", ".", playback.save_name).strip(".") or "playback"
            directory = private_directory(self.config.paths.temp / "json-manifests")
            path = directory / f"{stem}.{digest}.json"
            with locked_path(path):
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    raise ValueError("JSON manifest cache path must be a regular file, not a symlink.")
                if not path.exists() or path.read_text("utf-8") != payload:
                    atomic_write_text(path, payload)
                else:
                    private_file(path)
            return str(path)
        if playback.manifest_url:
            manifest = str(playback.manifest_url)
            if manifest.lstrip("\ufeff\r\n\t ").upper().startswith("#EXTM3U"):
                payload = manifest.rstrip() + "\n"
                digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
                stem = re.sub(r"[^A-Za-z0-9._-]+", ".", playback.save_name).strip(".") or "playback"
                directory = self.config.paths.temp / "manifests"
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / f"{stem}.{digest}.m3u8"
                if not path.exists() or path.read_text("utf-8") != payload:
                    path.write_text(payload, "utf-8")
                return str(path)
            return manifest
        return ""

    def fetch_init_segments(
        self,
        playback: Playback,
        tracks: TrackSet,
        *,
        maximum_size: int = 65_536,
        collect_all: bool = False,
    ) -> list[bytes]:
        """Fetch bounded initialization data from encrypted parsed tracks.

        Init URLs and byte ranges already came from unidl.downloader's manifest parser.
        A bounded streaming read avoids accidentally downloading a media file
        when a server ignores ``Range``; 64 KiB comfortably covers normal init
        segments while keeping this a metadata operation.
        """
        proxies = {"http": playback.proxy, "https": playback.proxy} if playback.proxy else None
        payloads: list[bytes] = []
        seen: set[tuple[str, tuple[int, int] | None]] = set()
        for stream in tracks.streams:
            if not stream.encrypted:
                continue
            if stream.manifest_type == "sabr":
                from ..downloader.embedding import proxy_scope
                from ..downloader.sabr_ump import probe_sabr_ump_key_bytes

                with proxy_scope(playback.proxy):
                    data = probe_sabr_ump_key_bytes(
                        stream, headers=dict(playback.headers), max_bytes=maximum_size,
                    )
                if data:
                    payloads.append(data)
                    if not collect_all:
                        return payloads
                continue
            segments = list(stream.segments)
            if not any(segment.index == -1 for segment in segments):
                raw = (stream.extra or {}).get("raw") or {}
                declared = raw.get("init_range") or raw.get("initRange") or {}
                if isinstance(declared, Mapping):
                    try:
                        start, end = int(declared["start"]), int(declared["end"])
                    except (KeyError, TypeError, ValueError):
                        pass
                    else:
                        if 0 <= start <= end and stream.url:
                            segments.insert(0, SegmentInfo(
                                url=stream.url, index=-1, byte_range=(start, end),
                            ))
            for segment in segments:
                if segment.index != -1:
                    continue
                byte_range = tuple(segment.byte_range) if segment.byte_range else None
                identity = (segment.url, byte_range)
                if identity in seen:
                    continue
                seen.add(identity)
                if segment.data:
                    payloads.append(bytes(segment.data[:maximum_size]))
                    if not collect_all:
                        return payloads
                    continue
                if not segment.url.startswith(("http://", "https://")):
                    continue
                headers = dict(playback.headers)
                if byte_range:
                    headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
                else:
                    headers["Range"] = f"bytes=0-{maximum_size - 1}"
                try:
                    with network_get(
                        segment.url,
                        headers=headers,
                        proxies=proxies,
                        timeout=30,
                        stream=True,
                    ) as response:
                        response.raise_for_status()
                        chunks: list[bytes] = []
                        total = 0
                        for chunk in response.iter_content(8192):
                            if not chunk:
                                continue
                            remaining = maximum_size - total
                            chunks.append(chunk[:remaining])
                            total += min(len(chunk), remaining)
                            if total >= maximum_size:
                                break
                        if chunks:
                            payloads.append(b"".join(chunks))
                except requests.RequestException as exc:
                    self.log(f"skipping an unreadable initialization segment: {exc}")
                if payloads and not collect_all:
                    # Different representations normally repeat the same PSSH;
                    # one successfully fetched init is enough to inspect first.
                    return payloads
        return payloads

    def reconcile_audio_channels(self, playback: Playback, tracks: TrackSet) -> None:
        """Prefer the selected MP4 init channel count over stale DASH metadata.

        A few origins publish an incorrect ``AudioChannelConfiguration`` while
        their fragmented MP4 ``mp4a`` sample entry is accurate.  Probe only the
        selected audio initializations, so ordinary manifests do not incur a
        request for every unselected rendition and true mono tracks remain mono.
        This is descriptive metadata only; media bytes and selection are unchanged.
        """
        from unidl.downloader.mp4_metadata import audio_channel_count_from_init

        proxies = {"http": playback.proxy, "https": playback.proxy} if playback.proxy else None
        for stream in tracks.selected:
            if stream.media_type != "audio":
                continue
            # E-AC-3/AC-3 carries its authoritative channel layout in the
            # codec-specific bitstream.  The generic ISO-BMFF sample-entry
            # field is commonly left at 2 for these ``enca`` tracks (Amazon
            # exposes this exact shape), so probing it would turn a real 5.1
            # track into a misleading stereo filename. Keep the DASH value.
            codec_key = re.sub(r"[^a-z0-9]+", "", str(stream.codecs or "").lower())
            if any(token in codec_key for token in ("eac3", "ec3", "ac3")):
                continue
            if stream.extra.get("_audio_channels_reconciled"):
                continue
            stream.extra["_audio_channels_reconciled"] = True
            initialization = next((segment for segment in stream.segments if segment.index == -1), None)
            if initialization is None:
                continue
            payload = bytes(initialization.data or b"")
            if not payload and initialization.url.startswith(("http://", "https://")):
                headers = dict(playback.headers)
                if initialization.byte_range:
                    headers["Range"] = f"bytes={initialization.byte_range[0]}-{initialization.byte_range[1]}"
                else:
                    headers["Range"] = "bytes=0-65535"
                try:
                    response = network_get(
                        initialization.url,
                        headers=headers,
                        proxies=proxies,
                        timeout=30,
                    )
                    response.raise_for_status()
                    payload = response.content[:65_536]
                except requests.RequestException as exc:
                    self.log(f"audio channel metadata probe skipped: {exc}")
                    continue
            count = audio_channel_count_from_init(payload)
            if count is None:
                continue
            declared = str(stream.channels or "").strip()
            if declared == str(count):
                continue
            if declared:
                stream.extra["channels_manifest"] = declared
            stream.extra["channels_source"] = "MP4 init sample entry"
            stream.channels = str(count)
            self.log(
                f"audio channel metadata corrected: DASH={declared or 'unknown'}, MP4 init={count}"
            )

    def _probe_video_range_during_bitrate_measurement(
        self,
        playback: Playback,
        tracks: TrackSet,
        stream: StreamInfo,
        proxies: dict[str, str] | None,
    ) -> None:
        """Read init colour metadata as part of the enabled bitrate probe."""
        if str(stream.video_range or "").strip().upper() not in {"", "SDR"}:
            return
        initialization = next((segment for segment in stream.segments if segment.index == -1), None)
        if initialization is None:
            return
        from unidl.downloader.mp4_metadata import video_range_from_init

        payload = bytes(initialization.data or b"")
        origin = tracks.origins.get(id(stream), playback)
        if not payload and initialization.url.startswith(("http://", "https://")):
            headers = dict(origin.headers)
            if initialization.byte_range:
                headers["Range"] = f"bytes={initialization.byte_range[0]}-{initialization.byte_range[1]}"
            else:
                headers["Range"] = "bytes=0-65535"
            try:
                with network_get(
                    initialization.url,
                    headers=headers,
                    proxies=proxies,
                    timeout=30,
                    stream=True,
                ) as response:
                    response.raise_for_status()
                    if hasattr(response, "iter_content"):
                        chunks: list[bytes] = []
                        total = 0
                        for chunk in response.iter_content(8192):
                            if not chunk:
                                continue
                            remaining = 65_536 - total
                            chunks.append(chunk[:remaining])
                            total += min(len(chunk), remaining)
                            if total >= 65_536:
                                break
                        payload = b"".join(chunks)
                    else:
                        payload = bytes(getattr(response, "content", b""))[:65_536]
            except requests.RequestException as exc:
                self.log(f"video color metadata probe skipped: {exc}")
                return
        detected = video_range_from_init(payload)
        if detected and detected != str(stream.video_range or "").strip().upper():
            stream.video_range = detected
            stream.extra["video_range_source"] = "MP4 init colour/VUI via bitrate probe"
            self.log(f"video color metadata corrected during bitrate probe: {detected}")

    def measure_video_bitrates(self, playback: Playback, tracks: TrackSet) -> None:
        """Measure selected video bitrate from response sizes without downloading media.

        Manifest ``bandwidth`` is a provider estimate. For the final selected
        video tracks, use the response's Content-Range or Content-Length and
        the segment duration. The same bounded probe also reads missing MP4 init
        colour metadata, so the final track display and release name can correct
        a provisional SDR label without a separate manifest-stage request.
        Range requests are capped to a small prefix, so a one-segment VOD is
        never downloaded in full just to measure its bitrate.
        """
        proxies = {"http": playback.proxy, "https": playback.proxy} if playback.proxy else None
        for stream in tracks.selected:
            if stream.media_type != "video" or stream.extra.get("_video_bitrate_measured"):
                continue
            stream.extra["_video_bitrate_measured"] = True
            self._probe_video_range_during_bitrate_measurement(playback, tracks, stream, proxies)
            media_segments = [
                segment
                for segment in stream.segments
                if segment.index != -1
                and segment.url.startswith(("http://", "https://"))
            ]
            fallback_duration = (
                float(stream.duration) / len(media_segments)
                if len(media_segments) > 1 and stream.duration and stream.duration > 0
                else None
            )
            # Sample throughout the presentation. The first few DASH segments
            # can be a quiet intro and are not representative of a long VBR
            # title.
            samples = _spread_bitrate_samples(media_segments, max_samples=8)
            measured_samples: list[tuple[int, float]] = []
            for segment in samples:
                duration = float(segment.duration or fallback_duration or 0)
                if duration <= 0:
                    continue
                origin = tracks.origins.get(id(stream), playback)
                cached_size = key_verification.sample_size(playback, origin, segment)
                if cached_size:
                    measured_samples.append((cached_size, duration))
                    continue
                headers = dict(playback.headers)
                expected_range = None
                if segment.byte_range:
                    start, end = segment.byte_range
                    expected_range = max(0, end - start + 1)
                    headers["Range"] = f"bytes={start}-{end}"
                else:
                    # Use a small prefix only when the origin reports the
                    # complete segment size in Content-Range.
                    headers["Range"] = "bytes=0-1048575"
                try:
                    with network_get(
                        segment.url,
                        headers=headers,
                        proxies=proxies,
                        timeout=30,
                        stream=True,
                    ) as response:
                        response.raise_for_status()
                        measured_size = _measured_segment_size(response, expected_range)
                except requests.RequestException as exc:
                    self.log(f"video bitrate probe skipped: {exc}")
                    break
                if measured_size is None or measured_size <= 0:
                    continue
                measured_samples.append((measured_size, duration))
            if not measured_samples or (len(media_segments) > 1 and len(measured_samples) < 2):
                continue
            total_bytes = sum(size for size, _duration in measured_samples)
            total_duration = sum(duration for _size, duration in measured_samples)
            if total_bytes and total_duration > 0:
                measured = round(total_bytes * 8 / total_duration)
                manifest = int(stream.bandwidth or 0)
                if manifest and (measured < manifest // 4 or measured > manifest * 4):
                    self.log(
                        f"video bitrate probe rejected as unreliable: "
                        f"{measured}bps vs manifest {manifest}bps"
                    )
                    continue
                stream.extra["actual_bitrate"] = measured
                stream.extra["actual_bitrate_source"] = "distributed media segment samples"
                stream.extra["actual_bitrate_sample_count"] = len(measured_samples)

    @staticmethod
    def _apply_playback_drm_hint(
        playback: Playback,
        streams: Sequence[StreamInfo],
    ) -> None:
        """Propagate service-level DRM to manifests that omit ContentProtection.

        Some TV360 DASH documents contain only SegmentTemplate URLs. The playback
        response is still authoritative in that case: ``isDrm`` selects a license
        flow while the init segment carries the actual CENC metadata. Leaving the
        parsed streams marked clear prevents Core from fetching that init data.
        """
        drm = playback.drm
        if drm is None or not drm.needs_license:
            return
        drm_context = drm.context or {}
        video_only = bool(drm_context.get("drm_hint_video_only"))
        hint_audio = bool(drm_context.get("drm_hint_audio") or drm_context.get("drm_hint_all_tracks"))
        for stream in streams:
            if stream.media_type not in ({"video"} if video_only else {"video", "audio"}):
                continue
            # A DASH/ISM parser has per-rendition evidence: an audio stream with
            # materialized clear segments is not made encrypted merely because
            # the selected video uses DRM. Services whose packager omits all
            # protection metadata for encrypted audio can opt in with
            # ``drm_hint_audio`` (or ``drm_hint_all_tracks``) in DrmInfo.context.
            # HLS keeps the old fallback because its master-level DRM metadata
            # commonly arrives before child playlists expose their key lines.
            if (
                stream.media_type == "audio"
                and stream.manifest_type in {"dash", "ism"}
                and stream.segments
                and any(segment.index != -1 for segment in stream.segments)
                and not hint_audio
                and not any(segment.encrypted for segment in stream.segments)
            ):
                continue
            # A service-owned JSON manifest can carry an explicit per-track
            # encryption flag.  Do not turn a declared clear track into an
            # encrypted one merely because the surrounding playback uses DRM;
            # Netflix, for example, protects video while serving clear audio
            # with bookkeeping KIDs in the init metadata.
            if _explicit_stream_encryption_state(stream) is False:
                stream.encrypted = False
                stream.encryption_scheme = None
                stream.extra.pop("key_ids", None)
                stream.extra.pop("key_id", None)
                for segment in stream.segments:
                    segment.encrypted = False
                    segment.encryption_scheme = None
                    segment.key_id = None
                continue
            stream.encrypted = True
            stream.encryption_scheme = stream.encryption_scheme or "CENC"
            has_per_segment_bbts = (
                (stream.encryption_scheme or "").upper() == "BBTS"
                and any(
                    (segment.encryption_scheme or "").upper() == "BBTS"
                    or urlsplit(segment.url).path.lower().endswith(".bbts")
                    for segment in stream.segments
                )
            )
            for segment in stream.segments:
                if has_per_segment_bbts and not segment.encrypted and not segment.encryption_scheme:
                    continue
                segment.encrypted = True
                segment.encryption_scheme = segment.encryption_scheme or stream.encryption_scheme

    @staticmethod
    def _mark_tracks_clear(tracks: TrackSet | None) -> None:
        """Undo a service DRM hint after the authorized init proves clear."""
        if tracks is None:
            return
        for stream in tracks.streams:
            stream.encrypted = False
            stream.encryption_scheme = None
            for segment in stream.segments:
                segment.encrypted = False
                segment.encryption_scheme = None
                segment.key_id = None

    def _init_data_from_playlist(
        self, playback: Playback, system, tracks: TrackSet | None = None
    ) -> str | None:
        """Read DRM init data out of an HLS playlist.

        Three places, and which ones are read depends on the system. A master
        playlist may announce the key up front with ``EXT-X-SESSION-KEY``, which is
        what Disney+ does and is the cheap answer. For a system whose init data is
        per key id, the playlists in the encrypted licence inventory are read first:
        an audio rendition and a video rendition can carry different keys, and each
        PlayReady exchange only answers for the header it was made with, so reading
        the master alone gets one of the two keys and no sign that the other exists.

        Shared output selection is intentionally absent here. A service that needs
        a narrower plan must supply its own licence-track/profile setting and init
        data hook rather than borrowing UniDL's eventual download selection.

        When nothing announces a key, the first couple of variants are followed, for
        the services that put ``EXT-X-KEY`` only in their media playlists.
        """
        drm = playback.drm
        if drm is None:
            return None
        selected = drm.context.get("license_inventory_mode") == "selected"
        scan_marker = f"init_data_scanned_{system.id}"
        if selected and drm.context.get(scan_marker):
            return drm_registry.init_data_for(drm, system.id)
        self.log("Reading the playlist for DRM init data")
        text = self._fetch_text(playback, playback.manifest_url)
        if not text:
            return None
        manifest_base = playback.manifest_base_url or playback.manifest_url
        resolved: str | None = None
        missing_media_init = False
        if selected and system.id == WIDEVINE:
            drm.pssh = None
            drm.context["pssh_values"] = []
            drm.context.pop("selected_license_pssh", None)
        for url in self._license_playlists(playback, system, tracks):
            media = self._fetch_text(playback, url)
            if media:
                from . import playready, pssh

                media_objects = (
                    pssh.all_from_hls(media) if system.id == WIDEVINE
                    else playready.playready_objects_from_hls(media)
                )
                missing_media_init |= not bool(media_objects)
                resolved = system.extract(media, drm, self.log) or resolved
        if selected:
            # Exact media init data wins. A session key is a fallback, not an
            # excuse to walk unselected variants.
            expected = {normalize_hex(kid) for kid in drm.context.get("license_track_kids") or []} - {""}
            missing = expected - set(self._drm_key_ids(playback))
            if not resolved or missing:
                if system.id == WIDEVINE:
                    from . import pssh as pssh_tools

                    values = pssh_tools.all_from_hls(text)
                    wanted = set(drm.context.get("license_track_kids") or [])
                    values = [value for value in values if drm_registry.widevine_kids(value) & (missing or wanted)] or (
                        values if not resolved and len(values) == 1 else []
                    )
                    if values:
                        drm.context["pssh_values"] = list(dict.fromkeys([*(drm.context.get("pssh_values") or []), *values]))
                        drm.pssh = drm.context["pssh_values"][0]
                        drm.context["selected_license_pssh"] = True
                        resolved = drm.pssh
                else:
                    resolved = system.extract(text, drm, self.log)
            if (
                not resolved or expected - set(self._drm_key_ids(playback))
                or (not expected and missing_media_init)
            ) and tracks is not None:
                for payload in self.fetch_init_segments(playback, tracks, collect_all=True):
                    resolved = system.extract(payload, drm, self.log) or resolved
            drm.context[scan_marker] = True
            return resolved
        # the master last, so a per-track key line is what the first exchange uses
        # and the master's is the fallback - the order the legacy scripts used
        resolved = system.extract(text, drm, self.log) or resolved
        if system.collect_init_segments and tracks is not None:
            expected = {normalize_hex(kid) for kid in drm.context.get("license_track_kids") or []} - {""}
            if expected - set(self._drm_key_ids(playback)) or (not expected and missing_media_init):
                for payload in self.fetch_init_segments(playback, tracks, collect_all=True):
                    resolved = system.extract(payload, drm, self.log) or resolved
            drm.context[scan_marker] = True
        if resolved or "#EXT-X-STREAM-INF" not in text:
            return resolved
        append_query = "--append-url-params" in playback.extra_args
        for variant in _hls_variants(text, manifest_base, append_query=append_query)[:2]:
            media = self._fetch_text(playback, variant)
            if not media:
                continue
            resolved = system.extract(media, drm, self.log)
            if resolved:
                self.log("DRM init data came from a variant playlist")
                return resolved
        return None

    def _license_playlists(
        self, playback: Playback, system, tracks: TrackSet | None
    ) -> list[str]:
        """Media playlists in the explicit licence inventory.

        Before follows the system's collection policy; After follows the
        selected encrypted inventory for both WV and PR.
        """
        selected = playback.drm is not None and playback.drm.context.get("license_inventory_mode") == "selected"
        if (not system.collect_init_segments and not selected) or tracks is None:
            return []
        inventory = [stream for stream in tracks.streams if stream.encrypted]
        manifest_base = playback.manifest_base_url or playback.manifest_url
        urls: list[str] = []
        for stream in inventory:
            target = str(stream.url or stream.original_url or "").strip()
            if not target:
                continue
            absolute = _hls_url(
                manifest_base,
                target,
                append_query="--append-url-params" in playback.extra_args,
            )
            if absolute == playback.manifest_url or absolute in urls:
                continue
            if _looks_like_hls(absolute):
                urls.append(absolute)
        if urls:
            self.log(f"Reading {len(urls)} license playlist(s) for per-key init data")
        return urls

    def _fetch_text(self, playback: Playback, url: str) -> str:
        # A service may snapshot the authorized master locally. Keep DRM
        # inspection on that snapshot too; only child playlists and segments
        # should use the network after this point.
        if str(url) == str(playback.manifest_url) and (
            playback.inline_manifest
            or not is_url(str(playback.manifest_url or ""))
        ):
            payload = self.fetch_manifest(playback) or b""
            return payload.decode("utf-8-sig", errors="replace")
        proxies = {"http": playback.proxy, "https": playback.proxy} if playback.proxy else None
        try:
            response = network_get(url, headers=playback.headers, proxies=proxies, timeout=30)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise CdmError(f"Could not fetch playlist: {exc}") from exc
        return response.text

    def resolve_init_data(self, playback: Playback, tracks: TrackSet | None = None) -> str | None:
        """Fill DRM init data from MPD, initialization segment, then KID fallback.

        What "init data" means is the system's business: a PSSH box for Widevine,
        a WRM header for PlayReady, a licence ticket for MonaLisa. Which field it
        lands in, and whether a manifest can supply it at all, are both asked of
        the registry - so a system with no manifest step states that once, where
        it is declared, instead of being identified here by elimination.
        """
        drm = playback.drm
        if drm is None:
            return None
        wanted = drm.system or WIDEVINE
        system = drm_registry.get(wanted)
        selected = drm.context.get("license_inventory_mode") == "selected"
        if wanted == WIDEVINE and selected:
            drm_registry.scope_widevine_init_data(drm)
        if wanted == drm_registry.PLAYREADY and drm.context.get("license_inventory_mode") == "selected":
            drm_registry.scope_playready_init_data(drm)
        existing = drm_registry.init_data_for(drm, wanted)
        if existing and drm.context.get("license_action") == "custom":
            return existing
        existing_headers = drm.context.get("wrm_headers") or []
        init_scan_marker = f"init_data_scanned_{wanted}"
        needs_more_headers = len(existing_headers) <= 1
        if wanted == drm_registry.PLAYREADY or selected:
            from . import playready

            expected = {
                playready.canonical_kid(str(kid))
                for kid in drm.context.get("license_track_kids") or []
            } - {""}
            covered = set(self._drm_key_ids(playback))
            if expected:
                needs_more_headers = not expected <= covered
        needs_playready_collection = bool(
            existing
            and system is not None
            and (system.collect_init_segments or selected)
            and tracks is not None
            and needs_more_headers
            and not drm.context.get(init_scan_marker)
        )
        hls_inventory = tracks is not None and any(
            stream.encrypted and stream.manifest_type == "hls" for stream in tracks.streams
        )
        hls_source = bool(playback.manifest_url and (_looks_like_hls(playback.manifest_url) or hls_inventory))
        if (
            selected or (system is not None and system.collect_init_segments and hls_source)
        ) and tracks is not None and not drm.context.get(init_scan_marker):
            needs_playready_collection = True
        if existing and not needs_playready_collection:
            return existing
        if system is None or system.extract is None:
            return existing
        if (
            not playback.inline_manifest and not playback.manifest_url
            and playback.json_manifest is None
        ):
            return None
        if hls_source:
            # HLS does carry init data, in an EXT-X-KEY/EXT-X-SESSION-KEY attribute
            # rather than in XML. Skipping the fetch here is what made Disney+ report
            # "no PSSH found in the manifest" about a playlist that announces one.
            return self._init_data_from_playlist(playback, system, tracks)

        # Everything else is worth fetching: this used to require ".mpd" in the URL,
        # and a service that serves DASH from a path without it - Plex serves
        # /library/parts/<id>-dash - was told "no PSSH found in the manifest" about a
        # manifest nobody had looked at.
        self.log(
            "Reading inline manifest for DRM init data"
            if playback.inline_manifest
            else "Fetching manifest for DRM init data"
        )
        try:
            manifest = (
                b"" if playback.json_manifest is not None
                else self.fetch_manifest(playback) or b""
            )
        except requests.RequestException as exc:
            raise CdmError(f"Could not fetch manifest: {exc}") from exc

        resolved = system.extract(manifest, drm, self.log)
        missing_selected_headers = False
        if wanted == drm_registry.PLAYREADY or selected:
            from . import playready

            expected = {
                playready.canonical_kid(str(kid))
                for kid in drm.context.get("license_track_kids") or []
            } - {""}
            missing_selected_headers = bool(expected - set(self._drm_key_ids(playback)))
        if (resolved and not missing_selected_headers) or tracks is None:
            if resolved and (system.collect_init_segments or selected):
                drm.context[init_scan_marker] = True
            return resolved

        self.log("Fetching initialization segment for DRM init data")
        init_result: str | None = None
        init_payloads: list[bytes] = []
        try:
            init_payloads = self.fetch_init_segments(
                playback,
                tracks,
                collect_all=system.collect_init_segments or selected,
            )
            for init_data in init_payloads:
                resolved = system.extract(init_data, drm, self.log)
                if resolved:
                    init_result = resolved
                    if not system.collect_init_segments and not selected:
                        return resolved
        finally:
            if system.collect_init_segments or selected:
                # A second vault check in the same delivery must not fetch the
                # same MPD and init resources again. New playback contexts get a
                # fresh marker, so this does not suppress a later authorization.
                drm.context[init_scan_marker] = True

        if init_result:
            return init_result

        if wanted == WIDEVINE:
            from . import pssh as pssh_tools

            key_ids = (
                self.downloader.key_ids([stream for stream in tracks.streams if stream.encrypted])
                if selected else pssh_tools.key_ids_from_mpd(manifest)
            )
            if not key_ids:
                key_ids = self.downloader.key_ids(
                    [stream for stream in tracks.streams if stream.encrypted]
                )
            if not key_ids:
                for init_data in init_payloads:
                    key_ids.extend(pssh_tools.key_ids_from_init_segment(init_data))
                key_ids = list(dict.fromkeys(key_ids))
            fallback = pssh_tools.from_key_ids(key_ids)
            if fallback:
                drm.pssh = fallback
                if selected:
                    drm.context["pssh_values"] = [fallback]
                    drm.context["selected_license_pssh"] = True
                self.log("Widevine: built a KID-only fallback PSSH")
                return fallback
        if init_payloads:
            from . import pssh as pssh_tools

            if not any(pssh_tools.init_segment_has_protection(data) for data in init_payloads):
                drm.clear = True
                drm.pssh = None
                drm.wrm_header = None
                self._mark_tracks_clear(tracks)
                self.log("DRM metadata absent and init segment is clear; skipping license")
                return None
        return resolved


    @staticmethod
    def vault_use(settings: Settings | None) -> tuple[bool, bool]:
        """Which vaults may be used: ``(local, remote)``.

        Two switches, because they are two different decisions. Reading a local
        file is free and private; reaching a remote vault is a network call that
        also sends keys somewhere. ``None`` settings - a check script, a caller
        with no scope - means local only, which is the safe reading of "no opinion":
        nothing leaves the machine because nobody asked for it to.
        """
        if settings is None:
            return True, False
        getter = getattr(settings, "scoped", None) or settings.get
        return (
            bool(getter("local_vault", True)),
            bool(getter("remote_vault", False)),
        )

    @staticmethod
    def remote_vault_operation_enabled(
        settings: Settings | None,
        operation: str,
    ) -> bool:
        """Return whether one remote operation is allowed by policy.

        ``remote_vault`` remains the master network/write safety gate for
        compatibility. The granular switches only narrow it; an unset new key
        defaults to the historical behavior so existing configurations do not
        silently change when upgraded.
        """
        if settings is None:
            return False
        # Home-screen search is an explicit, user-triggered network action and
        # historically remained available when the automatic playback/write
        # master gate was off. Its own switch is the permission boundary; the
        # other operations remain behind ``remote_vault``.
        getter = getattr(settings, "scoped", None) or settings.get
        if operation == "search":
            return bool(getter("remote_vault_home_search", True))
        if not bool(getter("remote_vault", False)):
            return False
        key = {
            "lookup": "remote_vault_auto_lookup",
            "store": "remote_vault_auto_store",
            "search": "remote_vault_home_search",
            "manual_add": "remote_vault_manual_add",
        }.get(operation)
        if key is None:
            raise ValueError(f"unknown remote vault operation: {operation!r}")
        return bool(getter(key, True))

    @staticmethod
    def vault_targets(
        settings: Settings | None,
    ) -> tuple[
        bool,
        bool,
        tuple[str, ...] | None,
        tuple[str, ...] | None,
        tuple[str, ...] | None,
        tuple[str, ...] | None,
    ]:
        """Return master switches plus read and write vault name filters.

        The old boolean switches remain the safety gates.  The two target
        settings narrow those gates to named vaults; ``None`` means every vault
        in that category and ``()`` means none.
        """
        getter = (
            (getattr(settings, "scoped", None) or settings.get)
            if settings is not None
            else None
        )
        use_local = bool(getter("local_vault", True)) if getter is not None else True
        use_remote = Engine.remote_vault_operation_enabled(settings, "lookup")
        if settings is None:
            # No policy grants remote writes. Keep the same explicit disabled
            # marker used by the master/auto-store gates below.
            return use_local, use_remote, None, None, None, ()
        read = vaults.parse_targets(getter("vault_read_targets", ""))
        write = vaults.parse_targets(getter("vault_write_targets", ""))
        write_remote = Engine.remote_vault_operation_enabled(settings, "store")
        return use_local, use_remote, read, read, write, write if write_remote else ()

    @staticmethod
    def vault_reads(settings: Settings | None) -> bool:
        """Whether any vault may answer instead of the licence server."""
        use_local, use_remote, *_targets = Engine.vault_targets(settings)
        return use_local or use_remote

    def _vault_reads_enabled(self, settings: Settings | None) -> bool:
        """Whether user vaults or an always-active managed vault (e.g. Remote UniDL) can answer reads."""
        return self.vault_reads(settings) or self.vaults.has_managed_vault(for_read=True)

    @staticmethod
    def _drm_key_ids(playback: Playback) -> list[str]:
        """KIDs discovered in DRM init data in addition to track metadata."""
        drm = playback.drm
        if drm is None:
            return []
        found: list[str] = []

        def add(value: object) -> None:
            kid = normalize_hex(value)
            if kid and kid not in found:
                found.append(kid)

        if drm.system == drm_registry.PLAYREADY:
            from . import playready

            for header in [drm.wrm_header, *(drm.context.get("wrm_headers") or [])]:
                if not header:
                    continue
                for kid in playready.key_ids_from_header(str(header)):
                    add(kid)
        elif drm.system == WIDEVINE:
            # Widevine v1 PSSH boxes can carry several KIDs even when the
            # UniDL stream metadata exposes only the first one. Service-owned
            # flows may keep additional per-playlist PSSH values
            # in their private context, so include those before deciding that
            # a remote vault hit covers the whole title.
            try:
                from pywidevine.pssh import PSSH

                pssh_values = [
                    drm.pssh,
                    *(drm.context.get("pssh_values") or []),
                ]
                seen: set[str] = set()
                for value in pssh_values:
                    text = str(value or "").strip()
                    if not text or text in seen:
                        continue
                    seen.add(text)
                    for kid in PSSH(text).key_ids:
                        add(kid)
            except Exception:  # noqa: BLE001 - malformed optional init data is ignored
                pass
        elif drm.system == drm_registry.FAIRPLAY:
            for value in drm.context.get("license_track_kids") or []:
                add(value)
            for uri in (
                drm.init_data,
                drm.context.get("apple_key_uri"),
                *(drm.context.get("netflix_fairplay_uris") or ()),
            ):
                if kid := extract_sample_aes_kid(str(uri or "")):
                    add(kid)
        return found

    def _fairplay_inventory_kids(
        self,
        playback: Playback,
        tracks: TrackSet | None,
    ) -> list[str]:
        """Extract FairPlay KIDs from track metadata, session keys, and HLS ``skd://`` URIs."""
        if tracks is None:
            return []
        encrypted = [stream for stream in tracks.streams if stream.encrypted]
        if not encrypted:
            return []
        kids: list[str] = []

        def add(value: object) -> None:
            kid = normalize_hex(value)
            if kid and kid not in kids:
                kids.append(kid)

        for value in self.downloader.key_ids(encrypted):
            add(value)
        for stream in encrypted:
            extra = getattr(stream, "extra", None)
            if isinstance(extra, dict):
                for item in extra.get("hls_session_fairplay_keys") or ():
                    if isinstance(item, (list, tuple)) and item:
                        if len(item) > 1 and item[1]:
                            add(item[1])
                        if kid := extract_sample_aes_kid(str(item[0] or "")):
                            add(kid)
            for seg in getattr(stream, "segments", ()) or ():
                if not getattr(seg, "encrypted", False):
                    continue
                if kid := getattr(seg, "key_id", None):
                    add(kid)
                if kid := extract_sample_aes_kid(str(getattr(seg, "key_uri", "") or "")):
                    add(kid)
        del playback
        return kids

    @staticmethod
    def _legacy_implicit_iv_kids(
        playback: Playback,
        tracks: TrackSet | None,
    ) -> set[str]:
        """Return FairPlay KIDs tied to legacy SAMPLE-AES tracks missing explicit IVs.

        A ``KID:KEY`` vault row cannot reconstruct the 16-byte CKC IV, so those
        tracks must still complete cloud license exchange unless key material is
        already attached to the playback.
        """
        drm = getattr(playback, "drm", None)
        if tracks is None or drm is None or drm.hls_decryptor is not None or getattr(drm, "hls_sample_aes", ()):
            return set()
        needed: set[str] = set()
        for stream in tracks.streams:
            if not stream.encrypted or not uses_legacy_sample_aes(stream):
                continue
            for segment in getattr(stream, "segments", ()) or ():
                if not getattr(segment, "encrypted", False) or getattr(segment, "key_iv", None) is not None:
                    continue
                kid = normalize_hex(getattr(segment, "key_id", None)) or extract_sample_aes_kid(
                    str(getattr(segment, "key_uri", "") or "")
                )
                if kid:
                    needed.add(kid)
        return needed

    def _probe_master_legacy_sample_aes_kids(
        self,
        playback: Playback,
        tracks: TrackSet | None,
        service,
        candidate_kids: Sequence[str],
    ) -> set[str]:
        """Verify master-only FairPlay HLS ladders before allowing a bare KID:KEY vault shortcut."""
        drm = getattr(playback, "drm", None)
        if (
            tracks is None
            or drm is None
            or drm.hls_decryptor is not None
            or getattr(drm, "hls_sample_aes", ())
        ):
            return set()
        svc_tag = vault_service_id(service, playback.title.service).lower()
        # Apple Music whole-sample CBC audio requires CKC IV material even on fMP4 HLS.
        if svc_tag in {"applemusic", "am"}:
            return set(candidate_kids)
        if not (
            getattr(service, "FAIRPLAY_SUPPORTS_LEGACY_SAMPLE_AES", False)
            or getattr(service, "IS_REMOTE", False)
        ):
            return set()
        encrypted_hls = [
            stream
            for stream in tracks.streams
            if stream.encrypted and getattr(stream, "manifest_type", "") == "hls"
        ]
        if not encrypted_hls:
            return set()
        unparsed = [stream for stream in encrypted_hls if not (getattr(stream, "segments", ()) or ())]
        if not unparsed:
            return set()

        from ..downloader.parsers.hls import parse_hls

        # Sample at most one representative stream per media_type to avoid full-ladder scans.
        best_by_media: dict[str, StreamInfo] = {}
        for stream in unparsed:
            mt = str(getattr(stream, "media_type", "") or "")
            cur = best_by_media.get(mt)
            if cur is None or int(getattr(stream, "bandwidth", 0) or 0) > int(
                getattr(cur, "bandwidth", 0) or 0
            ):
                best_by_media[mt] = stream
        sampled = list(best_by_media.values()) or unparsed[:2]

        base_url = str(playback.manifest_url or playback.manifest_base_url or "")
        client_session = getattr(drm.context.get("client"), "session", None)
        fetcher = getattr(client_session, "get", None)
        proxies = {"http": playback.proxy, "https": playback.proxy} if playback.proxy else None
        seen_urls: set[str] = set()
        probed_any = False
        needed: set[str] = set()

        for stream in sampled:
            raw_url = str(getattr(stream, "url", "") or getattr(stream, "original_url", "") or "").strip()
            abs_url = urljoin(base_url, raw_url) if raw_url else base_url
            if not abs_url or abs_url in seen_urls or not abs_url.startswith(("http://", "https://")):
                continue
            seen_urls.add(abs_url)
            media_text = ""
            for attempt in range(2):
                try:
                    if callable(fetcher):
                        resp = fetcher(abs_url, headers=dict(playback.headers), timeout=20)
                    else:
                        resp = network_get(abs_url, headers=dict(playback.headers), proxies=proxies, timeout=20)
                    resp.raise_for_status()
                    media_text = bytes(resp.content).decode("utf-8", errors="replace")
                    break
                except Exception:
                    if attempt == 0:
                        time.sleep(0.4)
                        continue
                    media_text = ""
                    break
            if not media_text or "#EXT-X-STREAM-INF:" in media_text:
                continue
            probed_any = True
            stream_vars = (getattr(stream, "extra", None) or {}).get("hls_variables")
            parsed_streams = parse_hls(
                abs_url,
                media_text,
                variables=stream_vars if isinstance(stream_vars, dict) else None,
            )
            for parsed_stream in parsed_streams:
                if not uses_legacy_sample_aes(parsed_stream):
                    continue
                for seg in getattr(parsed_stream, "segments", ()) or ():
                    if not getattr(seg, "encrypted", False) or getattr(seg, "key_iv", None) is not None:
                        continue
                    kid = normalize_hex(getattr(seg, "key_id", None)) or extract_sample_aes_kid(
                        str(getattr(seg, "key_uri", "") or "")
                    )
                    if kid:
                        needed.add(kid)
                if not needed:
                    extra = getattr(stream, "extra", None) or {}
                    for raw_kid in extra.get("key_ids") or ():
                        if cleaned := normalize_hex(raw_kid):
                            needed.add(cleaned)
                    if not needed and len(candidate_kids) == 1:
                        needed.add(candidate_kids[0])

        if not probed_any and seen_urls:
            # Do not silently skip licensing when master-only legacy eligibility could not be checked.
            return set(candidate_kids)
        return needed

    def _populate_fairplay_init_kids(self, playback: Playback, tracks: TrackSet) -> None:
        """Probe bounded ``#EXT-X-MAP`` init segments to learn opaque FairPlay ``tenc`` KIDs."""
        drm = playback.drm
        if drm is None:
            return
        from ..downloader.cbcs_media.bmff import parse_init as bmff_parse_init

        # 1. Check inline manifest or cached master #EXT-X-SESSION-KEY entries first
        session_kids: list[str] = []
        for stream in tracks.streams:
            extra = getattr(stream, "extra", None)
            if not isinstance(extra, dict):
                continue
            for item in extra.get("hls_session_fairplay_keys") or ():
                if isinstance(item, (list, tuple)) and item:
                    kid = normalize_hex(item[1] if len(item) > 1 else "") or extract_sample_aes_kid(
                        str(item[0] or "")
                    )
                    if kid and kid not in session_kids:
                        session_kids.append(kid)
        if session_kids:
            drm.context["license_track_kids"] = session_kids
            return

        # 2. Sample at most one representative encrypted stream per media_type (or all in selected mode)
        selected_only = drm.context.get("license_inventory_mode") == "selected"
        encrypted = [
            stream
            for stream in tracks.streams
            if stream.encrypted and getattr(stream, "media_type", "") in {"video", "audio"}
        ]
        if not encrypted:
            return
        if selected_only:
            target_streams = encrypted
        else:
            best_by_media: dict[str, StreamInfo] = {}
            for stream in encrypted:
                mt = str(getattr(stream, "media_type", "") or "")
                cur = best_by_media.get(mt)
                if cur is None or int(getattr(stream, "bandwidth", 0) or 0) > int(
                    getattr(cur, "bandwidth", 0) or 0
                ):
                    best_by_media[mt] = stream
            target_streams = list(best_by_media.values())

        probe_tracks = replace(tracks, streams=target_streams, selected=target_streams)
        identities: list[tuple[str, tuple[int, int] | None]] = []
        seen_identities: set[tuple[str, tuple[int, int] | None]] = set()
        for stream in probe_tracks.streams:
            for seg in getattr(stream, "segments", ()) or ():
                if getattr(seg, "index", None) != -1:
                    continue
                seg_range = getattr(seg, "byte_range", None)
                byte_range = (
                    (int(seg_range[0]), int(seg_range[1]))
                    if isinstance(seg_range, tuple) and len(seg_range) == 2
                    else None
                )
                seg_url = str(getattr(seg, "url", "") or "")
                if not getattr(seg, "data", None) and not seg_url.startswith(("http://", "https://")):
                    continue
                ident = (seg_url, byte_range)
                if ident not in seen_identities:
                    seen_identities.add(ident)
                    identities.append(ident)
        if not identities:
            return
        init_payloads = self.fetch_init_segments(playback, probe_tracks, collect_all=True)
        if not init_payloads:
            return
        from . import pssh as pssh_tools

        found: list[str] = []
        for init_data in init_payloads:
            try:
                parsed_init = bmff_parse_init(init_data)
                for track in parsed_init.tracks:
                    for entry in track.sample_entries:
                        if entry.tenc is not None and entry.tenc.is_protected and entry.tenc.kid:
                            cand = normalize_hex(entry.tenc.kid.hex())
                            if cand and cand not in found:
                                found.append(cand)
            except Exception:  # noqa: BLE001 - fall back to generic PSSH/tenc scanner
                pass
            for kid in pssh_tools.key_ids_from_init_segment(init_data):
                normalized = normalize_hex(kid)
                if normalized and normalized not in found:
                    found.append(normalized)
        if found:
            drm.context["license_track_kids"] = found
            return
        if not any(pssh_tools.init_segment_has_protection(data) for data in init_payloads):
            drm.clear = True
            self._mark_tracks_clear(tracks)
            self.log("FairPlay init segment is clear; skipping license")

    def vault_lookup(
        self,
        playback: Playback,
        tracks: TrackSet,
        service,
        settings: Settings | None = None,
    ) -> list[str]:
        """Serve keys from the vaults when every encrypted KID is known.

        Cheap and worth doing: a service usually issues the same KID for video
        and audio and across renditions, so one stored key often covers a whole
        title, and a repeat download needs no license exchange at all.

        The return value remains all-or-nothing for callers that only want to
        decide whether a licence request can be skipped. A partial hit is kept
        on the playback's DRM context, however, so the normal service-owned
        exchange can fill the missing KIDs and the two sets can be merged. A
        manifest with several KIDs must never lose a key merely because one of
        them was already cached.
        """
        if playback.drm is not None:
            # Do not let a second lookup reuse a result from an earlier playback
            # state (for example after more init data was discovered).
            playback.drm.context.pop("vault_keys", None)
        use_local, use_remote, read_local, read_remote, write_local, _write_remote = (
            self.vault_targets(settings)
        )
        if not (use_local or use_remote or self.vaults.has_managed_vault(for_read=True)):
            self._log_vault_status(
                playback,
                "vault: both vault switches are off, going to the license server",
            )
            return []
        # Vault coverage follows the same encrypted inventory as licensing. It is
        # the full ladder normally; the explicit post-selection compatibility mode
        # supplies a selected-only TrackSet instead.
        encrypted = [stream for stream in tracks.streams if stream.encrypted]
        # ``license_track_kids`` normally contains the same ids as the parsed
        # streams, but a service may replace it in ``prepare_drm`` when its media
        # and licence protocols spell the same KID differently. A service's
        # PlayReady Web is the important case: JSON/MP4 carries a little-endian
        # fragment GUID while its WRM header, licence response and stored vault
        # row use the canonical UUID. Looking up the stream spelling made every
        # repeat download miss keys that were already in the vault.
        declared = list(playback.drm.context.get("license_track_kids") or [])
        # Some service-owned JSON ladders carry the authoritative KID list in
        # the DRM context while the selected rows themselves are not marked
        # encrypted. Do not let that metadata mismatch bypass the vault.
        if not encrypted and not declared:
            return []
        selected_only = playback.drm.context.get("license_inventory_mode") == "selected"
        is_fairplay = str(getattr(playback.drm, "system", "") or "").lower() == drm_registry.FAIRPLAY
        inventory_kids = declared or (
            self._fairplay_inventory_kids(playback, tracks)
            if is_fairplay
            else self.downloader.key_ids(encrypted)
        )
        kids: list[str] = []
        # Full-manifest mode supplements stream metadata with every PSSH/WRM
        # object discovered while scanning the manifest. In selected-only mode
        # that context may still contain the complete ladder's init data; using
        # it would defeat deferred licensing by querying unrelated KIDs.
        # A service may explicitly replace the DRM context with the PSSH/WRM
        # belonging to the final selected profile. Only that opt-in marker may
        # re-enable init-data KID extraction in selected-only mode; otherwise a
        # context can still contain the complete manifest's PSSH inventory.
        extra_kids = (
            self._drm_key_ids(playback)
            if not selected_only or playback.drm.context.get("selected_license_pssh")
            else []
        )
        if selected_only and inventory_kids:
            # A selected header may legitimately carry multiple KIDs. Its
            # unselected keys do not expand this download's vault requirement.
            wanted_kids = {normalize_hex(value) for value in inventory_kids}
            extra_kids = [value for value in extra_kids if normalize_hex(value) in wanted_kids]
        for value in [*inventory_kids, *extra_kids]:
            kid = normalize_hex(value)
            if kid and kid not in kids:
                kids.append(kid)
        if not kids:
            return []
        checking = key_verification.enabled(playback, settings)
        legacy_iv_kids = self._legacy_implicit_iv_kids(playback, tracks) if is_fairplay else set()
        sources = {}
        tracking = {"sources": sources}
        if checking:
            tracking["backfill"] = False
        found = self.vaults.get_keys(
            kids,
            vault_service_id(service, playback.title.service),
            use_local=use_local,
            use_remote=use_remote,
            local_names=read_local,
            remote_names=read_remote,
            backfill_local_names=write_local,
            **tracking,
        )
        if is_fairplay and found and not any(kid not in found or kid in legacy_iv_kids for kid in kids):
            legacy_iv_kids.update(self._probe_master_legacy_sample_aes_kids(playback, tracks, service, kids))
        if checking:
            verified_hits = (
                {kid: key for kid, key in found.items() if kid not in legacy_iv_kids}
                if legacy_iv_kids
                else found
            )
            key_verification.record_sources(playback, verified_hits, sources)
        cached = self._merge_key_pairs(
            [f"{kid}:{found[kid]}" for kid in kids if kid in found and kid not in legacy_iv_kids]
        )
        if playback.drm is not None and cached:
            # Service-specific DRM code (notably PlayReady and FairPlay) can use this to avoid
            # asking a header/URI whose KID is already covered by the vault.
            playback.drm.context["vault_keys"] = cached
        missing = [kid for kid in kids if kid not in found or kid in legacy_iv_kids]
        if missing:
            if legacy_iv_kids and not any(kid for kid in kids if kid not in found):
                self._log_vault_status(
                    playback,
                    "vault: legacy SAMPLE-AES stream requires IV material, requesting a license",
                )
            else:
                self._log_vault_status(
                    playback,
                    f"vault: {len(found)}/{len(kids)} keys cached, requesting a license",
                )
            return []
        suppliers = dict.fromkeys(sources[kid].name for kid in kids if kid in sources)
        where = ", ".join(suppliers) or "selected"
        self._log_vault_status(
            playback,
            f"vault: all {len(found)} keys served from {where}, no license request",
        )
        return cached

    def _log_vault_status(self, playback: Playback, message: str) -> None:
        """Log a changed vault result once for one playback.

        Init-data discovery deliberately performs a second lookup because it can
        reveal more KIDs. If it reveals none, printing the identical ``0/2`` (or
        identical full-hit message) twice looks like two failed operations.
        """
        drm = playback.drm
        if drm is not None:
            if drm.context.get("_vault_status") == message:
                return
            drm.context["_vault_status"] = message
        self.log(message)

    @staticmethod
    def _merge_key_pairs(*groups: Sequence[str]) -> list[str]:
        """Merge ``kid:key`` lists, keeping the first key for each KID.

        Vault keys are deliberately first: a service exchange only fills the
        KIDs that were not cached, while a duplicate response must not replace a
        key that has already been selected for this playback.
        """
        merged: dict[str, str] = {}
        for group in groups:
            for value in group:
                pair = split_pair(str(value))
                if pair:
                    merged.setdefault(*pair)
        return [f"{kid}:{key}" for kid, key in merged.items()]

    @staticmethod
    def _format_keys(service, playback: Playback, keys: Sequence[str]) -> list[str]:
        """Apply a service's external key representation, if it has one."""
        formatter = getattr(service, "format_keys", None)
        if not callable(formatter):
            return list(keys)
        return list(formatter(playback, list(keys)) or [])

    def device_used(self, playback: Playback, service, system_id: str = "") -> str:
        """Which CDM this playback's licence actually goes through.

        Narrowest first, in the order :meth:`Service.resolve_keys` itself resolves
        it: the playback's own pin - a service that chose a device for this title,
        or a quality rule that chose one for this resolution - then the service's
        setting for the DRM system in play, then whatever the session was built
        with.

        One definition, two readers, because "which device" has one answer and they
        used to disagree: the log named the device the licence went out on while the
        vault recorded the app-wide one, so a key fetched with a service's own L1
        was filed against whatever the main screen happened to be showing.
        """
        drm = playback.drm
        pinned = str(getattr(drm, "cdm", "") or "")
        if pinned:
            return pinned
        system = system_id or str(getattr(drm, "system", "") or "")
        named = getattr(service, "cdm_name", None)
        if callable(named):
            found = str(named(system) or "")
            if found:
                return found
        return str(getattr(getattr(service, "ctx", None), "device_name", "") or "")

    def store_keys(
        self,
        playback: Playback,
        service,
        settings: Settings | None = None,
        *,
        pairs: Sequence[str] | None = None,
    ) -> int:
        """Record freshly acquired keys with where they came from.

        A **selected local** write happens whatever the local-read switch says:
        turning reuse off is about not trusting what is stored, not about refusing
        to record what a real licence request just returned. The write-target list
        can still deliberately exclude one database or every database.

        The **remote** write follows its switch, because that one is an action with
        an effect outside this machine. A remote vault that is switched off is not
        written to, and that asymmetry is the point of having two switches rather
        than one.
        """
        allow_local_vault = bool(
            getattr(playback.drm, "allow_local_vault", True)
            if playback.drm is not None
            else True
        )
        explicit_pairs = pairs is not None
        pairs = list(pairs) if pairs is not None else list(playback.keys)
        if not pairs and not allow_local_vault and playback.display_keys:
            pairs = [
                str(k).strip()
                for k in playback.display_keys
                if ":" in str(k or "")
            ]
        if not pairs:
            return 0
        if not explicit_pairs and key_verification.enabled(playback, settings):
            pairs = key_verification.verified_writes(playback)
            if not pairs:
                return 0
        _use_local, _use_remote, _read_local, _read_remote, write_local, write_remote = (
            self.vault_targets(settings)
        )
        if not explicit_pairs and key_verification.enabled(playback, settings):
            sources = key_verification.state(playback).sources
            remote_pairs = {
                pair[0]: pair[1] for value in pairs
                if (pair := split_pair(value))
                and getattr(sources.get(value), "remote", False)
                and getattr(sources.get(value), "backfill_local", True)
            }
            if remote_pairs and allow_local_vault:
                self.vaults._backfill(
                    vault_service_id(service, playback.title.service),
                    remote_pairs,
                    local_names=write_local,
                )
            # A lookup may copy inward, never outward. Remote write policy is
            # still only for freshly licensed keys, not a vault-to-vault sync.
            pairs = [value for value in pairs if sources.get(value) == "cdm"]
            if not pairs:
                return 0
        cdm_used = self.device_used(playback, service) or ""
        from .remote_unidl import REMOTE_UNIDL_CDM_PREFIX, REMOTE_UNIDL_VAULT_NAME

        drm_ctx = playback.drm.context if (playback.drm is not None and isinstance(playback.drm.context, dict)) else {}
        server_recorded_custom_drm = bool(drm_ctx.get("remote_unidl_drm_recorded"))
        # Official Remote UniDL CDMs & Cloud Custom DRM automatically write server-extracted
        # keys into the Remote UniDL Vault server-side (even for read-only / trial keys).
        # Skip redundant client-side POST /vault to avoid burning extra quota or misleading warnings.
        server_recorded_unidl = (
            cdm_used.startswith(REMOTE_UNIDL_CDM_PREFIX) or server_recorded_custom_drm
        ) and any(
            v.name.casefold() == REMOTE_UNIDL_VAULT_NAME and getattr(v, "enabled", True)
            for v in self.vaults.vaults
        )
        exclude = (REMOTE_UNIDL_VAULT_NAME,) if server_recorded_unidl else None
        key_ivs: dict[str, str] = {}
        drm_scheme = ""
        if playback.drm is not None:
            drm_scheme = str(playback.drm.system or "").strip().lower()
            for mat in getattr(playback.drm, "custom_drm_materials", ()) or ():
                if isinstance(mat, Mapping):
                    m_kid = str(mat.get("kid") or "").strip().lower()
                    m_iv = str(mat.get("iv") or "").strip().lower()
                    if m_kid and m_iv:
                        key_ivs[m_kid] = m_iv
        reports = self.vaults.add_pairs_report(
            vault_service_id(service, playback.title.service),
            pairs,
            use_local=allow_local_vault,
            # None selects all targets; only () disables remote writes.
            use_remote=write_remote != (),
            local_names=write_local if allow_local_vault else (),
            remote_names=write_remote,
            exclude_names=exclude,
            title=playback.save_name,
            pssh=playback.drm.pssh if playback.drm else None,
            source="license",
            cdm=cdm_used or (str(playback.drm.system) if playback.drm and playback.drm.system else None),
            key_ivs=key_ivs or None,
            drm_scheme=drm_scheme,
        )
        if server_recorded_unidl:
            what_rec = "custom remote DRM" if server_recorded_custom_drm else "remote CDM"
            self.log(
                f'remote vault "{REMOTE_UNIDL_VAULT_NAME}": '
                f"keys recorded server-side by {what_rec}"
            )
        explicit_remote_targets = (
            {str(name).strip().casefold() for name in write_remote}
            if write_remote
            else set()
        )
        for report in reports:
            if report.error:
                self.log(
                    f"warning: vault {report.name} could not store acquired keys "
                    f"({report.error}); continuing"
                )
            elif report.skipped:
                # Read-only vaults (no_push=True) are expected to skip automatic
                # all-target writes; only warn if the user explicitly targeted them.
                if report.skipped != "read only" or report.name.casefold() in explicit_remote_targets:
                    self.log(
                        f"warning: vault {report.name} skipped acquired keys "
                        f"({report.skipped}); continuing"
                    )
        accepted = [
            report
            for report in reports
            if not report.error and not report.skipped
        ]
        if accepted:
            destinations = ", ".join(
                f"{report.name} ({report.added} new)" for report in accepted
            )
            self.log(f"vault: write targets {destinations}")
        elif not reports:
            self.log(
                "vault: no writable target is active; check the write-target "
                "selection and remote-vault switch"
            )
        local = [report.added for report in accepted if not report.remote]
        remote = [report.added for report in accepted if report.remote]
        return max(local or remote or [0])

    def _store_prepared_keys(
        self,
        playback: Playback,
        service,
        settings: Settings | None,
    ) -> int:
        """Store acquired KID:KEY pairs from service-managed FairPlay/Nagra/Custom Remote DRM playbacks."""
        if getattr(playback, "from_export", False):
            return 0
        if playback.keys:
            return self.store_keys(playback, service, settings)
        drm_sys = drm_registry.get(playback.drm.system) if (playback.drm and playback.drm.system) else None
        is_custom_or_fp = bool(
            playback.drm is not None
            and (
                playback.drm.system == drm_registry.FAIRPLAY
                or (drm_sys is not None and drm_sys.is_custom_remote)
            )
        )
        if (
            is_custom_or_fp
            and playback.display_keys
            and not getattr(playback.drm, "hls_sample_aes", ())
            and not key_verification.enabled(playback, settings)
        ):
            display_pairs = [
                value
                for value in playback.display_keys
                if split_pair(str(value)) is not None
            ]
            if display_pairs:
                return self.store_keys(playback, service, settings, pairs=display_pairs)
        return 0

    def verify_selected_keys(self, playback, tracks, settings, *, service=None, cancel=None) -> None:
        """Check only finalized VOD output; key acquisition never probes media."""
        key_verification.verify_selected_keys(self, playback, tracks, settings, service=service, cancel=cancel)

    def live_key_provider(
        self,
        playback: Playback,
        service,
        settings: Settings | None = None,
        *,
        reauthorize: Callable[[CoreLiveKeyRequest], list[str] | LiveSourceRenewal | None] | None = None,
        allow_reauthorization: bool = True,
    ) -> Callable[..., str]:
        """Resolve a KID discovered after a live recording has started.

        UniDL used to ask for this on the controlling terminal. That is valid
        for its standalone CLI, but an embedded Textual application already owns
        the terminal and must never let a downloader change its input mode.

        Opted-in services can renew authorization using the typed key event.
        Legacy services can still supply an exact Widevine PSSH through
        ``live_key_pssh``. Neither path guesses init data. If the vault and
        service cannot answer, fall back to the host's manual prompt.
        """

        def remember(values: Sequence[str], *, source: str, pssh: str | None = None) -> list[str]:
            pairs = self._merge_key_pairs(values)
            if not pairs:
                return []
            playback.keys = self._merge_key_pairs(playback.keys, pairs)
            if service is None:
                return pairs
            (
                _use_local,
                _use_remote,
                _read_local,
                _read_remote,
                write_local,
                write_remote,
            ) = self.vault_targets(settings)
            cdm_used = self.device_used(playback, service) or ""
            from .remote_unidl import REMOTE_UNIDL_CDM_PREFIX, REMOTE_UNIDL_VAULT_NAME

            exclude = (
                (REMOTE_UNIDL_VAULT_NAME,)
                if cdm_used.startswith(REMOTE_UNIDL_CDM_PREFIX)
                else None
            )
            stored = self.vaults.add_pairs(
                vault_service_id(service, playback.title.service),
                pairs,
                use_local=True,
                # Live rotation keys are acquired data, so writes follow the
                # remote auto-store switch rather than the lookup switch.
                use_remote=write_remote != (),
                local_names=write_local,
                remote_names=write_remote,
                exclude_names=exclude,
                title=playback.save_name,
                pssh=pssh,
                source=source,
                cdm=cdm_used or None,
            )
            if stored:
                self.log(f"live key rotation: stored {stored} new key(s) in the vault")
            return pairs

        opted_in = allow_reauthorization and not playback.from_export and getattr(service, "LIVE_REAUTHORIZATION", False) is True
        attempted_replacements: set[str] = set()

        def provide(
            kid: str | None, stream: object, segment: object, reason: str,
            *, request: CoreLiveKeyRequest | None = None,
        ) -> str:
            wanted = normalize_hex(kid)
            automatic_error = ""
            (
                use_local,
                use_remote,
                read_local,
                read_remote,
                write_local,
                _write_remote,
            ) = self.vault_targets(settings)
            validation_failed = (
                bool(request and request.replace_existing and any(
                    (pair := split_pair(value)) and pair[0] == wanted for value in playback.keys
                ))
                or "validation failed" in str(reason).lower()
            )
            # A validation failure means the key already in hand did not decrypt
            # the fragment. Do not feed the same cached value back into the retry.
            if (
                wanted
                and service is not None
                and not validation_failed
                and (use_local or use_remote or self.vaults.has_managed_vault(for_read=True))
            ):
                cached = self.vaults.get_keys(
                    [wanted],
                    vault_service_id(service, playback.title.service),
                    use_local=use_local,
                    use_remote=use_remote,
                    local_names=read_local,
                    remote_names=read_remote,
                    backfill_local_names=write_local,
                )
                if key := cached.get(wanted):
                    pair = f"{wanted}:{key}"
                    playback.keys = self._merge_key_pairs(playback.keys, [pair])
                    self.log(f"live key rotation: {wanted} served from the vault")
                    return pair

            drm = playback.drm
            held_kids = {
                pair[0]
                for value in playback.keys
                if (pair := split_pair(str(value))) is not None
            }
            if opted_in and wanted:
                prior = next(
                    (p for value in playback.keys if (p := split_pair(value)) and p[0] == wanted),
                    None,
                )
                if prior and not validation_failed:
                    return f"{prior[0]}:{prior[1]}"
                try:
                    if validation_failed:
                        if wanted in attempted_replacements:
                            raise CdmError("live key replacement has already been attempted")
                        attempted_replacements.add(wanted)
                    event = request or CoreLiveKeyRequest(wanted, "", reason, track=stream, segment=segment)
                    network_checkpoint()
                    self.log(f"live key rotation: requesting {wanted} through {service.NAME}")
                    values = reauthorize(event) if reauthorize else service.reauthorize_live(playback, event, self.log)
                    network_checkpoint()
                    fresh = self._merge_key_pairs(values) if isinstance(values, list) else []
                    match = next(
                        (value for value in fresh if (p := split_pair(value)) and p[0] == wanted),
                        None,
                    )
                    if match and (not prior or match != f"{prior[0]}:{prior[1]}"):
                        if validation_failed:
                            # The replacement still has to decrypt the failing
                            # fragment. Don't backfill an unverified replacement.
                            playback.keys = self._merge_key_pairs([match], playback.keys)
                        else:
                            remember(fresh, source="license")
                        return match
                    automatic_error = f"{service.NAME} did not return a usable key for {wanted}"
                except Exception:
                    network_checkpoint()
                    automatic_error = f"{service.NAME} could not renew the live license"
            elif wanted and wanted in held_kids:
                automatic_error = (
                    f"KID {wanted} is already in the recording key set; automatic "
                    "license rotation only handles a newly observed KID"
                )
            elif wanted and drm is not None and service is not None and not playback.from_export:
                system = str(drm.system or WIDEVINE).lower()
                if system != WIDEVINE:
                    automatic_error = (
                        f"automatic live rotation needs a {system} service implementation"
                    )
                elif service.USES.is_self("drm"):
                    automatic_error = (
                        f"{service.NAME} owns its DRM flow and exposes no core live exchange"
                    )
                else:
                    try:
                        pssh = service.live_key_pssh(
                            playback,
                            stream,
                            segment,
                            wanted,
                            self.log,
                        )
                        if pssh:
                            context = dict(drm.context)
                            context.pop("vault_keys", None)
                            context["license_track_kids"] = [wanted]
                            rotated_drm = replace(
                                drm,
                                system=WIDEVINE,
                                pssh=pssh,
                                wrm_header=None,
                                context=context,
                            )
                            rotated = replace(playback, drm=rotated_drm, keys=[])
                            self.log(
                                f"live key rotation: requesting {wanted} through "
                                f"{service.NAME}"
                            )
                            fresh = list(service.resolve_keys(rotated, log=self.log) or [])
                            fresh = remember(fresh, source="license", pssh=pssh)
                            matched = [
                                value
                                for value in fresh
                                if (pair := split_pair(value)) and pair[0] == wanted
                            ]
                            if matched:
                                return matched[0]
                            automatic_error = (
                                f"{service.NAME} license contained no key for {wanted}"
                            )
                        else:
                            automatic_error = (
                                f"{service.NAME} could not match this KID to an exact PSSH"
                            )
                    except Exception as exc:  # noqa: BLE001 - manual entry is the fallback
                        automatic_error = str(exc)
            elif not wanted:
                automatic_error = "the live fragment did not expose its KID"
            elif service is None or playback.from_export:
                automatic_error = "the embedded download has no service license context"
            else:
                automatic_error = "the playback has no DRM context"

            if automatic_error:
                self.log(f"live key rotation: automatic lookup failed ({automatic_error})")
            if self.live_key_input is not None:
                supplied = self.live_key_input(
                    wanted,
                    stream,
                    segment,
                    reason,
                    automatic_error,
                )
                pair = split_pair(str(supplied or ""))
                if pair and (not wanted or pair[0] == wanted):
                    return remember(
                        [f"{pair[0]}:{pair[1]}"],
                        source="manual",
                    )[0]
                raise CdmError(
                    f"{reason}: manual live key entry did not match KID "
                    f"{wanted or 'unknown'}"
                )
            raise CdmError(
                f"{reason}: no key is available for live KID {wanted or 'unknown'}"
                f"{f' ({automatic_error})' if automatic_error else ''}"
            )

        return provide

    def warn_uncovered(self, playback: Playback, tracks: TrackSet | None) -> list[str]:
        """Name licence-inventory KIDs the keys in hand do not open. Returns them.

        Says nothing when everything is covered, which is the normal case, and
        nothing when the manifest declares no key ids - HLS usually does not, and
        "no ids" is not "wrong ids".
        """
        if tracks is None:
            return []
        held: set[str] = set()
        for pair in playback.keys:
            kid = normalize_hex(str(pair).partition(":")[0])
            if not kid:
                continue
            held.add(kid)
            if alias := playready_kid_alias(kid):
                held.add(alias)
        inventory = [stream for stream in tracks.streams if stream.encrypted]
        wanted = [
            str(kid).strip().lower().replace("-", "")
            for kid in (self.downloader.key_ids(inventory) or [])
        ]
        missing = [kid for kid in dict.fromkeys(wanted) if kid and kid not in held]
        if missing:
            self.log(
                f"warning: {len(missing)} license track key(s) are not in the keys "
                f"in hand: {', '.join(missing)}"
            )
        return missing

    def apply_cdm_rule(
        self,
        playback: Playback,
        service,
        tracks: TrackSet | None,
        settings: Settings | None,
        system_id: str,
    ) -> str:
        """Let a quality rule name the device for this licence. Returns its name.

        Written onto the playback's own ``drm.cdm``, which is the field a service
        already uses to pin a device for one title - so the rule enters the
        existing precedence at the narrowest end and nothing downstream needs to
        know a rule was involved. A playback that already names a device keeps it:
        a service that pinned one knows something a rule about resolution does not.

        Silent when there are no rules, which is every install that has not written
        any. Says so when there are rules and the manifest reports no resolution,
        because "the rule did not fire" is otherwise indistinguishable from "the
        rule is not there".
        """
        drm = playback.drm
        if drm is None or drm.cdm or settings is None:
            return ""
        rules = cdmrules.parse(settings.get("cdm_rules", ""))
        if not rules:
            return ""
        inventory = (
            [stream for stream in tracks.streams if stream.encrypted]
            if tracks is not None
            else []
        )
        height = cdmrules.height_of(inventory)
        config = getattr(getattr(service, "ctx", None), "config", None)
        rule = cdmrules.choose(
            rules, height, system=system_id, systems=cdmrules.device_systems(config)
        )
        if rule is None:
            # An "any resolution" rule would have matched even here, so this really
            # is "your rules are all about numbers and there is no number".
            self.log(
                f"cdm rules: none of them covers {height}p"
                if height
                else "cdm rules: nothing here says what resolution it is, so none applied"
            )
            return ""
        drm.cdm = rule.device
        self.log(f"cdm rule: {rule.label()} -> {rule.device}")
        return rule.device

    def resolve_keys(
        self,
        playback: Playback,
        service,
        tracks: TrackSet | None = None,
        settings: Settings | None = None,
        *,
        license_tracks: TrackSet | None = None,
    ) -> list[str]:
        """Run whichever DRM path the service declared, vault first."""
        # The explicit inventory or After policy scopes licensing to final
        # encrypted output tracks. Before retains the full inventory; Custom
        # leaves the request plan to an explicitly supporting service.
        if license_tracks is None and tracks is not None and license_action(settings, service) == "after":
            license_tracks = self.license_inventory(tracks, selected_only=True)
        inventory_tracks = (
            license_tracks
            if license_tracks is not None
            else self.license_inventory(tracks)
        )
        license_media = set(
            (playback.drm.context.get("license_media_types") or ())
            if playback.drm is not None else ()
        )
        if inventory_tracks is not None and license_media:
            inventory_tracks = replace(
                inventory_tracks,
                streams=[s for s in inventory_tracks.streams if s.media_type in license_media],
                selected=[s for s in inventory_tracks.selected if s.media_type in license_media],
            )
        if playback.keys:
            # Nothing to ask for. A playback that arrives with keys is a service
            # that fetched them itself or an import replaying a file. Check those
            # keys against Core's encrypted inventory so an incomplete export is
            # named clearly. That inventory is full by default and selected-only
            # only under the explicit compatibility switch.
            playback.keys = self._format_keys(service, playback, playback.keys)
            self.warn_uncovered(playback, inventory_tracks)
            return playback.keys

        # A merged ladder can contain tracks authorized by different playback
        # responses.  They may carry different DRM tokens, licence URLs or even
        # manifest technologies, so treating the primary Playback as the licence
        # context for every track is unsafe.  Resolve each origin independently,
        # then expose one key set to the native downloader.
        variant_groups = self._variant_license_groups(playback, inventory_tracks)
        if variant_groups:
            return self._resolve_variant_keys(
                playback,
                service,
                variant_groups,
                settings,
                selected_only=license_tracks is not None,
            )
        drm = playback.drm
        if drm is None:
            return []
        if not drm.needs_license:
            # Clear playbacks and raw HLS keys do not enter either the
            # service-owned or Core-owned licence paths.
            return []
        if license_tracks is not None and not license_tracks.selected:
            return []
        action = "after" if license_tracks is not None else license_action(settings, service)
        drm.context["license_action"] = action
        declared_custom = bool(getattr(service, "CUSTOM_LICENSE", False))
        if action == "custom":
            drm.context["license_final_tracks"] = list(tracks.selected) if tracks is not None else []

        # This is a DRM-only inventory. It is deliberately derived from the full
        # parsed ladder and never from ``TrackSet.selected``, which belongs solely
        # to UniDL output. A self-owned service may narrow this inventory only
        # with its own service-level ``license_*`` policy.
        if inventory_tracks is not None:
            inventory = list(inventory_tracks.selected)
            known_kids = [] if license_tracks is not None else list(
                drm.context.get("license_track_kids") or []
            )
            drm.context["license_tracks"] = inventory
            drm.context["license_inventory_mode"] = (
                "selected" if license_tracks is not None else "full"
            )
            drm.context["license_track_kids"] = list(
                dict.fromkeys([*known_kids, *self.downloader.key_ids(inventory)])
            )
            if drm.system in {drm_registry.PLAYREADY, WIDEVINE}:
                scope = (
                    drm.context["license_inventory_mode"],
                    tuple(id(stream) for stream in inventory),
                    tuple(drm.context["license_track_kids"]),
                )
                scope_key = f"{drm.system}_init_scope"
                previous = drm.context.get(scope_key)
                if previous != scope:
                    drm.context.pop(f"init_data_scanned_{drm.system}", None)
                    if previous is not None:
                        drm.context.pop("selected_license_pssh", None)
                    drm.context[scope_key] = scope
                if drm.system == WIDEVINE and license_tracks is not None:
                    drm_registry.scope_widevine_init_data(drm)

        if service.USES.is_self("drm"):
            # A foreign export is a completed delivery handoff, not a service
            # session.  Do not even consult local/remote vault policy here: its
            # only legal key source is the KID:key material already in the file,
            # and the inert service reports a clear error when that is missing.
            if getattr(service, "_NO_LICENSE_IMPORT", False):
                playback.keys = list(service.get_keys(playback) or [])
                return playback.keys
            # Service-owned DRM still gets the same vault opportunity as the
            # registry-backed path.  The service remains the only licence
            # transport: ``vault_lookup`` merely supplies already-known
            # KID:key pairs and never creates a challenge or calls a licence
            # endpoint.  Keep the lookup here (after the licence inventory has
            # been built) so a service's auth/session code is not bypassed at
            # title-resolution time.
            cached: list[str] = []
            # Self-owned DRM still participates in the common vault read path.
            # The service keeps ownership of its challenge/licence endpoint; the
            # core vault is only a source of already-known KID:key pairs. This
            # applies to local-only policies as well as remote-enabled ones.
            if inventory_tracks is not None and settings is not None and self._vault_reads_enabled(settings):
                # A self-owned service may leave init data empty until the
                # manifest is read before the service exchange. Give
                # the registry extractor one chance to populate KIDs before the
                # vault query, without taking ownership of the service's
                # subsequent license exchange.
                if (
                    not drm_registry.init_data_for(
                        playback.drm, playback.drm.system or WIDEVINE
                    )
                    and not drm.context.get("license_track_kids")
                ):
                    try:
                        self.resolve_init_data(playback, inventory_tracks)
                    except Exception as exc:  # noqa: BLE001 - the service owns its fallback parser
                        # Service-owned DRM often has a richer manifest/init
                        # parser. A failed optional core probe must not replace
                        # that service-specific error or prevent its own
                        # license flow from running.
                        self.log(f"vault: core init-data probe skipped ({exc})")
                if playback.drm.clear:
                    playback.keys = []
                    return playback.keys
                cached = self.vault_lookup(playback, inventory_tracks, service, settings)
                if cached:
                    self.log(
                        f"{getattr(service, 'NAME', service.ID)} keys served from the vault; "
                        "skipping the service license request"
                    )
                    playback.keys = self._format_keys(service, playback, cached)
                    return playback.keys

            self.log("Requesting keys from the service")
            fresh = list(service.get_keys(playback) or [])
            # A partial vault hit is deliberately retained by ``vault_lookup``.
            # Merge it before formatting/storing so a service-owned flow cannot
            # drop a cached KID when its own exchange returns only the missing
            # PlayReady header's key.
            vault_keys = playback.drm.context.get("vault_keys") if playback.drm else None
            playback.keys = self._merge_key_pairs(vault_keys or [], fresh)
            if vault_keys:
                # Keep any service-specific opaque values alongside the
                # normalized pairs. Most self-owned flows use KID:key, but a
                # helper is allowed to return another representation and a
                # partial vault hit must not erase it.
                seen = set(playback.keys)
                for value in fresh:
                    text = str(value)
                    if split_pair(text) is None and text not in seen:
                        playback.keys.append(text)
                        seen.add(text)
            if not playback.keys:
                # Some service-owned DRM implementations return an opaque key
                # representation rather than ``kid:key``. Preserve that legacy
                # contract instead of silently turning it into an empty result.
                playback.keys = fresh
            self.store_keys(playback, service, settings)
            playback.keys = self._format_keys(service, playback, playback.keys)
            return playback.keys

        # Three levels, narrowest first. A playback that named a system meant it
        # - `system is None` is what "no opinion" looks like. Then the service's
        # own setting, which exists only for services that can do more than one
        # system and applies to that service alone. Then the app-wide setting.
        # Then Widevine, because something has to be tried.
        if not drm.system:
            declared = getattr(service, "drm_default", lambda: "")()
            chosen = settings.inherited("drm_system", "") if settings is not None else ""
            preference = drm_registry.get(chosen)
            if preference is not None and preference.service_managed:
                chosen = getattr(service, "drm_system", lambda: WIDEVINE)()
            drm.system = str(declared or chosen or WIDEVINE)

        system = drm_registry.get(drm.system)
        if system is None:
            system = drm_registry.register_custom_remote(drm.system)
        if system.service_managed and callable(system.prepare_playback):
            already_prepared = bool(playback.keys or drm.hls_decryptor is not None)
            if (
                not already_prepared
                and not getattr(playback, "from_export", False)
                and inventory_tracks is not None
                and settings is not None
                and self._vault_reads_enabled(settings)
            ):
                if (
                    system.id == drm_registry.FAIRPLAY
                    and not drm.context.get("license_track_kids")
                    and not self._fairplay_inventory_kids(playback, inventory_tracks)
                ):
                    try:
                        self._populate_fairplay_init_kids(playback, inventory_tracks)
                    except Exception as exc:  # noqa: BLE001 - remote/service owns fallback scan
                        self.log(f"vault: FairPlay init-data probe skipped ({exc})")
                if drm.clear:
                    playback.keys = []
                    return playback.keys
                cached = self.vault_lookup(playback, inventory_tracks, service, settings)
                if cached:
                    self.log(
                        f"{getattr(service, 'NAME', service.ID)} keys served from the vault; "
                        "skipping the service license request"
                    )
                    playback.keys = self._format_keys(service, playback, cached)
                    for key in playback.keys:
                        self.log(f"key {key}")
                    self.warn_uncovered(playback, inventory_tracks)
                    return playback.keys
            elif (
                system.id == drm_registry.FAIRPLAY
                and inventory_tracks is not None
                and not getattr(playback, "from_export", False)
                and not drm.context.get("license_track_kids")
                and not self._fairplay_inventory_kids(playback, inventory_tracks)
            ):
                try:
                    self._populate_fairplay_init_kids(playback, inventory_tracks)
                except Exception as exc:  # noqa: BLE001 - remote/service owns fallback scan
                    self.log(f"FairPlay init-data probe skipped ({exc})")
                if drm.clear:
                    playback.keys = []
                    return playback.keys
            resolved = list(system.prepare_playback(playback, service, inventory_tracks, self.log) or [])
            vault_keys = list(drm.context.get("vault_keys") or [])
            if (
                not already_prepared
                and vault_keys
                and (
                    resolved
                    or (
                        drm.hls_decryptor is None
                        and not getattr(drm, "hls_sample_aes", ())
                        and not self._legacy_implicit_iv_kids(playback, inventory_tracks)
                    )
                )
            ):
                fresh_kids = {
                    pair[0] for item in resolved if (pair := split_pair(str(item))) is not None
                }
                vault_kids = {
                    pair[0] for item in vault_keys if (pair := split_pair(str(item))) is not None
                }
                merged = (
                    self._merge_key_pairs(resolved, vault_keys)
                    if vault_kids and fresh_kids >= vault_kids
                    else self._merge_key_pairs(vault_keys, resolved)
                )
                playback.keys = self._format_keys(service, playback, merged)
            elif resolved:
                playback.keys = self._format_keys(service, playback, resolved)
            shown = list(dict.fromkeys([*(playback.display_keys or ()), *(playback.keys or ())]))
            for key in shown:
                self.log(f"key {key}")
            if not already_prepared and not drm.clear and service is not None:
                self._store_prepared_keys(playback, service, settings)
            if playback.keys:
                self.warn_uncovered(playback, inventory_tracks)
            return playback.keys
        if inventory_tracks is not None:
            prepare = getattr(service, "prepare_drm", None)
            if callable(prepare) and (not declared_custom or action == "custom"):
                prepare(playback, inventory_tracks, self.log)
            if declared_custom and action == "custom":
                custom_kids = self._drm_key_ids(playback)
                if custom_kids:
                    drm.context["license_track_kids"] = custom_kids
                drm.context["license_inventory_mode"] = "custom"
        if inventory_tracks is not None:
            cached = self.vault_lookup(playback, inventory_tracks, service, settings)
            # A cache hit is only provisional until init data has been scanned.
            # HLS PlayReady media playlists and Widevine v1 PSSH boxes can name
            # more KIDs than UniDL's stream metadata does. Recheck the vault
            # against that complete set before deciding that no licence is needed.
            if cached or playback.drm.context.get("vault_keys") or system.collect_init_segments:
                self.resolve_init_data(playback, inventory_tracks)
                if drm.clear:
                    playback.keys = []
                    return playback.keys
                cached = self.vault_lookup(playback, inventory_tracks, service, settings)
            if cached:
                playback.keys = cached
                playback.keys = self._format_keys(service, playback, playback.keys)
                return playback.keys
        self.resolve_init_data(playback, inventory_tracks)
        if drm.clear:
            playback.keys = []
            return playback.keys
        if not drm_registry.init_data_for(drm, system.id):
            raise CdmError(system.missing_init)

        # CDM routing is part of key acquisition, so it sees the licence inventory,
        # never the later output choice.
        self.apply_cdm_rule(playback, service, inventory_tracks, settings, system.id)

        # The device for *this system*, not the one resolved when the service was
        # built: a service that can do both systems has one device per system, and
        # naming the app-wide one here reported a Widevine .wvd while a PlayReady
        # licence was being fetched with a .prd.
        where = self.device_used(playback, service, system.id) or "default device"
        # "licence request" would be a lie for a system that does not make one
        what = "license request" if system.networked else "local ticket"
        self.log(f"{system.label} {what} ({where})")
        if declared_custom and action != "custom":
            from .service import Service

            fresh_keys = list(Service.resolve_keys(service, playback, log=self.log) or [])
        else:
            fresh_keys = list(service.resolve_keys(playback, log=self.log) or [])
        cached_keys = playback.drm.context.get("vault_keys") or []
        playback.keys = (
            self._merge_key_pairs(cached_keys, fresh_keys)
            if cached_keys
            else list(fresh_keys)
        )
        raw_keys = list(playback.keys)
        output_keys = self._format_keys(service, playback, raw_keys)
        for key in output_keys:
            self.log(f"key {key}")
        self.store_keys(playback, service, settings)
        playback.keys = output_keys
        return playback.keys

    @staticmethod
    def _variant_license_groups(
        primary: Playback,
        tracks: TrackSet | None,
    ) -> list[tuple[Playback, list[StreamInfo]]]:
        """Group an encrypted inventory by its service authorization.

        An ordinary manifest has either no origin map or only ``primary`` and
        keeps the established single-playback path.  A single surviving variant
        still needs this path when the primary manifest failed to parse.
        """
        if tracks is None or not tracks.selected or not tracks.origins:
            return []
        grouped: list[tuple[Playback, list[StreamInfo]]] = []
        positions: dict[int, int] = {}
        for stream in tracks.selected:
            origin = tracks.origins.get(id(stream), primary)
            identity = id(origin)
            index = positions.get(identity)
            if index is None:
                positions[identity] = len(grouped)
                grouped.append((origin, [stream]))
            else:
                grouped[index][1].append(stream)
        if len(grouped) == 1 and grouped[0][0] is primary:
            return []
        return grouped

    def _resolve_variant_keys(
        self,
        primary: Playback,
        service,
        groups: list[tuple[Playback, list[StreamInfo]]],
        settings: Settings | None,
        *,
        selected_only: bool,
    ) -> list[str]:
        """Resolve every authorized manifest group without crossing contexts."""
        self.log(f"resolving keys across {len(groups)} authorized manifest profile(s)")
        combined: list[str] = []
        failures: list[str] = []
        for index, (origin, streams) in enumerate(groups, start=1):
            label = str(origin.requested or origin.returned or origin.note or f"profile {index}")
            self.log(f"manifest profile {index}/{len(groups)}: {label}")
            group = TrackSet(streams=list(streams), selected=list(streams))
            try:
                keys = self.resolve_keys(
                    origin,
                    service,
                    group,
                    settings,
                    license_tracks=(group if selected_only else None),
                )
            except Exception as exc:  # continue so another selected profile can still succeed
                failures.append(f"{label}: {exc}")
                self.log(f"manifest profile {index}/{len(groups)} key request failed: {exc}")
                continue
            combined = self._merge_key_pairs(combined, keys)

        primary.keys = combined
        if failures:
            detail = "; ".join(failures)
            raise CdmError(
                f"Could not resolve every authorized manifest profile ({detail})"
            )
        return primary.keys

    @staticmethod
    def license_inventory(
        tracks: TrackSet | None,
        *,
        selected_only: bool = False,
    ) -> TrackSet | None:
        """Return a DRM-only view of parsed encrypted tracks.

        The default is intentionally the complete manifest inventory.  Callers
        that explicitly opt into post-selection licensing can request the final
        output set with ``selected_only=True``; this does not alter the shared
        track-selection rules themselves.
        """
        if tracks is None:
            return None
        streams = list(tracks.selected if selected_only else tracks.streams)
        from ..downloader.captions import bind_caption_sources, is_caption

        dependencies = bind_caption_sources(streams, tracks.streams)
        origin_ids = {id(stream): id(stream) for stream in streams}
        expanded = [stream for stream in streams if not is_caption(stream)]
        for stream in streams:
            source = dependencies.get(id(stream)) if is_caption(stream) else None
            if source is not None:
                origin_ids.setdefault(id(source), id(stream))
                if not any(existing is source or (existing.url == source.url and existing.media_type == source.media_type) for existing in expanded):
                    expanded.append(source)
        streams = expanded
        encrypted = [stream for stream in streams if stream.encrypted]
        origins = {
            id(stream): tracks.origins[origin_ids[id(stream)]]
            for stream in streams
            if origin_ids[id(stream)] in tracks.origins
        }
        visible_ids = {id(stream) for stream in tracks.selectable_streams}
        return TrackSet(
            streams=streams,
            selected=encrypted,
            origins=origins,
            output_streams=[stream for stream in streams if id(stream) in visible_ids],
            merged_profiles=tracks.merged_profiles,
        )

    # ------------------------------------------------------------------ parse
    def parse_request(
        self,
        playback: Playback,
        settings: Settings,
        *,
        details: bool | None = None,
    ) -> ParseRequest:
        """Build the typed manifest request used by the production flow."""
        overrides = _delivery_overrides(playback.extra_args)
        return ParseRequest(
            self.delivery_source(playback),
            ParsePolicy(
                headers=dict(playback.headers),
                proxy=playback.proxy,
                details=(
                    bool(settings.get("hls_details", False))
                    if details is None
                    else details
                ),
                append_url_params=overrides.append_url_params,
                ad_keywords=tuple(overrides.ad_keywords),
                drop_video=normalize_drop_video_pattern(
                    settings.get("drop_video", "")
                ),
                base_url=playback.manifest_base_url,
            ),
            scratch_dir=self.config.paths.temp / "manifests",
            metadata={key: value for key, value in (
                ("requested", playback.requested), ("returned", playback.returned), ("note", playback.note),
            ) if value},
        )

    def parse_options(self, playback: Playback, settings: Settings):
        """Legacy diagnostic view; production parsing uses :meth:`parse_request`."""
        overrides = _delivery_overrides(playback.extra_args)
        return api.ParseOptions(
            input=self.playback_input(playback),
            headers=dict(playback.headers),
            proxy=playback.proxy,
            details=bool(settings.get("hls_details", False)),
            base_url=playback.manifest_base_url,
            append_url_params=overrides.append_url_params,
            ad_keywords=list(overrides.ad_keywords),
            # trick-play and thumbnail ladders otherwise win "best video" on
            # height alone, which is what the old scripts used -dv to avoid
            drop_video=normalize_drop_video_pattern(settings.get("drop_video", "")),
        )

    @staticmethod
    def _load_streams(options) -> list[StreamInfo]:
        """Call the native parser without letting argparse kill the host UI."""
        try:
            return api.load_streams(options)
        except (SystemExit, api.DownloaderArgumentError) as exc:
            code = getattr(exc, "code", None)
            detail = (
                f"exit code {code}"
                if isinstance(code, int)
                else str(code or exc or "unknown error")
            )
            raise ValueError(
                f"native downloader rejected manifest parser options ({detail})"
            ) from exc

    def _parse_manifest(self, request: ParseRequest) -> ParsedManifest:
        """Parse through the typed backend while keeping host-safe errors."""
        try:
            return self.downloader.parse(request)
        except NativeManifestError as exc:
            code = getattr(exc, "code", None)
            detail = (
                f"exit code {code}"
                if isinstance(code, int)
                else str(code or exc or "unknown error")
            )
            raise ValueError(
                f"native downloader rejected manifest parser options ({detail})"
            ) from exc

    def parse_tracks(
        self,
        playback: Playback,
        settings: Settings,
        *,
        service=None,
    ) -> TrackSet:
        """Parse a ladder without making any output-track selection.

        Ordinary playbacks retain their first-usable authorized-candidate
        semantics. A service can explicitly opt into a merged ladder and provide
        additional fully authorized :class:`Playback` objects; only then are all
        successful variants parsed and deduplicated by the native backend.
        """
        if playback.imported_manifest_urls:
            return self._parse_imported_manifests(playback, settings, service=service)

        if playback.merge_manifest_segments and not playback.is_live:
            return self._parse_manifest_segments(playback, settings, service=service)

        if not playback.merge_manifests or playback.is_live:
            if playback.merge_manifests and playback.is_live:
                self.log(
                    "manifest merge skipped for live playback; preserving refreshable "
                    "media-playlist state"
                )
            manifest = self._parse_playback_manifest(playback, settings)
            streams = self.downloader.streams(manifest)
            return self._apply_track_filter(
                playback,
                TrackSet(
                    streams=streams,
                    manifest=manifest,
                    origins={id(stream): playback for stream in streams},
                ),
                service,
            )

        # A third-party export may combine a typed JSON source (resolved HLS
        # tracks/direct sidecars) with additional DASH/ISM manifests. Keep the
        # JSON source as a real first variant; ``_parse_playback_manifest``
        # otherwise sees the alternate URL list and would silently discard the
        # exported subtitles/audio tracks while merging only the manifests.
        variants = [playback]
        if (
            service is not None
            and getattr(service, "_THIRD_PARTY_IMPORT", False)
            and playback.json_manifest is not None
            and not playback.manifest_url
            and playback.alternate_manifest_urls
        ):
            variants = [
                replace(
                    playback,
                    alternate_manifest_urls=(),
                    merge_manifests=False,
                )
            ]
        if service is not None:
            provided = service.manifest_variants(playback, self.log) or []
            variants.extend(item for item in provided if isinstance(item, Playback))
        else:
            self.log(
                "manifest merge requested without a service; using the primary "
                "authorized playback only"
            )

        manifests: list[ParsedManifest] = []
        successful_variants: list[Playback] = []
        last_error: Exception | None = None
        for index, variant in enumerate(variants, start=1):
            try:
                manifests.append(self._parse_playback_manifest(variant, settings))
                successful_variants.append(variant)
            except Exception as exc:  # one requested profile can be unavailable
                last_error = exc
                self.log(
                    f"manifest profile {index}/{len(variants)} unavailable: {exc}"
                )
        if not manifests:
            if last_error is not None:
                raise last_error
            raise ValueError("Playback did not provide a usable manifest")
        # Independent APIs may advertise subtitles outside their MPDs. Include
        # every successfully parsed variant before the primary service augments
        # the picker; never export failed authorizations or their private state.
        references = {}
        for variant in successful_variants:
            for reference in variant.subtitle_references:
                item = replace(
                    reference,
                    sources=tuple(merge_source_metadata(reference.sources or [exports._playback_metadata(variant)])),
                )
                identity = subtitle_source_identity(item.as_document())
                previous = references.get(identity)
                if previous is not None:
                    item = replace(
                        item, selected=item.selected or previous.selected,
                        original=item.original or previous.original,
                        sources=tuple(merge_source_metadata(previous.sources, item.sources)),
                    )
                references[identity] = item
        playback.subtitle_references = list(references.values())
        if len(manifests) == 1:
            streams = self.downloader.streams(manifests[0])
            origin = successful_variants[0]
            return self._apply_track_filter(
                playback,
                TrackSet(
                    streams=streams,
                    manifest=manifests[0],
                    origins={id(stream): origin for stream in streams},
                ),
                service,
            )

        if getattr(service, "IS_REMOTE", False) and not playback.from_export:
            merged = self.downloader.merge(manifests, defer_dedup=True)
        else:
            merged = self.downloader.merge(manifests)
        streams = self.downloader.streams(merged)
        all_origins: dict[int, Playback] = {}
        for variant, manifest in zip(successful_variants, manifests, strict=True):
            for stream in self.downloader.streams(manifest):
                all_origins.setdefault(id(stream), variant)
        origins = {
            id(stream): all_origins[id(stream)]
            for stream in streams
            if id(stream) in all_origins
        }
        tracks = self._apply_track_filter(
            playback,
            TrackSet(
                streams=streams,
                manifest=merged,
                origins=origins,
                merged_profiles=len(manifests) > 1,
            ),
            service,
        )
        self.log(
            f"merged {len(manifests)} authorized manifests into "
            f"{len(tracks.streams)} distinct tracks"
        )
        return tracks

    def _parse_imported_manifests(self, playback: Playback, settings: Settings, *, service=None) -> TrackSet:
        """Reopen only the authorized masters recorded by a portable export."""
        manifests: list[ParsedManifest] = []
        origins: dict[int, Playback] = {}
        for index, url in enumerate(playback.imported_manifest_urls, 1):
            variant = replace(
                playback, manifest_url=url, inline_manifest=None, json_manifest=None,
                alternate_manifest_urls=(), imported_manifest_urls=(), merge_manifests=False,
            )
            try:
                manifest = self._parse_playback_manifest(variant, settings)
            except Exception as exc:
                # Losing a source would silently change the exported inventory.
                # Do not refresh service APIs or expose signed URLs in this error.
                raise ValueError(
                    f"Could not read exported manifest {index}/{len(playback.imported_manifest_urls)}; "
                    "its URL may have expired. No service reauthorization was attempted."
                ) from exc
            manifests.append(manifest)
            origins.update({id(stream): variant for stream in self.downloader.streams(manifest)})
        merged = self.downloader.merge(manifests) if len(manifests) > 1 else manifests[0]
        streams = self.downloader.streams(merged)
        return self._apply_track_filter(
            playback,
            TrackSet(
                streams=streams, manifest=merged,
                origins={id(stream): origins[id(stream)] for stream in streams},
                merged_profiles=len(manifests) > 1,
            ),
            service,
        )

    def _parse_manifest_segments(
        self,
        playback: Playback,
        settings: Settings,
        *,
        service=None,
    ) -> TrackSet:
        """Parse and concatenate finite service-authorized timeline windows."""
        manifests = [self._parse_playback_manifest(playback, settings)]
        if service is None:
            self.log(
                "timeline merge requested without a service; using the primary "
                "authorized window only"
            )
        else:
            for index, variant in enumerate(
                service.manifest_segments(playback, self.log) or (),
                start=2,
            ):
                if not isinstance(variant, Playback):
                    continue
                try:
                    manifests.append(self._parse_playback_manifest(variant, settings))
                except Exception as exc:
                    self.log(f"timeline window {index} unavailable: {exc}")

        merged = self.downloader.merge_segments(
            manifests,
            duration=float(playback.manifest_duration or 0),
        )
        streams = self.downloader.streams(merged)
        origins = {id(stream): playback for stream in streams}
        self.log(
            f"merged {len(manifests)} authorized timeline windows into "
            f"{max((stream.segments_count for stream in streams), default=0)} segments"
        )
        return self._apply_track_filter(
            playback,
            TrackSet(streams=streams, manifest=merged, origins=origins),
            service,
        )

    def _parse_playback_manifest(
        self,
        playback: Playback,
        settings: Settings,
    ) -> ParsedManifest:
        """Parse the first usable authorized candidate for one playback."""
        if playback.json_manifest is not None:
            manifest = self._parse_manifest(self.parse_request(playback, settings))
            streams = self.downloader.streams(manifest)
            self._apply_playback_drm_hint(playback, streams)
            self._apply_video_range_hint(playback, streams)
            return self.downloader.adopt(manifest.request, streams)

        candidates = [str(playback.manifest_url or "")]
        candidates.extend(str(url) for url in playback.alternate_manifest_urls if url)
        candidates = list(dict.fromkeys(url for url in candidates if url))

        # Dictionary manifests have no URL candidates and keep the ordinary
        # single-load path. URL retries are opt-in facts supplied by a service.
        if not candidates:
            manifest = self._parse_manifest(self.parse_request(playback, settings))
            streams = self.downloader.streams(manifest)
            self._apply_playback_drm_hint(playback, streams)
            self._apply_video_range_hint(playback, streams)
            return self.downloader.adopt(manifest.request, streams)

        attempts = max(1, int(playback.manifest_attempts or 1))
        last_error: Exception | None = None
        for candidate_index, candidate in enumerate(candidates, 1):
            playback.manifest_url = candidate
            for attempt in range(1, attempts + 1):
                try:
                    manifest = self._parse_manifest(
                        self.parse_request(playback, settings)
                    )
                    streams = self.downloader.streams(manifest)
                except Exception as exc:  # one authorized candidate may be unavailable
                    last_error = exc
                    if attempt < attempts:
                        self.log(
                            f"Manifest unavailable; retrying {attempt + 1}/{attempts}"
                        )
                    elif candidate_index < len(candidates):
                        self.log(
                            "Manifest unavailable; trying authorized alternate "
                            f"{candidate_index + 1}/{len(candidates)}"
                        )
                    continue
                self._apply_playback_drm_hint(playback, streams)
                self._apply_video_range_hint(playback, streams)
                return self.downloader.adopt(manifest.request, streams)

        if last_error is not None:
            raise last_error
        raise ValueError("Playback did not provide a usable manifest URL")

    def _apply_track_filter(self, playback: Playback, tracks: TrackSet, service) -> TrackSet:
        """Add service-owned tracks, then apply an output-only track filter."""
        if service is None or (playback.from_export and getattr(service, "IS_REMOTE", False)):
            return self._split_muxed_audio(playback, tracks)
        augment = getattr(service, "augment_tracks", None)
        if callable(augment):
            extra = augment(playback, tracks, self.log)
            if extra is not None:
                extra = [stream for stream in extra if isinstance(stream, StreamInfo)]
                claimed = {
                    (stream.extra.get("subtitle_reference_url"), stream.language,
                     stream.extra.get("subtitle_kind") or stream.group_id or "normal")
                    for stream in extra if stream.extra.get("service_sidecar") == "subtitle"
                }
                # On import the portable source is executable without a plugin.
                # An installed plugin can take ownership of that exact subtitle
                # again; keep its prepare_download hook, never download both.
                native = [
                    stream for stream in tracks.streams
                    if not (
                        stream.extra.get("portable_subtitle_reference")
                        and (stream.extra.get("subtitle_reference_url"), stream.language,
                             stream.extra.get("subtitle_kind") or stream.group_id or "normal") in claimed
                    )
                ]
                direct = [s for s in extra if not s.extra.get("service_sidecar")] if getattr(service, "IS_REMOTE", False) else []
                if direct:
                    extra = [s for s in extra if s.extra.get("service_sidecar")]
                    native.extend(direct)
                    tracks.origins.update({id(s): playback for s in direct})
                if direct or len(native) != len(tracks.streams):
                    tracks.streams = native
                    if tracks.manifest is not None:
                        tracks.manifest = self.downloader.adopt(tracks.manifest.request, native)
                    tracks.origins = {id(stream): tracks.origins[id(stream)] for stream in native if id(stream) in tracks.origins}
                tracks.sidecars.extend(extra)
        if tracks.manifest is not None and tracks.manifest.request.source.json_document is not None:
            subtitles = exports._subtitle_sources(playback, tracks)
            if subtitles:
                request = tracks.manifest.request
                source = DeliverySource.from_json(with_subtitle_sources(request.source.json_document, subtitles))
                tracks.manifest = self.downloader.adopt(replace(request, source=source), tracks.streams)
        filter_tracks = getattr(service, "filter_tracks", None)
        if not callable(filter_tracks):
            return self._split_muxed_audio(playback, tracks)
        visible = filter_tracks(playback, tracks, self.log)
        if getattr(service, "IS_REMOTE", False) and tracks.manifest is not None:
            previous = {id(stream) for stream in tracks.streams}
            if visible is not None:
                visible = list(visible)
            tracks.manifest = self.downloader.finalize_remote_tracks(
                tracks.manifest, None if visible is None else {id(stream) for stream in visible},
            )
            tracks.streams = self.downloader.streams(tracks.manifest)
            native_ids = {id(stream) for stream in tracks.streams}
            tracks.origins = {key: origin for key, origin in tracks.origins.items() if key in native_ids}
            if visible is not None:
                removed = previous - native_ids
                visible = [stream for stream in visible if id(stream) not in removed]
        if visible is None:
            return self._split_muxed_audio(playback, tracks)
        visible = list(visible)
        visible_ids = {id(stream) for stream in visible}
        if not getattr(service, "IS_REMOTE", False):
            visible.extend(stream for stream in tracks.sidecars if id(stream) not in visible_ids)
        known = {id(stream) for stream in tracks.selectable_streams}
        foreign = [stream for stream in visible if id(stream) not in known]
        if foreign:
            raise ValueError(
                "service track filter returned a stream that did not come from "
                "the parsed manifest"
            )
        tracks.output_streams = visible
        self.log(
            f"service track filter: {len(visible)} of {len(tracks.streams)} "
            "streams available for output"
        )
        return self._split_muxed_audio(playback, tracks)

    def _split_muxed_audio(self, playback: Playback, tracks: TrackSet) -> TrackSet:
        if not playback.split_muxed_audio or playback.is_live or tracks.manifest is None:
            return tracks
        manifest, projections = self.downloader.split_muxed_audio(tracks.manifest)
        if manifest is tracks.manifest:
            return tracks
        origins = tracks.origins
        tracks.manifest = manifest
        tracks.streams = self.downloader.streams(manifest)
        tracks.origins = {
            id(child): origins[parent] for parent, children in projections.items()
            if parent in origins for child in children
        }
        if tracks.output_streams is not None:
            tracks.output_streams = [child for stream in tracks.output_streams
                                    for child in projections.get(id(stream), [stream])]
        tracks.selected = [child for stream in tracks.selected for child in projections.get(id(stream), [stream])]
        return tracks

    @staticmethod
    def _apply_video_range_hint(playback: Playback, streams: Sequence[StreamInfo]) -> None:
        from unidl.downloader.video_range import HDR_VIVID, is_hdr_vivid

        hint = str(playback.video_range_hint or "").strip().upper()
        if is_hdr_vivid(hint):
            hint = HDR_VIVID.upper()
        for stream in streams:
            if stream.media_type != "video":
                continue
            current = str(stream.video_range or "").strip().upper()
            if is_hdr_vivid(current):
                stream.video_range = HDR_VIVID
                continue
            if hint not in {"DV", "HDR10", "HDR10+", "HDR VIVID", "HLG", "EDR"}:
                continue
            if hint == "HDR VIVID" and current in {
                "HDR",
                "HDR10",
                "PQ",
                "VIVID",
            }:
                stream.video_range = HDR_VIVID
                continue
            if current in {"", "SDR", "UNKNOWN"}:
                stream.video_range = HDR_VIVID if hint == HDR_VIVID.upper() else hint

    def select_tracks(
        self,
        playback: Playback,
        settings: Settings,
        tracks: TrackSet,
        *,
        preserve_partial: bool = False,
    ) -> list[StreamInfo]:
        """Apply shared Track output selection to an already parsed ladder.

        ``preserve_partial`` is used by the interactive TUI only: hard
        constraints still set ``selection_error`` and block automatic delivery,
        but matching media types can be shown prechecked for manual repair.
        Headless callers retain the empty result on any unmatched constraint.
        """
        if not playback.is_live and bool(
            settings.inherited("probe_hdr_metadata", False)
            if callable(getattr(settings, "inherited", None))
            else settings.get("probe_hdr_metadata", False)
        ):
            try:
                from ..downloader.hdr_probe import probe_tracks_hdr_metadata

                probe_tracks_hdr_metadata(
                    tracks.selectable_streams,
                    headers=playback.headers,
                    proxy=playback.proxy,
                    log=self.log,
                )
            except Exception as exc:
                network_checkpoint()
                self.log(f"HDR metadata probe skipped: {exc}")
        result = self.auto_select_result(
            [
                stream for stream in tracks.selectable_streams
                if not self.cea708_block_reason(playback, settings, stream)
            ],
            settings,
            audio_only=playback.audio_only,
            strict=playback.strict_track_selection,
            quality_override=playback.video_quality_hint,
            output_scope=playback.output_scope or None,
            output_types=playback.output_types or None,
            video_selection=playback.video_selection or None,
            audio_selection=playback.audio_selection or None,
            subtitle_selection=playback.subtitle_selection or None,
            preserve_partial=preserve_partial,
        )
        tracks.selected = result.selected
        tracks.selection_error = "; ".join(result.unmatched)
        # Hybrid is a VOD transformation. A live/replay ladder is changing
        # while it is consumed and cannot be paired safely.
        if self.hybrid_enabled(settings, playback=playback, tracks=tracks):
            tracks.selected = self.ensure_hybrid_tracks(tracks, tracks.selected)
        return tracks.selected

    @staticmethod
    def cea708_block_reason(playback: Playback, settings: Settings, stream: StreamInfo) -> str:
        from ..downloader.captions import cea708_unavailable

        return cea708_unavailable(
            stream,
            live=playback.is_live and getattr(playback.live_window, "mode", None) != "vod",
            raw=Engine.original_track_output(settings) or settings.get("sub_format", "srt") == "raw",
        )

    def hydrate_selected_track_kids(
        self,
        playback: Playback,
        settings: Settings,
        tracks: TrackSet,
    ) -> None:
        """Make selected-track KIDs authoritative before reporting/licensing.

        Master-level session/adaptation KIDs are useful licence hints, but they
        are not the identity of every rendition.  Once the user has selected
        tracks, use the native downloader's child-playlist/init probing on those
        tracks only.  The same native objects are then used by the delivery plan,
        so Core, the delivery screen and decryption share one KID inventory for
        HLS, DASH and ISM alike.
        """
        selected = list(tracks.selected)
        if not selected:
            return
        from ..downloader.captions import bind_caption_sources

        bind_caption_sources(selected, tracks.streams)
        request = (
            tracks.manifest.request
            if tracks.manifest is not None
            else self.parse_request(playback, settings)
        )
        hydrate = getattr(self.downloader, "hydrate_selected", None)
        if not callable(hydrate):
            return
        try:
            hydrate(
                request,
                selected,
                request_timeout=max(1, int(settings.get("http_timeout", 30) or 30)),
            )
        except Exception as exc:  # optional metadata must not block delivery
            self.log(f"selected-track KID probe skipped: {exc}")

    @staticmethod
    def original_track_output(settings: Settings | dict[str, object]) -> bool:
        return str(settings.get("muxer", "auto") or "auto").strip().lower() == "none"

    @staticmethod
    def hybrid_enabled(
        settings: Settings | None,
        *,
        playback: Playback | None = None,
        tracks: TrackSet | None = None,
    ) -> bool:
        if settings is None:
            return False
        if Engine.original_track_output(settings):
            return False
        if playback is not None and playback.is_live:
            return False
        scoped = getattr(settings, "inherited", None)
        value = scoped("dolby_vision_hybrid", False) if callable(scoped) else settings.get("dolby_vision_hybrid", False)
        return bool(value)

    @staticmethod
    def ensure_hybrid_tracks(tracks: TrackSet, selected: Sequence[StreamInfo]) -> list[StreamInfo]:
        """Add matching HDR base/DV ingredients when hybrid output is enabled."""
        chosen_ids = {id(stream) for stream in selected}
        videos = [stream for stream in tracks.selectable_streams if stream.media_type == "video" and not stream.is_live]
        dv = [stream for stream in videos if "DV" in str(stream.video_range or "").upper() and "HDR10" not in str(stream.video_range or "").upper()]
        hdr = [stream for stream in videos if str(stream.video_range or "").upper() in {"HDR10", "HDR10+", "HDR"}]
        # The DV layer is metadata only. Use the lowest available DV rendition,
        # regardless of its resolution; the selected HDR rendition is the base.
        lowest_dv = min(dv, key=lambda item: (_resolution_height(item.resolution), item.bandwidth or 0), default=None)
        chosen_videos = [stream for stream in selected if stream.media_type == "video"]
        selected_hdr = [stream for stream in chosen_videos if stream in hdr]
        selected_dv = [stream for stream in chosen_videos if stream in dv]
        if selected_hdr and lowest_dv is not None:
            chosen_ids.difference_update(id(stream) for stream in selected_dv if stream is not lowest_dv)
            chosen_ids.add(id(lowest_dv))
        elif selected_dv and hdr:
            chosen_ids.difference_update(id(stream) for stream in selected_dv)
            chosen_ids.add(id(lowest_dv or selected_dv[0]))
            chosen_ids.add(id(max(hdr, key=lambda item: item.bandwidth or 0)))
        else:
            return list(selected)
        return [stream for stream in tracks.selectable_streams if id(stream) in chosen_ids]

    def load_tracks(
        self,
        playback: Playback,
        settings: Settings,
        *,
        service=None,
    ) -> TrackSet:
        """Parse and select tracks for non-interactive engine callers."""
        tracks = self.parse_tracks(playback, settings, service=service)
        self.select_tracks(playback, settings, tracks)
        return tracks

    def auto_select(
        self,
        streams: Sequence[StreamInfo],
        settings: Settings,
        *,
        audio_only: bool = False,
        strict: bool = False,
        quality_override: str = "",
    ) -> list[StreamInfo]:
        """Apply the shared track settings against a real ladder."""
        return self.auto_select_result(
            streams,
            settings,
            audio_only=audio_only,
            strict=strict,
            quality_override=quality_override,
        ).selected

    @staticmethod
    def output_scope_types(
        settings: Settings,
        *,
        scope: str | None = None,
        output_types: Sequence[str] | None = None,
    ) -> set[str]:
        """Return the media types automatic output selection should consider.

        ``package`` is deliberately the compatibility default. The narrower
        scopes are opt-in and prevent an absent audio/subtitle rendition from
        blocking a batch whose purpose is to collect only the requested type.
        """
        scope = str(scope or settings.get("output_scope", "package") or "package").strip().lower()
        if scope == "video":
            return {"video"}
        if scope == "audio":
            return {"audio"}
        if scope == "subtitle":
            return {"subtitle"}
        if scope == "custom":
            raw_value = output_types if output_types is not None else settings.get("output_types", "")
            raw = (
                list(raw_value)
                if isinstance(raw_value, (list, tuple, set))
                else str(raw_value or "").split(",")
            )
            selected = {
                str(token).strip().lower()
                for token in raw
                if str(token).strip().lower() in {"video", "audio", "subtitle"}
            }
            return selected or {"video", "audio", "subtitle"}
        return {"video", "audio", "subtitle"}

    def auto_select_result(
        self,
        streams: Sequence[StreamInfo],
        settings: Settings,
        *,
        audio_only: bool = False,
        strict: bool = False,
        quality_override: str = "",
        output_scope: str | None = None,
        output_types: Sequence[str] | None = None,
        video_selection: str | None = None,
        audio_selection: str | None = None,
        subtitle_selection: str | None = None,
        preserve_partial: bool = False,
    ) -> SelectionResult:
        """Return automatic tracks and the hard constraints that missed.

        A constrained empty result is intentional: callers can present the full
        ladder for manual correction instead of downloading an unrelated track.
        """
        streams = self._normalize_audio_only_streams(streams, audio_only=audio_only)
        options = SelectionOptions()
        selected_types = {"audio"} if audio_only else self.output_scope_types(
            settings,
            scope=output_scope,
            output_types=output_types,
        )

        if audio_only:
            # No video selector at all rather than a filter that drops it: a
            # radio stream has no video ladder to rank, and UniDL refuses
            # --audio-format outright if a video track is selected.
            selected = self._select_audio_only(streams, settings)
            if selected or not any(stream.media_type == "audio" for stream in streams):
                return SelectionResult(selected)
            return SelectionResult([], ("audio",))

        if "video" in selected_types:
            quality = quality_override or settings.get("video_quality", "best")
            codec = settings.get("video_codec", "any")
            video_range = settings.get("video_range", "any")
            parts = []
            if quality == "best":
                parts.append("for=best")
            elif quality == "worst":
                parts.append("for=worst")
            elif quality:
                parts.append(f"res={quality}")
                parts.append("for=best")
            if codec and codec != "any":
                parts.append(f"codecs={codec}")
            if video_range and video_range != "any":
                parts.append(f"range={video_range}")
            options.select_video = ":".join(parts) if parts else "best"
            options.video_selection = str(video_selection or settings.get("video_selection", "best") or "best").lower()
            options.require_video = bool(settings.get("require_video", False))
            options.merge_video = bool(settings.get("merge_video", False))

        audio_parts = []
        if "audio" in selected_types:
            langs = str(settings.get("audio_langs", "") or "").strip()
            if langs:
                audio_parts.append(f"lang={langs}")
            audio_codec = settings.get("audio_codec", "any")
            audio_profile = settings.get("audio_profile", "any")
            # ``atmos`` was historically exposed as a codec. Preserve old config
            # files while routing it through the normalized profile matcher.
            if str(audio_codec).lower() == "atmos" and str(audio_profile).lower() in {"", "any"}:
                audio_codec = "any"
                audio_profile = "atmos"
            if audio_codec and audio_codec != "any":
                audio_parts.append(f"codecs={audio_codec}")
            if audio_profile and audio_profile != "any":
                audio_parts.append(f"profile={audio_profile}")
            channels = settings.get("audio_channels", "any")
            if channels and channels != "any":
                audio_parts.append(f"channels={channels}")
            audio_selection = str(audio_selection or settings.get("audio_selection", "best") or "best").lower()
            audio_quality = str(settings.get("audio_quality", "best") or "best").lower()
            audio_parts.append("for=all" if audio_selection == "all" else f"for={audio_quality}")
            options.select_audio = ":".join(audio_parts)
            options.require_audio = bool(settings.get("require_audio", False))
            options.audio_codec_priority = str(settings.get("audio_codec_priority", "") or "").strip() or None

        sub_langs = str(settings.get("sub_langs", "") or "").strip()
        dub_subtitles = str(settings.get("dub_subtitles", "all") or "all").strip().lower()
        dub_audio_langs = str(settings.get("audio_langs", "") or "").strip() or None
        if "subtitle" in selected_types and (
            (sub_langs and sub_langs != "none")
            or selected_types == {"subtitle"}
        ):
            subtitle_kinds = str(settings.get("subtitle_kinds", "normal,forced") or "all").strip()
            subtitle_selection = str(subtitle_selection or settings.get("subtitle_selection", "all") or "all").lower()
            subtitle_parts = []
            if sub_langs and sub_langs not in {"all", "none"}:
                subtitle_parts.append(f"lang={sub_langs}")
            if subtitle_kinds and subtitle_kinds != "all":
                subtitle_parts.append(f"kind={subtitle_kinds}")
            subtitle_parts.append(f"for={subtitle_selection}")
            options.select_subtitle = ":".join(subtitle_parts)
            options.dub_subtitles = dub_subtitles if dub_subtitles != "all" else None
            options.dub_subtitle_langs = dub_audio_langs
            options.require_subtitles = bool(settings.get("require_subtitles", False))
            options.subtitle_type_priority = str(settings.get("subtitle_type_priority", "") or "").strip() or None
        elif "subtitle" in selected_types and bool(settings.get("require_subtitles", False)):
            options.dub_subtitles = dub_subtitles if dub_subtitles != "all" else None
            options.dub_subtitle_langs = dub_audio_langs
            options.require_subtitles = True
            options.subtitle_type_priority = str(settings.get("subtitle_type_priority", "") or "").strip() or None

        result = select_streams_detailed(list(streams), options)
        if selected_types != {"video", "audio", "subtitle"}:
            available_types = {
                "subtitle" if stream.media_type in {"subtitle", "subtitles", "text"} else stream.media_type
                for stream in streams
            }
            for media_type in sorted(selected_types - available_types):
                result = SelectionResult(result.selected, (*result.unmatched, media_type))
        chosen = result.selected
        if result.unmatched and not preserve_partial:
            # The unmatched media type remains unselected. Headless callers
            # keep the historical empty result; the TUI opts into the partial
            # result only to show matching rows prechecked in the manual picker.
            return SelectionResult([], result.unmatched)
        if (
            strict
            and "video" in selected_types
            and any(stream.media_type == "video" for stream in streams)
            and not any(stream.media_type == "video" for stream in chosen)
        ):
            return SelectionResult([], ("video",))
        if not chosen and streams and not result.unmatched:
            allowed_streams = [
                s for s in streams
                if ("subtitle" if s.media_type in {"subtitle", "subtitles", "text"} else s.media_type) in selected_types
            ]
            best_video = next((s for s in allowed_streams if s.media_type == "video"), None)
            best_audio = next((s for s in allowed_streams if s.media_type == "audio"), None)
            chosen = [s for s in (best_video, best_audio) if s is not None] or (allowed_streams[:1] if allowed_streams else [])
        return SelectionResult(chosen, result.unmatched)

    @staticmethod
    def _normalize_audio_only_streams(
        streams: Sequence[StreamInfo], *, audio_only: bool
    ) -> list[StreamInfo]:
        """Repair direct audio misclassified as video by a media probe.

        Some MP3 files carry an attached cover image. ffprobe reports that image
        as a video stream, and a direct parser that prefers video then leaves an
        audio-only playback with no selectable audio track. The playback's title
        kind is authoritative here; direct streams and a single HLS media
        playlist are eligible, even when the signed URL has no useful extension.
        """
        selected = list(streams)
        if not audio_only or any(stream.media_type == "audio" for stream in selected):
            return selected
        audio_extensions = {"aac", "ac3", "eac3", "flac", "m4a", "m4b", "mp3", "ogg", "opus", "wav"}
        audio_codecs = ("aac", "ac-3", "e-ac-3", "eac3", "flac", "mp3", "mp4a", "opus", "vorbis")
        for stream in selected:
            if stream.media_type != "video" or stream.manifest_type not in {"direct", "hls"}:
                continue
            extension = str(stream.extension or "").lower().lstrip(".")
            if not extension:
                path = urlsplit(str(stream.url or stream.original_url or "")).path
                extension = path.rsplit(".", 1)[-1].lower() if "." in path else ""
            codec = str(stream.codecs or "").lower()
            if extension in audio_extensions or codec.startswith(audio_codecs) or len(selected) == 1:
                stream.media_type = "audio"
        return selected

    def _select_audio_only(
        self, streams: Sequence[StreamInfo], settings: Settings
    ) -> list[StreamInfo]:
        """Best audio, and nothing else.

        Subtitles are left out too: a radio programme rarely has any, and where
        one exists it cannot be muxed into an MP3, so selecting it would only
        produce a stray file and a confusing track list.
        """
        options = SelectionOptions()
        parts = []
        langs = str(settings.get("audio_langs", "") or "").strip()
        if langs:
            parts.append(f"lang={langs}")
        codec = settings.get("audio_codec", "any")
        profile = settings.get("audio_profile", "any")
        if str(codec).lower() == "atmos" and str(profile).lower() in {"", "any"}:
            codec, profile = "any", "atmos"
        if codec and codec != "any":
            parts.append(f"codecs={codec}")
        if profile and profile != "any":
            parts.append(f"profile={profile}")
        quality = str(settings.get("audio_quality", "best") or "best").lower()
        parts.append(f"for={quality}")
        options.select_audio = ":".join(parts)
        options.require_audio = bool(settings.get("require_audio", False))
        options.audio_codec_priority = str(settings.get("audio_codec_priority", "") or "").strip() or None

        chosen = [s for s in select_streams(list(streams), options) if s.media_type == "audio"]
        return chosen

    # ------------------------------------------------------------------ audio
    def audio_format_for(
        self,
        playback: Playback,
        settings: Settings,
        tracks: TrackSet | None = None,
    ) -> str | None:
        """The container to re-encode audio into, or None to keep the original.

        Only meaningful for an audio-only playback. A value the native engine cannot
        produce is treated as "keep the original" rather than passed through to
        fail at the last moment.
        """
        if not playback.audio_only or self.original_track_output(settings):
            return None
        wanted = str(settings.get("audio_format", "mp3") or "").lower()
        if wanted == "auto":
            wanted = self._automatic_audio_format(playback, tracks)
        if wanted in ("", "source", "none"):
            return None
        supported = self.downloader.audio_formats()
        if supported and wanted not in supported:
            self.log(f"UniDL cannot produce {wanted}; keeping the original audio")
            return None
        return wanted

    @staticmethod
    def _automatic_audio_format(
        playback: Playback,
        tracks: TrackSet | None,
    ) -> str:
        """Keep lossless and special audio codecs intact in auto mode.

        AAC and MP3 retain the historical MP3 export. ALAC and FLAC get common
        lossless containers with their audio copied unchanged; Atmos/E-AC-3 and
        unknown codecs stay in their source container so spatial information is
        not discarded. The service's explicit codec hint is authoritative when a
        direct source has not populated parsed stream metadata yet.
        """
        declared_codec = str(playback.audio_codec_hint or "").strip().casefold()
        if declared_codec.startswith("alac"):
            return "alac"
        if declared_codec.startswith("flac"):
            return "flac"
        if declared_codec.startswith(("ec-3", "eac3", "ac-3", "ac3")):
            return "m4a"
        ordinary_prefixes = ("mp4a", "aac", "mp3", "mpa")
        if declared_codec:
            return "mp3" if declared_codec.startswith(ordinary_prefixes) else "source"
        selected = list(getattr(tracks, "selected", ()) or ())
        if not selected:
            selected = list(getattr(tracks, "streams", ()) or ())
        if not selected:
            return "mp3"
        for stream in selected:
            codec = Engine._audio_codec_hint(stream)
            if codec.startswith("alac"):
                return "alac"
            if codec.startswith("flac"):
                return "flac"
            if codec.startswith(("ec-3", "eac3", "ac-3", "ac3")):
                return "m4a"
            if not codec or not codec.startswith(ordinary_prefixes):
                return "source"
        return "mp3"

    @staticmethod
    def _audio_codec_hint(stream) -> str:
        codec = str(getattr(stream, "codecs", "") or "").strip().casefold()
        if codec:
            return codec
        hints = " ".join(
            str(getattr(stream, field, "") or "").casefold()
            for field in ("name", "id", "group_id", "url", "original_url")
        )
        for marker in ("alac", "flac", "ec-3", "eac3", "ac-3", "mp4a", "aac", "mp3", "mpa"):
            if marker in hints:
                return marker
        return ""

    def write_audio_sidecar(
        self,
        playback: Playback,
        *,
        include_lyrics: bool = True,
    ) -> Path | None:
        """Write the ID3 tags UniDL reads with ``--audio-metadata-file``.

        A real file rather than flags, because that is the interface UniDL
        offers, and because an exported command has to still work when it is
        re-run later - which it would not if the tags only existed in memory.
        """
        tags = dict(playback.audio_tags)
        if include_lyrics and playback.lyrics is not None and playback.lyrics.plain_text:
            tags["lyrics"] = playback.lyrics.plain_text
        if not tags:
            return None
        directory = self.config.paths.temp / "audio-tags"
        private_directory(directory)
        path = directory / f"{playback.save_name}.json"
        try:
            atomic_write_text(
                path,
                json.dumps(tags, ensure_ascii=False, indent=2) + "\n",
            )
        except OSError as exc:
            self.log(f"could not write audio tags: {exc}")
            return None
        return path

    def write_chapters_sidecar(
        self,
        playback: Playback,
        tracks: TrackSet | None = None,
    ) -> Path | None:
        """Persist service chapter metadata for command export and native muxing.

        The content digest is part of the name so a later title with the same
        release name cannot silently rewrite the chapters referenced by an older
        saved command.  The downloader reads this neutral JSON and generates the
        muxer-specific metadata file only while muxing.
        """
        if not playback.chapters:
            return None
        # A forward live pipe is assembled continuously and cannot be rewritten
        # with a static chapter table. Replay windows explicitly taken as VOD are
        # finite, so they may still use the normal container-metadata path.
        if playback.is_live and (
            playback.live_window is None or playback.live_window.mode != "vod"
        ):
            return None
        def positive_duration(value: object) -> float | None:
            try:
                seconds = float(value)
            except (TypeError, ValueError):
                return None
            return seconds if math.isfinite(seconds) and seconds > 0 else None

        duration_seconds: list[float] = []
        title_duration = positive_duration(getattr(playback.title, "duration", None))
        if title_duration is not None:
            duration_seconds.append(title_duration)
        if tracks is not None:
            for stream in tracks.selected:
                duration = positive_duration(
                    getattr(stream, "total_duration", None)
                    or getattr(stream, "duration", 0)
                    or 0
                )
                if duration is not None:
                    duration_seconds.append(duration)
        duration_ms = round(max(duration_seconds) * 1000) if duration_seconds else None
        chapters = normalize_chapters(playback.chapters, duration_ms=duration_ms)
        playback.chapters = list(chapters)
        document = {
            "kind": "unidl-chapters",
            "version": 1,
            "chapters": [chapter.as_document() for chapter in chapters],
        }
        payload = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
        directory = self.config.paths.temp / "chapters"
        private_directory(directory)
        path = directory / f"{playback.save_name}.{digest}.json"
        try:
            atomic_write_text(path, payload)
        except OSError as exc:
            self.log(f"could not write chapters: {exc}")
            return None
        return path

    @staticmethod
    def embed_chapters(settings: Settings | dict[str, object]) -> bool:
        """Whether this delivery should pass chapter metadata to the muxer.

        The switch is a shared *service Track/output setting*, so every service
        gets the same wording and default while retaining an independent value.
        Older/headless settings objects do not declare it; those keep the safe
        historical default of embedding chapters.
        """
        if Engine.original_track_output(settings):
            return False
        value = settings.get("embed_chapters", True)
        if isinstance(value, str):
            return value.strip().casefold() not in {"", "0", "false", "no", "off"}
        return bool(value)

    @staticmethod
    def embed_lyrics(settings: Settings | dict[str, object]) -> bool:
        value = settings.get("embed_lyrics", True)
        if isinstance(value, str):
            return value.strip().casefold() not in {"", "0", "false", "no", "off"}
        return bool(value)

    @staticmethod
    def _output_service_id(playback: Playback, service=None) -> str:
        """Resolve the per-service output folder namespace for delivery.

        Remote services keep their registered ID (e.g. ``remote_ruutu``) so
        finished media, attachments, NFOs, commands, and UI previews stay in
        one folder instead of splitting between local and remote directories.
        Synthetic portable-import fallbacks keep their recorded source ID.
        """
        if service is not None:
            export_source = str(getattr(service, "_EXPORT_SOURCE_ID", "") or "").strip()
            if export_source:
                return export_source
            service_id = str(getattr(service, "ID", "") or "").strip()
            if service_id:
                return service_id
        return str(getattr(playback.title, "service", "") or "").strip()

    # --------------------------------------------------------------- download
    def save_dir(
        self,
        settings: Settings | None = None,
        service: str = "",
        *,
        title=None,
    ) -> Path:
        """Where finished files land: root, service, and optional episode folders.

        One answer for downloads and live recordings both, because they are the same
        question and answering it in two places is how they end up in two folders.
        The setting wins over the configured path so it can be changed without
        editing a file, and an empty setting means "whatever unidl.yaml says" rather
        than "nowhere".

        The per-service folder is not optional. An optional episode template is
        applied below it only for structured ``TitleKind.EPISODE`` values; movies,
        live programs and audio tracks retain the service-level layout.
        """
        root = finished_download_root(self.config, settings)
        name = _folder_name(service)
        directory = root / name if name else root
        folder_template = str(
            (settings.get("episode_folder_template") if settings else "") or ""
        ).strip()
        if title is not None and folder_template:
            directory = directory.joinpath(*render_episode_folder(folder_template, title, service))
        sports_folder = str(
            (settings.get("sports_folder_template") if settings else "") or ""
        ).strip()
        if title is not None and sports_folder:
            directory = directory.joinpath(*render_sports_folder(sports_folder, title, service))
        return directory

    def download_attachments(self, playback: Playback, settings: Settings, *, service: str = "") -> tuple[Path, ...]:
        """Download optional title attachments as independent sidecar files."""
        if not settings.get("download_attachments", True):
            return ()
        attachments = tuple(playback.attachments or ())
        if not attachments:
            return ()
        target_dir = private_directory(
            self.save_dir(settings, service or playback.title.service, title=playback.title)
            / f"{safe_filename(playback.save_name)}.attachments"
        )
        written: list[Path] = []
        for index, attachment in enumerate(attachments, start=1):
            try:
                source = attachment.url
                parsed = urlsplit(source)
                mime = attachment.mime_type
                if source.lower().startswith("data:"):
                    header, separator, encoded = source.partition(",")
                    if not separator or ";base64" not in header.casefold():
                        raise ValueError("data attachment is not base64 encoded")
                    try:
                        data = base64.b64decode("".join(encoded.split()), validate=True)
                    except (binascii.Error, ValueError) as exc:
                        raise ValueError("data attachment is invalid") from exc
                    mime = mime or header[5:].split(";", 1)[0]
                elif parsed.scheme in {"http", "https"} and parsed.netloc:
                    with network_get(source, headers=dict(attachment.headers), proxies=(
                        {"http": playback.proxy, "https": playback.proxy} if playback.proxy else None
                    ), timeout=(5.0, 30.0), stream=True) as response:
                        response.raise_for_status()
                        mime = mime or response.headers.get("Content-Type", "").split(";", 1)[0]
                        data = response.raw.read(_MAX_ATTACHMENT_BYTES + 1, decode_content=True)
                else:
                    if playback.from_export:
                        raise ValueError("local file attachments are not permitted in imported exports")
                    local_path = Path(source).expanduser()
                    if not local_path.is_file():
                        raise ValueError("attachment must be a regular local file")
                    if local_path.stat().st_size > _MAX_ATTACHMENT_BYTES:
                        raise ValueError("attachment exceeds the 32 MiB safety limit")
                    with local_path.open("rb") as local_fh:
                        data = local_fh.read(_MAX_ATTACHMENT_BYTES + 1)
                if not data:
                    raise ValueError("attachment is empty")
                if len(data) > _MAX_ATTACHMENT_BYTES:
                    raise ValueError("attachment exceeds the 32 MiB safety limit")
                filename = attachment.filename
                if not filename:
                    suffix = Path(parsed.path).suffix if parsed.path else ""
                    suffix = suffix if suffix and len(suffix) <= 12 else ""
                    suffix = suffix or mimetypes.guess_extension(mime or "") or ".bin"
                    filename = f"{index:02d}.{attachment.kind}{suffix}"
                path = target_dir / safe_filename(filename, label="attachment filename")
                if path.exists():
                    path = target_dir / safe_filename(f"{index:02d}.{path.stem}{path.suffix}", label="attachment filename")
                written.append(atomic_write_bytes(path, data))
                self.log(f"attachment saved -> {path}")
            except Exception as exc:  # noqa: BLE001 - attachments are auxiliary
                self.log(f"warning: attachment skipped ({attachment.name}): {exc}")
        return tuple(written)

    @staticmethod
    def delivery_source(playback: Playback) -> DeliverySource:
        """Represent a service playback without a downloader-specific temp file."""
        if playback.inline_manifest:
            text = str(playback.inline_manifest)
            if text.lstrip().startswith("#EXTM3U"):
                return DeliverySource.from_hls(text.rstrip() + "\n")
            return DeliverySource.from_dash(text)
        if playback.json_manifest is not None:
            return DeliverySource.from_json(playback.json_manifest)
        if playback.manifest_url:
            manifest = str(playback.manifest_url)
            if manifest.lstrip("\ufeff\r\n\t ").upper().startswith("#EXTM3U"):
                return DeliverySource.from_hls(manifest.rstrip() + "\n")
            return DeliverySource.from_reference(manifest)
        raise ValueError("Playback did not provide a delivery source")

    def delivery_plan(
        self,
        playback: Playback,
        settings: Settings,
        tracks: TrackSet,
        *,
        service=None,
    ) -> DeliveryPlan:
        """Build the Core contract consumed by UniDL's native downloader."""
        if not tracks.selected:
            raise ValueError("a delivery plan needs at least one selected track")
        overrides = _delivery_overrides(playback.extra_args)
        debug = bool(settings.get("debug", False)) and _service_debug_logging_enabled(service)
        proxy_downloads = bool(settings.get("proxy_downloads", True))
        download_proxy = playback.proxy if proxy_downloads else None
        direct_audio_no_probe = (
            playback.audio_only
            and playback.drm is None
            and playback.json_manifest is None
            and bool(playback.manifest_url)
            and Path(urlsplit(str(playback.manifest_url)).path).suffix.lower()
            in _DIRECT_AUDIO_EXTENSIONS
        )
        source = (
            tracks.manifest.request.source
            if tracks.manifest is not None
            else self.delivery_source(playback)
        )
        # A standalone command reparses the master playlist.  When the picker
        # already inspected HLS child playlists, that second parse must do the
        # same or its lazy hydration can report a different per-rendition KID
        # (Disney+ commonly publishes a session KID on the master and a
        # representation KID on the media playlist).  Keep the exported command
        # aligned with the KID shown by Core while retaining the faster lazy
        # path for unencrypted/metadata-only HLS selections.
        hls_details = bool(settings.get("hls_details", False)) or any(
            stream.manifest_type in {"hls", "m3u"}
            and bool(api.stream_key_ids(stream))
            for stream in tracks.selected
        )
        request = ParseRequest(
            source,
            ParsePolicy(
                headers=dict(playback.headers),
                proxy=download_proxy,
                use_system_proxy=proxy_downloads,
                details=hls_details,
                no_probe=direct_audio_no_probe,
                base_url=playback.manifest_base_url,
                append_url_params=overrides.append_url_params,
                ad_keywords=tuple(overrides.ad_keywords),
                drop_video=normalize_drop_video_pattern(
                    settings.get("drop_video", "")
                ),
            ),
            scratch_dir=self.config.paths.temp / "manifests",
        )
        if tracks.manifest is None:
            manifest = self.downloader.adopt(request, tracks.streams)
        else:
            bound = self.downloader.streams(tracks.manifest)
            if len(bound) != len(tracks.streams) or any(
                left is not right
                for left, right in zip(bound, tracks.streams, strict=True)
            ):
                raise ValueError("parsed manifest does not match the track picker")
            manifest = ParsedManifest(
                request,
                tracks.manifest.tracks,
                tracks.manifest.backend_state,
            )
        track_ids = {
            id(stream): track.track_id
            for track, stream in zip(
                manifest.tracks,
                self.downloader.streams(manifest),
                strict=True,
            )
        }
        native_selected = [stream for stream in tracks.selected if id(stream) in track_ids]
        sidecar_selected = [
            stream
            for stream in tracks.selected
            if id(stream) not in track_ids and stream.extra.get("service_sidecar")
        ]
        unknown_selected = [
            stream
            for stream in tracks.selected
            if id(stream) not in track_ids and stream not in sidecar_selected
        ]
        selected_track_ids = tuple(
            track_ids[id(stream)]
            for stream in native_selected
            if id(stream) in track_ids
        )
        if unknown_selected:
            raise ValueError("selected track is not part of the parsed manifest")
        if self.original_track_output(settings) and sidecar_selected:
            wanted = {
                (
                    stream.extra.get("subtitle_reference_url") or stream.url,
                    stream.language or "und",
                    stream.extra.get("subtitle_kind") or stream.group_id or "normal",
                )
                for stream in sidecar_selected
                if stream.extra.get("service_sidecar") == "subtitle"
            }
            references = exports._subtitle_sources(playback, tracks)
            selected_references = {
                subtitle_source_identity(reference)
                for reference in references
                if (reference["url"], reference["language"], reference["kind"]) in wanted
            }
            if selected_references:
                manifest = self.downloader.with_subtitles(manifest, references)
                selected_native = {id(stream) for stream in native_selected}
                selected_track_ids = tuple(
                    track.track_id
                    for track, stream in zip(manifest.tracks, self.downloader.streams(manifest), strict=True)
                    if id(stream) in selected_native or (
                        stream.extra.get("portable_subtitle_reference") is not None
                        and subtitle_source_identity(stream.extra["portable_subtitle_reference"]) in selected_references
                    )
                )
        original_imports_only = (
            self.original_track_output(settings)
            and not selected_track_ids
            and bool(sidecar_selected)
            and bool(playback.mux_imports)
        )
        if original_imports_only:
            # Subtitle-only service selections may have no native manifest
            # track. Deliver the already prepared source files as real tracks,
            # rather than inventing a selected video or silently dropping them.
            references = [
                {
                    "url": str(Path(track.path).expanduser().resolve()),
                    "language": track.language,
                    "name": track.name,
                    "kind": track.kind,
                    "original": track.original,
                    "format": Path(track.path).suffix.lstrip("."),
                }
                for track in playback.mux_imports
            ]
            request = replace(
                request,
                source=DeliverySource.from_json({"subtitles": references}),
                policy=replace(request.policy, no_probe=True),
            )
            manifest = self.downloader.adopt(request, api.subtitle_streams(references))
            selected_track_ids = tuple(track.track_id for track in manifest.tracks)

        selected_output_types = self.output_scope_types(
            settings,
            scope=playback.output_scope or None,
            output_types=playback.output_types or None,
        )
        audio_format = (
            self.audio_format_for(playback, settings, tracks)
            if playback.audio_only or "audio" in selected_output_types
            else None
        )
        audio_sidecar = (
            self.write_audio_sidecar(
                playback,
                include_lyrics=self.embed_lyrics(settings),
            )
            if audio_format
            else None
        )
        output_types = self.output_scope_types(
            settings,
            scope=playback.output_scope or None,
            output_types=playback.output_types or None,
        )
        original_tracks = self.original_track_output(settings)
        separate_output = original_tracks or output_types != {"video", "audio", "subtitle"}
        mux_format = None if playback.audio_only or separate_output else self._configured_mux_format(playback, settings)
        chapters_sidecar = (
            self.write_chapters_sidecar(playback, tracks)
            if mux_format not in {"ts", "m2ts"} and self.embed_chapters(settings)
            else None
        )
        mux = False if separate_output or playback.audio_only else None
        drm = playback.drm
        live_real_time_merge = bool(settings.get("live_real_time_merge", True))
        live_keep_segments = bool(settings.get("live_keep_segments", False))
        # The downloader supplies POSIX FIFOs and a native Windows named-pipe
        # adapter, so the live experience stays real-time on both platforms.
        live_pipe_mux = (
            bool(settings.get("live_pipe_mux", True))
            and not bool(audio_format)
            and _live_pipe_mux_supported()
        )
        if overrides.live_real_time_merge is not None:
            live_real_time_merge = overrides.live_real_time_merge
        if overrides.live_keep_segments is not None:
            live_keep_segments = overrides.live_keep_segments
        if overrides.live_pipe_mux is not None:
            live_pipe_mux = overrides.live_pipe_mux
        if separate_output or playback.audio_only:
            live_pipe_mux = False

        live_perform_as_vod = overrides.live_perform_as_vod
        live_dvr_from_start: bool | None = None
        live_dvr_start_at: str | None = None
        live_dvr_end_at: str | None = None
        window = playback.live_window
        if window is not None and window.mode == "vod":
            live_perform_as_vod = True
        elif window is not None and window.mode == "start":
            live_dvr_from_start = True
        elif window is not None and window.mode == "offset" and window.start_at:
            live_dvr_start_at = window.start_at
            live_dvr_end_at = window.end_at or None
        live_record_limit: str | None = None
        if playback.is_live and (window is None or window.records_forward):
            value = normalize_live_record_limit(
                playback.live_record_limit
                or settings.get("live_record_limit", "")
                or ""
            )
            live_record_limit = value or None

        muxer = str(settings.get("muxer", "auto") or "auto")
        if muxer not in {"auto", "ffmpeg", "mkvmerge", "mp4box", "none"}:
            muxer = "auto"
        subtitle_output = str(
            playback.subtitle_output
            or (
                settings.inherited("subtitle_output", "muxed")
                if hasattr(settings, "inherited")
                else settings.get("subtitle_output", "muxed")
            )
            or "muxed"
        )
        if subtitle_output not in {"muxed", "external", "none"}:
            subtitle_output = "muxed"
        downloader = str(settings.get("segment_downloader", "python") or "python")
        if downloader not in {"python", "aria2c", "auto"}:
            downloader = "python"
        decrypter = str(settings.get("decrypter", "python") or "python")
        if decrypter not in {"python", "rust", "auto", "internal"}:
            decrypter = "python"
        max_speed = str(settings.get("max_speed", "") or "").strip() or None
        default_subtitle_choice = self.default_subtitle_choice(playback, settings, tracks)
        if default_subtitle_choice is not None:
            self._annotate_subtitle_imports(playback, tracks, default_subtitle_choice)
        policy = DownloadPolicy(
            verify_keys=bool(settings.get("verify_content_keys", False)),
            workers=int(settings.get("workers", 16) or 16),
            retries=max(0, int(settings.get("retries", 5))),
            concurrent_tracks=bool(settings.get("concurrent_tracks", True)),
            max_speed=max_speed,
            http_timeout=max(1, int(settings.get("http_timeout", 30) or 30)),
            check_segments_count=bool(settings.get("check_segments_count", True)),
            resume=bool(settings.get("resume_parts", True)),
            downloader=downloader,
            decrypter=decrypter,
            mux=mux,
            mux_format=mux_format,
            muxer=muxer,
            subtitle_output=subtitle_output,
            default_audio=self.default_audio_preference(playback, settings),
            default_subtitle=self.default_subtitle_preference(playback, settings),
            mux_imports=tuple(
                self._mux_import_value(track)
                for track in (() if original_imports_only else playback.mux_imports)
            ),
            chapters_file=chapters_sidecar,
            subtitle_format="raw" if original_tracks else str(settings.get("sub_format", "srt")),
            auto_subtitle_fix=False if original_tracks else bool(settings.get("auto_subtitle_fix", True)),
            subtitle_only=output_types == {"subtitle"},
            audio_format=audio_format,
            audio_metadata_file=audio_sidecar,
            decode_audio_vivid=overrides.decode_audio_vivid and not original_tracks,
            audio_vivid_decoder=overrides.audio_vivid_decoder,
            audio_vivid_decoder_args=overrides.audio_vivid_decoder_args,
            hls_method=(
                drm.hls_method or ("AES_128" if drm.hls_key else None)
                if drm is not None
                else None
            ),
            hls_key=drm.hls_key if drm is not None else None,
            hls_iv=drm.hls_iv if drm is not None else None,
            hls_decryptor=drm.hls_decryptor if drm is not None else None,
            custom_range=overrides.custom_range,
            allow_hls_multi_ext_map=overrides.allow_hls_multi_ext_map,
            vgc=overrides.vgc,
            vgc_keep_opaque=overrides.vgc_keep_opaque,
            temp_dir=self.config.paths.temp,
            log_file=(
                (
                    self._debug_log_path.get()
                    or self.config.paths.logs / f"{playback.save_name}.log"
                )
                if debug
                else None
            ),
            write_meta_json=debug,
            keep_temp=debug or bool(settings.get("keep_temp", False)),
            keep_after_done=debug or not bool(settings.get("delete_temp_after_done", True)),
            keep_failed_intermediates=debug or bool(settings.get("keep_failed_intermediates", False)),
            no_color=self.frame is None,
            live=LivePolicy(
                enabled=playback.is_live,
                record_limit=live_record_limit,
                real_time_merge=live_real_time_merge if playback.is_live else None,
                keep_segments=live_keep_segments if playback.is_live else None,
                pipe_mux=live_pipe_mux if playback.is_live else None,
                perform_as_vod=live_perform_as_vod,
                dvr_from_start=live_dvr_from_start,
                dvr_start_at=live_dvr_start_at,
                dvr_end_at=live_dvr_end_at,
            ),
        )
        return DeliveryPlan(
            manifest=manifest,
            selected_track_ids=selected_track_ids,
            save_name=playback.save_name,
            output_dir=self.save_dir(
                settings,
                self._output_service_id(playback, service),
                title=playback.title,
            ),
            keys=tuple(playback.keys),
            service_context={
                **(dict(playback.drm.context) if playback.drm is not None else {}),
                "unidl_hybrid_dv_hdr10": self.hybrid_enabled(
                    settings, playback=playback, tracks=tracks
                ),
                "unidl_generate_dv_from_hdr10p": (
                    not playback.is_live
                    and not self.original_track_output(settings)
                    and bool(
                        settings.inherited("generate_dv_from_hdr10p", False)
                        if callable(getattr(settings, "inherited", None))
                        else settings.get("generate_dv_from_hdr10p", False)
                    )
                ),
                "unidl_normalize_vui": (
                    not playback.is_live
                    and not self.original_track_output(settings)
                    and bool(
                        settings.inherited("normalize_vui", False)
                        if callable(getattr(settings, "inherited", None))
                        else settings.get("normalize_vui", False)
                    )
                ),
            },
            policy=policy,
        )

    @staticmethod
    def default_audio_preference(playback: Playback, settings: Settings) -> str:
        return normalize_default_audio(playback.default_audio or settings.get("default_audio", "auto"))

    @staticmethod
    def default_subtitle_preference(playback: Playback, settings: Settings) -> str:
        return normalize_default_subtitle(
            playback.default_subtitle or settings.get("default_subtitle", "auto")
        )

    @staticmethod
    def _mux_import_value(track) -> str:
        """Serialize a prepared sidecar while retaining its subtitle metadata."""
        parts = [
            f"path={track.path}",
            f"lang={track.language}",
            f"name={track.name or track.language}",
        ]
        if getattr(track, "kind", "normal"):
            parts.append(f"kind={track.kind}")
        if getattr(track, "original", False):
            parts.append("original=true")
        if getattr(track, "default", None) is not None:
            parts.append(f"default={'true' if track.default else 'false'}")
        if getattr(track, "forced", None) is not None:
            parts.append(f"forced={'true' if track.forced else 'false'}")
        return ":".join(parts)

    @staticmethod
    def _annotate_subtitle_imports(playback: Playback, tracks: TrackSet, choice) -> None:
        """Transfer picker metadata to files staged by ``prepare_download``."""
        sidecars = [
            stream
            for stream in tracks.selected
            if stream.extra.get("service_sidecar") == "subtitle"
        ]
        if not sidecars or not playback.mux_imports:
            return
        remaining = list(sidecars)
        for imported in playback.mux_imports:
            language = str(imported.language or "").casefold()
            name = str(imported.name or "").casefold()
            match = next(
                (
                    stream
                    for stream in remaining
                    if str(stream.language or "").casefold() == language
                    and str(stream.name or "").casefold() == name
                ),
                None,
            )
            if match is None:
                match = next(
                    (
                        stream
                        for stream in remaining
                        if str(stream.language or "").casefold() == language
                    ),
                    None,
                )
            if match is None:
                continue
            remaining.remove(match)
            imported.kind = str(
                match.extra.get("subtitle_kind") or match.group_id or "normal"
            )
            imported.original = original_subtitle(match)
            imported.forced = "forced" in str(imported.kind).casefold()
            imported.default = match is getattr(choice, "stream", None)

    @staticmethod
    def _configured_mux_format(playback: Playback, settings: Settings) -> str:
        """A finite DVR download follows VOD settings, even if its source is live."""
        as_vod = playback.live_window is not None and playback.live_window.mode == "vod"
        as_vod = as_vod or any(
            arg in {"--live-perform-as-vod", "--live-dvr-as-vod"} for arg in playback.extra_args
        )
        if playback.is_live and not as_vod:
            raw = (
                settings.inherited("live_mux_format", "ts")
                if isinstance(settings, Settings)
                else settings.get("live_mux_format", "ts")
            )
            selected = str(raw or "ts").strip().lower()
            return selected if selected in {"ts", "mkv", "mp4"} else "ts"
        return str(settings.get("mux_format", "mkv") or "mkv")

    def default_subtitle_choice(self, playback: Playback, settings: Settings, tracks: TrackSet):
        """Preview the default subtitle among the final selected tracks."""
        if self.original_track_output(settings):
            return None
        if playback.audio_only or self.output_scope_types(
            settings,
            scope=playback.output_scope or None,
            output_types=playback.output_types or None,
        ) != {"video", "audio", "subtitle"}:
            return None
        choice = resolve_default_subtitle(
            tracks.selected,
            self.default_subtitle_preference(playback, settings),
        )
        if self._configured_mux_format(playback, settings).lower() in {"ts", "m2ts"}:
            return replace(choice, supported=False)
        return choice

    def default_audio_choice(self, playback: Playback, settings: Settings, tracks: TrackSet):
        """Preview the same final-selection preference used by native muxing."""
        if self.original_track_output(settings):
            return None
        if playback.audio_only or self.output_scope_types(
            settings, scope=playback.output_scope or None, output_types=playback.output_types or None,
        ) != {"video", "audio", "subtitle"}:
            return None
        choice = resolve_default_audio(tracks.selected, self.default_audio_preference(playback, settings))
        vvc_mp4 = not playback.is_live and any(
            stream.media_type == "video" and looks_like_h266(stream.codecs, stream.url, stream.name)
            for stream in tracks.selected
        )
        if self._configured_mux_format(playback, settings).lower() in {"ts", "m2ts"} and not vvc_mp4:
            return replace(choice, supported=False)
        return choice

    def download_options(self, playback: Playback, settings: Settings, *, service=None):
        """Legacy diagnostic options; production execution uses ``DeliveryPlan``."""
        drm = playback.drm
        debug = bool(settings.get("debug", False)) and _service_debug_logging_enabled(service)
        # The one place a proxy can be opted out of without giving it up entirely.
        # Off, UniDL goes direct - and it fetches the manifest again itself, so this
        # is for a slow proxy in front of an open CDN, not for a geofenced manifest.
        # Everything above stays on the proxy: the manifest this engine reads for DRM
        # init data, the playlists, and the service's licence request.
        proxy_downloads = bool(settings.get("proxy_downloads", True))
        download_proxy = playback.proxy if proxy_downloads else None
        direct_audio_no_probe = (
            playback.audio_only
            and playback.drm is None
            and playback.json_manifest is None
            and bool(playback.manifest_url)
            and Path(urlsplit(str(playback.manifest_url)).path).suffix.lower() in _DIRECT_AUDIO_EXTENSIONS
        )
        # Audio-only output is already a single final file after UniDL's
        # transcode/tagging pass. Passing the app-wide MKV default would make
        # UniDL mux that MP3 again and discard the audio-only output contract.
        output_types = self.output_scope_types(
            settings,
            scope=playback.output_scope or None,
            output_types=playback.output_types or None,
        )
        original_tracks = self.original_track_output(settings)
        separate_output = original_tracks or output_types != {"video", "audio", "subtitle"}
        mux_format = None if playback.audio_only or separate_output else self._configured_mux_format(playback, settings)
        muxer = str(settings.get("muxer", "auto") or "auto")
        if muxer not in {"auto", "ffmpeg", "mkvmerge", "mp4box", "none"}:
            muxer = "auto"
        subtitle_output = str(
            playback.subtitle_output
            or (
                settings.inherited("subtitle_output", "muxed")
                if hasattr(settings, "inherited")
                else settings.get("subtitle_output", "muxed")
            )
            or "muxed"
        )
        if subtitle_output not in {"muxed", "external", "none"}:
            subtitle_output = "muxed"
        downloader = str(settings.get("segment_downloader", "python") or "python")
        if downloader not in {"python", "aria2c", "auto"}:
            downloader = "python"
        decrypter = str(settings.get("decrypter", "python") or "python")
        if decrypter not in {"python", "rust", "auto", "internal"}:
            decrypter = "python"
        options = api.DownloadOptions(
            verify_keys=bool(settings.get("verify_content_keys", False)),
            input=self.playback_input(playback),
            headers=dict(playback.headers),
            proxy=download_proxy,
            use_system_proxy=proxy_downloads,
            base_url=playback.manifest_base_url,
            save_name=playback.save_name,
            save_dir=str(
                self.save_dir(
                    settings,
                    self._output_service_id(playback, service),
                    title=playback.title,
                )
            ),
            keys=list(playback.keys),
            service_context={
                **(dict(drm.context) if drm is not None else {}),
                "unidl_hybrid_dv_hdr10": self.hybrid_enabled(
                    settings, playback=playback
                ),
            },
            workers=int(settings.get("workers", 16) or 16),
            retries=max(0, int(settings.get("retries", 5))),
            concurrent_tracks=bool(settings.get("concurrent_tracks", True)),
            max_speed=str(settings.get("max_speed", "") or "").strip() or None,
            # A direct MP3 with an attached picture is reported as video by
            # ffprobe. The service already declared this source audio-only, so
            # exported commands must keep the extension/content-type path too.
            no_probe=direct_audio_no_probe,
            mux_format=mux_format,
            muxer=muxer,
            subtitle_output=subtitle_output,
            default_audio=self.default_audio_preference(playback, settings),
            default_subtitle=self.default_subtitle_preference(playback, settings),
            sub_format="raw" if original_tracks else str(settings.get("sub_format", "srt")),
            sub_only=output_types == {"subtitle"},
            auto_subtitle_fix=False if original_tracks else bool(settings.get("auto_subtitle_fix", True)),
            http_request_timeout=max(1, int(settings.get("http_timeout", 30) or 30)),
            check_segments_count=bool(settings.get("check_segments_count", True)),
            no_resume=not bool(settings.get("resume_parts", True)),
            downloader=downloader,
            decrypter=decrypter,
            mux=False if separate_output or playback.audio_only else None,
            tmp_dir=str(self.config.paths.temp),
            is_live=playback.is_live,
            extra_args=list(playback.extra_args),
            # UniDL turns its own progress rendering off when stdout is not a
            # tty, and in-process it never is. Asked to render anyway, it draws the
            # display it draws on a terminal - which is the point: a download
            # should look the same here as it does on its own. Only when there is
            # somewhere to paint it; a headless run wants the plain lines.
            no_color=self.frame is None,
            drop_video=normalize_drop_video_pattern(settings.get("drop_video", "")),
            # debug mode keeps the evidence around instead of cleaning up
            write_meta_json=debug,
            keep_temp=debug or bool(settings.get("keep_temp", False)),
            no_del_after_done=debug or not bool(settings.get("delete_temp_after_done", True)),
            keep_failed_intermediates=debug or bool(settings.get("keep_failed_intermediates", False)),
            log_file_path=(
                str(
                    self._debug_log_path.get()
                    or self.config.paths.logs / f"{playback.save_name}.log"
                )
                if debug
                else None
            ),
        )
        if drm is not None:
            options.custom_hls_key = drm.hls_key
            options.custom_hls_iv = drm.hls_iv
            options.custom_hls_method = drm.hls_method or ("AES_128" if drm.hls_key else None)
            options.hls_decryptor = drm.hls_decryptor
        options.mux_imports = [
            self._mux_import_value(track)
            for track in playback.mux_imports
        ]
        chapters_sidecar = (
            self.write_chapters_sidecar(playback)
            if mux_format not in {"ts", "m2ts"} and self.embed_chapters(settings)
            else None
        )
        if chapters_sidecar is not None:
            options.chapters_file = str(chapters_sidecar)
        selected_output_types = self.output_scope_types(
            settings,
            scope=playback.output_scope or None,
            output_types=playback.output_types or None,
        )
        audio_format = (
            self.audio_format_for(playback, settings)
            if playback.audio_only or "audio" in selected_output_types
            else None
        )
        if audio_format:
            options.audio_format = audio_format
            sidecar = self.write_audio_sidecar(
                playback,
                include_lyrics=self.embed_lyrics(settings),
            )
            if sidecar is not None:
                options.audio_metadata_file = str(sidecar)

        if playback.is_live:
            options.live_real_time_merge = bool(settings.get("live_real_time_merge", True))
            options.live_keep_segments = bool(settings.get("live_keep_segments", False))
            # UniDL rejects --audio-format together with --live-pipe-mux, and
            # piping is pointless for a single audio track anyway
            options.live_pipe_mux = (
                bool(settings.get("live_pipe_mux", True))
                and not separate_output
                and not playback.audio_only
                and not audio_format
                and _live_pipe_mux_supported()
            )
            window = playback.live_window
            if window is not None and window.mode == "vod":
                # the window as it stands: this finishes on its own, so a recording
                # limit would only cut it short
                options.live_perform_as_vod = True
            elif window is not None and window.mode == "start":
                options.live_dvr_from_start = True
            elif window is not None and window.mode == "offset" and window.start_at:
                options.live_dvr_start_at = window.start_at
                if window.end_at:
                    options.live_dvr_end_at = window.end_at
            if window is None or window.records_forward:
                # A live stream has no end. Without this the recording runs until
                # something stops it, which on an unattended run is the disk.
                limit = normalize_live_record_limit(
                    playback.live_record_limit
                    or settings.get("live_record_limit", "")
                    or ""
                )
                if limit:
                    options.live_record_limit = limit
        return options

    #: Below this, a live manifest is only holding the segments a player needs to
    #: start - a few seconds of buffer, not something to choose a position in. BBC
    #: radio publishes 32 seconds; a broadcaster's replay window is measured in
    #: hours. Two minutes is well clear of the first and well under the second.
    LIVE_WINDOW_FLOOR = 120.0

    def live_window_seconds(self, tracks: TrackSet) -> float:
        """How far back a parsed ladder says it can be rewound, in seconds.

        The length of a live playlist *is* the replay window - what the server is
        still publishing. 0 means either that there is nothing behind the live edge
        or that this parse did not look; :meth:`measure_live_window` is the one that
        makes sure.
        """
        spans = [
            float(stream.duration or 0.0)
            for stream in tracks.streams
            if getattr(stream, "is_live", False)
        ]
        return max(spans) if spans else 0.0

    def measure_live_window(
        self,
        playback: Playback,
        settings: Settings,
        tracks: TrackSet | None = None,
    ) -> float:
        """Find out how much replay this live stream is offering.

        This needs its own parse, with details on. The normal one stops at the
        master playlist - everything the track picker needs is described there - and
        without the child playlists nothing knows how long the live window is, or
        even that the stream is live: ``is_live`` comes back False and ``duration``
        empty. Measuring costs one request per rendition, so it is done only when
        the answer is about to be used, and the ladder already in hand is trusted
        when it happens to know.
        """
        if tracks is not None:
            known = self.live_window_seconds(tracks)
            if known:
                return known
        try:
            manifest = self._parse_manifest(
                self.parse_request(playback, settings, details=True)
            )
            streams = self.downloader.streams(manifest)
        except Exception as exc:  # noqa: BLE001 - no window is a fine answer here
            self.log(f"could not measure the replay window: {exc}")
            return 0.0
        return self.live_window_seconds(TrackSet(streams=streams))

    def has_replay_window(self, tracks: TrackSet) -> bool:
        return self.live_window_seconds(tracks) >= self.LIVE_WINDOW_FLOOR

    def command_for(
        self,
        playback: Playback,
        settings: Settings,
        tracks: TrackSet | None = None,
        *,
        service=None,
    ) -> str:
        if tracks and tracks.selected:
            plan = self.delivery_plan(playback, settings, tracks, service=service)
            return self.downloader.command_line(plan)
        return api.command_line(self.download_options(playback, settings, service=service))

    def prepare_download_sidecars(
        self, playback: Playback, settings: Settings, service, log,
        tracks: TrackSet | None = None, *, cancel=None, pause=None,
    ) -> None:
        """Observe service preparation; original mode keeps native source delivery."""
        playback._download_sidecar_progress = ((), ())
        selected = [
            stream for stream in tracks.selected
            if stream.extra.get("service_sidecar") == "subtitle"
        ] if tracks is not None else []
        if not self.original_track_output(settings) and selected:
            self._prepare_sidecars_with_progress(playback, settings, tracks, service, log, selected, cancel, pause)
            return
        if not self.original_track_output(settings):
            service.prepare_download(playback, log)
            return
        # The service hook may still need to prepare non-subtitle assets. Hide
        # only the handled references for that call, then restore picker/export
        # metadata even when the service fails.
        original_references = playback.subtitle_references
        playback.subtitle_references = [replace(reference, selected=False) for reference in original_references]
        try:
            service.prepare_download(playback, log)
        finally:
            playback.subtitle_references = original_references

    def _prepare_sidecars_with_progress(self, playback, settings, tracks, service, log, selected, cancel, pause):
        """Observe prepared files, without replacing a service's subtitle transport."""
        parsed = self.downloader.adopt(self.parse_request(playback, settings), tracks.selected)
        selected_ids = {id(stream) for stream in selected}
        descriptors = [
            replace(track, track_id=f"sidecar-{track.track_id}", manifest_type="service", is_live=False)
            if id(stream) in selected_ids else track
            for track, stream in zip(parsed.tracks, tracks.selected, strict=True)
        ]
        rows = [(stream, track) for stream, track in zip(tracks.selected, descriptors, strict=True) if id(stream) in selected_ids]
        updates = {
            track.track_id: TrackProgressEvent(track_id=track.track_id, total_segments=1, status="Downloading")
            for _stream, track in rows
        }
        screen = _StructuredProgressScreen(
            self.frame, lambda: self.frame_columns, descriptors,
        ) if self.frame is not None else None
        started = time.monotonic()
        lock = threading.RLock()
        cancellation = CancellationToken(cancel.is_set if cancel is not None else None)
        pausing = PauseToken(pause.is_set if pause is not None else None)

        def checkpoint():
            cancellation.raise_if_cancelled()
            pausing.wait(lambda: cancellation.cancelled)

        def publish(track, update):
            updates[track.track_id] = update
            playback._download_sidecar_progress = (
                tuple(track for _stream, track in rows), tuple(updates.values()),
            )
            if screen is not None:
                screen.update(update)

        def reconcile():
            remaining = list(rows)
            for imported in playback.mux_imports:
                path = Path(imported.path).expanduser()
                if path.suffix.casefold() not in {".srt", ".vtt", ".webvtt", ".ttml", ".dfxp", ".xml", ".ass", ".ssa", ".sup", ".sub", ".idx"}:
                    continue
                language = str(imported.language or "und").casefold()
                candidates = [(stream, track) for stream, track in remaining
                              if str(stream.language or "und").casefold() == language]
                if not candidates:
                    continue
                def rank(candidate, imported=imported):
                    stream, _track = candidate
                    kind = str(stream.extra.get("subtitle_kind") or stream.group_id or "normal").casefold()
                    same_name = bool(imported.name) and str(imported.name).casefold() == str(stream.name or "").casefold()
                    imported_kind = "forced" if imported.forced else str(imported.kind or "normal").casefold()
                    same_kind = imported_kind == kind
                    return (same_name, same_kind)
                stream, track = max(candidates, key=rank)
                remaining.remove((stream, track))
                try:
                    size = path.stat().st_size if path.is_file() else None
                except OSError:
                    size = None
                if size is None or size <= 0:
                    continue
                if updates[track.track_id].done:
                    continue
                publish(track, TrackProgressEvent(
                    track_id=track.track_id, completed_segments=1, total_segments=1,
                    downloaded_bytes=size, total_bytes=size,
                    elapsed_seconds=time.monotonic() - started, status="Downloaded", done=True,
                ))

        def progress(reference, received, total=None):
            checkpoint()
            with lock:
                matched = next((
                    track for stream, track in rows
                    if (stream.extra.get("subtitle_reference_url") or stream.url) == reference.url
                    and (stream.language or "und") == (reference.language or "und")
                    and (stream.extra.get("subtitle_kind") or stream.group_id or "normal") == (reference.kind or "normal")
                ), None)
                if matched is None:
                    return
                if updates[matched.track_id].done:
                    return
                elapsed = max(0.0, time.monotonic() - started)
                received = max(0, int(received))
                total = int(total) if total is not None and int(total) > 0 else None
                publish(matched, TrackProgressEvent(
                    track_id=matched.track_id, total_segments=1, downloaded_bytes=received,
                    total_bytes=total, elapsed_seconds=elapsed,
                    speed_bytes_per_second=received / elapsed if elapsed else None,
                    status="Downloading",
                ))

        def observed_log(*args, **kwargs):
            checkpoint()
            with lock:
                reconcile()
            log(*args, **kwargs)

        for _stream, track in rows:
            publish(track, updates[track.track_id])
        try:
            checkpoint()
            prepare = getattr(service, "prepare_download_with_progress", None)
            if callable(prepare):
                prepare(playback, observed_log, progress)
            else:
                service.prepare_download(playback, observed_log)
            checkpoint()
        finally:
            with lock:
                reconcile()
                for _stream, track in rows:
                    if not updates[track.track_id].done:
                        publish(track, replace(
                            updates[track.track_id],
                            status="Stopped" if cancellation.cancelled else "Failed",
                        ))

    @staticmethod
    def sync_sidecar_selection(playback: Playback, tracks: TrackSet) -> None:
        """Copy picker choices for service-owned subtitle rows to their refs."""
        selected = {
            str(stream.extra.get("subtitle_reference_url") or "")
            for stream in tracks.selected
            if stream.extra.get("service_sidecar") == "subtitle"
        }
        if not selected and not any(
            stream.extra.get("service_sidecar") == "subtitle"
            for stream in tracks.sidecars
        ):
            return
        playback.subtitle_references = [
            replace(reference, selected=reference.url in selected)
            for reference in playback.subtitle_references
        ]

    def export_command(
        self,
        playback: Playback,
        settings: Settings,
        tracks: TrackSet | None = None,
        *,
        service_id: str = "",
        service=None,
    ) -> Path:
        """Write the command to disk, mirroring the old ``download_commands/`` habit."""
        from datetime import datetime

        command = self.command_for(playback, settings, tracks, service=service)
        service = _folder_name(service_id or playback.title.service or "unknown")
        directory = self.config.paths.commands / service
        private_directory(directory)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        path = directory / f"{playback.save_name}_{stamp}.txt"

        # A saved command is intended to be executable as a shell script. Keep
        # the useful resolution record below it, but make every annotation a
        # comment instead of leaving shell-invalid display text after command 1.
        lines = [command, ""]

        def note(value: str = "") -> None:
            lines.append(f"# {value}" if value else "#")

        output_types = self.output_scope_types(
            settings,
            scope=playback.output_scope or None,
            output_types=playback.output_types or None,
        )
        note(
            "selection: "
            f"output_scope={playback.output_scope or settings.get('output_scope', 'package') or 'package'} "
            f"output_types={','.join(sorted(output_types))} "
            f"video_selection={playback.video_selection or settings.get('video_selection', 'best') or 'best'} "
            f"audio_selection={playback.audio_selection or settings.get('audio_selection', 'best') or 'best'} "
            f"default_audio={self.default_audio_preference(playback, settings)} "
            f"default_subtitle={self.default_subtitle_preference(playback, settings)} "
            f"subtitle_selection={playback.subtitle_selection or settings.get('subtitle_selection', 'all') or 'all'}"
        )
        note()
        printed_keys = inspectable_key_rows(playback)
        if printed_keys:
            note("keys:")
            lines += [f"#   {value}" for _label, value in printed_keys]
            note()
        if tracks:
            note(f"tracks: {tracks.summary()}")
            lines += [
                f"#   [{'x' if s in tracks.selected else ' '}] {s.format_line()}"
                for s in tracks.selectable_streams
            ]
        if playback.subtitle_references:
            note()
            note("all available subtitle URLs:")
            current_kind = ""
            for subtitle in playback.subtitle_references:
                kind = subtitle.kind or "normal"
                if kind != current_kind:
                    current_kind = kind
                    note(f"  [{kind.upper()}]")
                flags = [value for value, enabled in (("Original", subtitle.original), ("Selected", subtitle.selected)) if enabled]
                suffix = f" ({', '.join(flags)})" if flags else ""
                label = subtitle.language or "und"
                if subtitle.name and subtitle.name.casefold() != label.casefold():
                    label += f" · {subtitle.name}"
                note(f"  {label}{suffix}: {subtitle.url}")
        if playback.chapters:
            note()
            note("chapters:")
            for index, chapter in enumerate(playback.chapters, start=1):
                span = chapter_timestamp(chapter.start_ms)
                if chapter.end_ms is not None:
                    span += f"-{chapter_timestamp(chapter.end_ms)}"
                kind = f" [{chapter.kind}]" if chapter.kind else ""
                note(f"  {index:02d} {span}{kind} {chapter.title}")
        atomic_write_text(path, "\n".join(lines) + "\n")
        return path

    def export_document(
        self,
        playback: Playback,
        tracks: TrackSet | None = None,
        *,
        settings: Settings | None = None,
        service_id: str = "",
        service_name: str = "",
        service_tag: str = "",
        path: Path | None = None,
        export_manifest_type: str = exports.MASTER_MANIFEST,
        batch: bool = False,
    ) -> Path:
        """Write, or extend, the portable export for this run. Returns its path.

        One file per run, like the command card is one card per run: a season
        picked at once is one thing that was resolved, and ten files holding one
        episode each is ten things to keep together by hand. ``path`` is what the
        caller was given last time, and passing it back is how the second title
        lands in the same file.

        The file is rewritten whole rather than appended to, because it is a JSON
        document and a half-written one is not readable at all.

        Declared batches use a series-level filename from their first entry.
        An automatically named single export is promoted when a second title
        arrives. Explicit custom paths and each entry's save name stay intact.
        """
        from datetime import datetime

        service = _folder_name(service_id or playback.title.service or "unknown")
        manifest_type = exports.normalize_manifest_type(export_manifest_type)
        directory = self.config.paths.exports / service

        def export_entry() -> exports.Entry:
            media_manifest = None
            if manifest_type == exports.MEDIA_MANIFEST:
                if playback.is_live:
                    self.log(
                        "media-manifest export is unavailable for live playback; "
                        "saved the refreshable original manifest instead"
                    )
                elif tracks is None or tracks.manifest is None:
                    raise CdmError(
                        "all-media export needs the parsed manifest inventory"
                    )
                else:
                    media_manifest = self.downloader.export_media_manifest(
                        tracks.manifest
                    )
            return exports.entry_for(
                playback,
                tracks,
                media_manifest=media_manifest,
                selection=(
                    {
                        "output_scope": str((settings or {}).get("output_scope", "package") or "package"),
                        "output_types": sorted(self.output_scope_types(settings)) if settings is not None else ["video", "audio", "subtitle"],
                        "video_selection": str((settings or {}).get("video_selection", "best") or "best"),
                        "audio_selection": str((settings or {}).get("audio_selection", "best") or "best"),
                        "default_audio": self.default_audio_preference(playback, settings or {}),
                        "default_subtitle": self.default_subtitle_preference(playback, settings or {}),
                        "subtitle_output": str(
                            playback.subtitle_output
                            or (
                                settings.inherited("subtitle_output", "muxed")
                                if hasattr(settings, "inherited")
                                else (settings or {}).get("subtitle_output", "muxed")
                            )
                            or "muxed"
                        ),
                        "subtitle_selection": str((settings or {}).get("subtitle_selection", "all") or "all"),
                    }
                    if settings is not None
                    else {
                        key: value
                        for key, value in (
                            ("default_audio", playback.default_audio),
                            ("default_subtitle", playback.default_subtitle),
                            ("subtitle_output", playback.subtitle_output),
                        )
                        if value
                    }
                ),
            )

        def new_document() -> exports.Document:
            from .. import __version__

            return exports.Document(
                service=service,
                service_name=service_name or service,
                service_tag=service_tag,
                app=f"unidl {__version__}",
            )

        def write_new(
            document: exports.Document, *, when: datetime | None = None, as_batch: bool = False,
        ) -> Path:
            candidate = directory / exports.file_name(document, when, batch=batch or as_batch)
            counter = 1
            while True:
                target = candidate if counter == 1 else candidate.with_name(f"{candidate.stem}_{counter}.json")
                with locked_path(target):
                    if not target.exists():
                        return exports.write(target, document)
                counter += 1

        if path is not None:
            target = Path(path)
            with locked_path(target):
                document = None
                if target.is_file():
                    try:
                        document = exports.read(target)
                    except exports.ExportError as exc:
                        # A file this build cannot read must not be silently replaced - it
                        # may be somebody's only copy of a licence already spent.
                        raise CdmError(
                            f"the export file for this run cannot be read: {exc}"
                        ) from exc
                document = document or new_document()
                # Recognize only names produced by this exporter in its managed
                # directory. Never rename a caller's custom output path.
                generated_when = None
                generated_batch = False
                stamp = re.search(r"_(\d{8}_\d{6})(?:_\d+)?\.json$", target.name)
                if stamp is not None and target.parent.resolve() == directory.resolve():
                    try:
                        when = datetime.strptime(stamp.group(1), "%Y%m%d_%H%M%S")
                    except ValueError:
                        pass
                    else:
                        for was_batch in (False, True):
                            previous = exports.file_name(document, when, batch=was_batch)
                            pattern = re.escape(Path(previous).stem) + r"(?:_\d+)?\.json"
                            if re.fullmatch(pattern, target.name):
                                generated_when = when
                                generated_batch = was_batch
                document.add(export_entry())
                if generated_when is not None:
                    wanted = exports.file_name(document, generated_when, batch=batch or generated_batch)
                    if not re.fullmatch(re.escape(Path(wanted).stem) + r"(?:_\d+)?\.json", target.name):
                        # Commit the complete new document before removing the
                        # old file. A write/size-limit failure leaves it intact.
                        written = write_new(document, when=generated_when, as_batch=generated_batch)
                        try:
                            target.unlink()
                        except OSError as exc:
                            self.log(f"Could not remove the previous export copy: {exc}")
                        exports.forget(target)
                        return written
                return exports.write(target, document)

        document = new_document()
        document.add(export_entry())
        return write_new(document)

    def run(
        self,
        playback: Playback,
        settings: Settings,
        tracks: TrackSet | None = None,
        cancel: threading.Event | None = None,
        pause: threading.Event | None = None,
        *,
        service=None,
        stop_recording: threading.Event | None = None,
        source: str | None = None,
    ) -> DownloadResult:
        """Execute the native download through structured host callbacks.

        ``cancel`` is passed as an execution hook. Native download and
        live-refresh loops check it independently of terminal rendering, and
        ordinary messages no longer require process-wide stdout/stderr capture.
        ``pause`` holds workers between segments without ending the job; the
        same run continues when it is cleared.
        ``stop_recording`` ends only live capture, allowing its normal mux and
        output commit to finish. It never stops VOD or shuts down the runtime.
        """
        run_started_at = time.monotonic()
        effective_source = source or str(getattr(self, "_transfer_source", "manual") or "manual")
        output_service = self._output_service_id(playback, service)
        where = self.save_dir(settings, output_service, title=playback.title)
        from .disk_guard import DEFAULT_DISK_WARN_GB, inspect_disk_space

        read_warn = getattr(settings, "inherited", settings.get)
        try:
            warn_gb = float(read_warn("disk_warn_gb", DEFAULT_DISK_WARN_GB) or 0)
        except (TypeError, ValueError):
            warn_gb = DEFAULT_DISK_WARN_GB
        if 0 < warn_gb < float("inf"):
            disk_status = inspect_disk_space(where, warn_gb=warn_gb)
            if disk_status is not None and disk_status.low:
                self.log(f"low disk space warning: {disk_status.summary()} on {disk_status.path}")
        self.verify_selected_keys(playback, tracks, settings, service=service, cancel=cancel)
        command = self.command_for(playback, settings, tracks, service=service)
        debug_recorder = None
        debug_context = None
        debug_path = (
            self.config.paths.logs
            / f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', playback.save_name)[:100]}_"
            f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.log"
            if bool(settings.get("debug", False)) and _service_debug_logging_enabled(service)
            else None
        )
        debug_token = None
        task_token = None
        if debug_path is not None:
            # Create the file before network/DRM work starts.  This makes a
            # failed manifest or licence preparation diagnosable too, rather
            # than only successful downloads producing a log.
            debug_token = self._debug_log_path.set(debug_path)
            task_id = debug_path.stem.rsplit("_", 1)[-1]
            task_token = self._debug_task_id.set(task_id)
            debug_recorder = DebugRecorder(debug_path, session_id=task_id)
            debug_context = activate(debug_recorder)
            debug_context.__enter__()
            try:
                self._debug_log_start(debug_path, playback)
            except OSError:
                # A read-only diagnostics directory must not prevent a download.
                pass
            # Make the active diagnostics destination visible in the TUI.  The
            # actual file still contains the lower-level downloader output and
            # sensitive request details; this line is only a pointer.
            self.log(f"debug log: {debug_path}")
        where.mkdir(parents=True, exist_ok=True)

        if cancel is not None and cancel.is_set():
            # asked to stop before it even started, which happens to the rest of
            # a batch when one is cancelled
            if debug_path is not None and debug_token is not None:
                try:
                    self._debug_log_end(debug_path, DownloadResult(CANCELLED_EXIT, where, command))
                except OSError:
                    pass
                self._debug_log_path.reset(debug_token)
                if task_token is not None:
                    self._debug_task_id.reset(task_token)
                if debug_context is not None:
                    debug_context.__exit__(None, None, None)
                if debug_recorder is not None:
                    debug_recorder.close()
            return DownloadResult(CANCELLED_EXIT, where, command)

        progress_screen: _StructuredProgressScreen | None = None
        try:
            if tracks is None:
                tracks = self.load_tracks(playback, settings, service=service)
            plan = self.delivery_plan(playback, settings, tracks, service=service)
            command = self.downloader.command_line(plan)
            sidecar_tracks, sidecar_updates = getattr(playback, "_download_sidecar_progress", ((), ()))
            progress_screen = (
                _StructuredProgressScreen(
                    self.frame,
                    lambda: self.frame_columns,
                    (*plan.manifest.select(plan.selected_track_ids), *sidecar_tracks),
                    initial_updates=sidecar_updates,
                )
                if self.frame is not None
                else None
            )
            if playback.is_live:
                renewal_declared = getattr(service, "LIVE_REAUTHORIZATION", False) is True
                opt_in = renewal_declared and not playback.from_export and not plan.policy.live.perform_as_vod
                renewal_lock = threading.Lock()

                def reauthorize(request: CoreLiveKeyRequest | LiveSourceExpired):
                    # A pipe writer can discover a KID while the recorder is
                    # renewing the source. Do not renew the same session twice.
                    with renewal_lock:
                        network_checkpoint()
                        renew = getattr(service, "reauthorize_playback", None) or service.reauthorize_live
                        renewed = renew(playback, request, self.log)
                        network_checkpoint()
                        return renewed

                if opt_in:
                    provider = self.live_key_provider(playback, service, settings, reauthorize=reauthorize)
                elif renewal_declared:
                    provider = self.live_key_provider(playback, service, settings, allow_reauthorization=False)
                else:
                    provider = self.live_key_provider(playback, service, settings)

                def supply_live_key(request: CoreLiveKeyRequest) -> str:
                    return provider(
                        request.kid,
                        request.track or object(),
                        request.segment,
                        request.reason,
                        **({"request": request} if opt_in else {}),
                    )

                def renew_live_source(request: LiveSourceExpired) -> LiveSourceRenewal | None:
                    renewed = reauthorize(request)
                    return renewed if isinstance(renewed, LiveSourceRenewal) else None
            else:
                opt_in = False

                def supply_live_key(_request: CoreLiveKeyRequest) -> None:
                    return None

            vod_opt_in = (
                getattr(service, "VOD_REAUTHORIZATION", False) is True
                and not playback.is_live and not playback.from_export
                and not plan.policy.live.enabled and not plan.policy.live.perform_as_vod
            )
            vod_asset_id = str(playback.vod_asset_id or "").strip()
            if vod_opt_in and not vod_asset_id:
                self.log("VOD source renewal is unavailable: service did not identify the active asset edition.")

            def renew_vod_source(request: VodSourceExpired) -> PlaybackSourceRenewal | None:
                network_checkpoint()
                renewed = service.reauthorize_playback(playback, request, self.log)
                network_checkpoint()
                return renewed if isinstance(renewed, PlaybackSourceRenewal) else None

            def publish_event(event) -> None:
                if isinstance(event, TrackProgressEvent):
                    if progress_screen is not None:
                        progress_screen.update(event)
                    return
                if isinstance(event, MessageEvent):
                    clean = _plain_terminal_text(event.message)
                    lines = clean.splitlines() or [""]
                    if event.transient and progress_screen is not None:
                        # Keep post-processing state under the transfer rows.
                        # Alternating two differently-sized frames was visible
                        # as a flash whenever another progress event arrived.
                        progress_screen.status(lines)
                        return
                    for line in lines:
                        # Downloader callbacks may run on its worker threads;
                        # ContextVar state is intentionally not inherited by
                        # those threads.  Persist the callback explicitly so
                        # their detailed messages are not lost from debug logs.
                        if debug_path is not None and self._debug_log_path.get() is None:
                            self._append_debug_line(debug_path, line)
                        self.log(line)
                    return
                if isinstance(event, (StageEvent, ArtifactEvent)):
                    return

            delivery_hooks = DeliveryHooks(
                cancellation=CancellationToken(
                    cancel.is_set if cancel is not None else None
                ),
                pause=PauseToken(pause.is_set if pause is not None else None),
                emit=publish_event,
                request_live_key=supply_live_key,
                renew_live_source=renew_live_source if opt_in else None,
                vod_asset_id=vod_asset_id if vod_opt_in else "",
                vod_service_id=playback.title.service if vod_opt_in else "",
                vod_drm_system=str(playback.drm.system or "") if vod_opt_in and playback.drm else "",
                renew_vod_source=renew_vod_source if vod_opt_in and vod_asset_id else None,
                display_width=lambda: self.frame_columns,
                stop_recording_requested=(
                    stop_recording.is_set if stop_recording is not None else None
                ),
            )
            delivery = self.downloader.run(plan, delivery_hooks)
            if delivery.status is DeliveryStatus.SUCCEEDED:
                exit_code = 0
            elif delivery.status is DeliveryStatus.CANCELLED:
                self.log("cancelled")
                exit_code = CANCELLED_EXIT
            else:
                exit_code = delivery.exit_code or 1
                if delivery.failure is not None:
                    self.log(f"error: {delivery.failure.message}")
            artifacts = tuple(artifact.path for artifact in delivery.artifacts)
            failure = delivery.failure.message if delivery.failure is not None else ""
        except KeyboardInterrupt:
            self.log("cancelled")
            exit_code = CANCELLED_EXIT
            artifacts = ()
            failure = "cancelled"
        except Exception as exc:
            self.log(f"error: {exc}")
            exit_code = 1
            artifacts = ()
            failure = str(exc)
        finally:
            if progress_screen is not None:
                progress_screen.finish()
            if debug_recorder is not None:
                debug_recorder.record_event(
                    "delivery.complete" if exit_code == 0 else ("delivery.cancelled" if exit_code == CANCELLED_EXIT else "delivery.failed"),
                    stage="finish",
                    save_name=playback.save_name,
                    exit_code=exit_code,
                    artifacts=[str(p) for p in artifacts],
                    failure=failure,
                )
            if debug_path is not None:
                result_status = DownloadResult(
                    exit_code=exit_code,
                    output_dir=where,
                    command=command,
                    failure=failure,
                )
                try:
                    self._debug_log_end(debug_path, result_status)
                    private_file(debug_path)
                except OSError:
                    pass
                if debug_token is not None:
                    self._debug_log_path.reset(debug_token)
                if task_token is not None:
                    self._debug_task_id.reset(task_token)
                if debug_context is not None:
                    debug_context.__exit__(None, None, None)
                if debug_recorder is not None:
                    debug_recorder.close()
        download_result = DownloadResult(
            exit_code=exit_code,
            output_dir=where,
            command=command,
            artifacts=artifacts,
            failure=failure,
        )
        run_elapsed = max(0.0, time.monotonic() - run_started_at)
        try:
            from .transfer_history import (
                TransferHistoryStore,
                TransferRecord,
                artifacts_size_bytes,
                summarize_tracks,
                transfer_history_path,
            )

            rec_status = "done" if download_result.ok else ("cancelled" if download_result.cancelled else "failed")
            svc_id = output_service
            svc_name = str(getattr(service, "NAME", "") or svc_id)
            TransferHistoryStore(transfer_history_path(self.config.paths.home)).add_record(
                TransferRecord(
                    source=effective_source,
                    service_id=svc_id,
                    service_name=svc_name,
                    title=str(getattr(playback.title, "name", "") or playback.save_name),
                    save_name=str(playback.save_name or ""),
                    status=rec_status,
                    output_dir=str(where) if where is not None else "",
                    artifacts=[str(p) for p in (artifacts or ())],
                    size_bytes=artifacts_size_bytes(artifacts or ()),
                    elapsed_seconds=run_elapsed,
                    quality_summary=summarize_tracks(tracks),
                    error=failure or "",
                )
            )
        except Exception:
            pass
        scoped_read = getattr(settings, "inherited", None)
        if download_result.ok:
            want_nfo = bool(
                scoped_read("write_media_nfo", False)
                if callable(scoped_read)
                else settings.get("write_media_nfo", False)
            )
            if want_nfo:
                try:
                    from .nfo import write_media_nfo

                    for nfo_path in write_media_nfo(
                        playback,
                        artifacts or (),
                        tracks=tracks,
                        output_dir=where,
                        episode_folder_template=str(settings.get("episode_folder_template") or ""),
                        log=self.log,
                    ):
                        self.log(f"nfo -> {nfo_path}")
                except Exception as exc:
                    self.log(f"nfo export warning: {exc}")
            want_art = bool(
                scoped_read("save_media_artwork", False)
                if callable(scoped_read)
                else settings.get("save_media_artwork", False)
            )
            if want_art:
                try:
                    from .nfo import save_media_artwork

                    for art_path in save_media_artwork(
                        playback,
                        artifacts or (),
                        cache_dir=self.config.paths.cache,
                        output_dir=where,
                        proxy=playback.proxy if settings.get("proxy_downloads", True) else None,
                        episode_folder_template=str(settings.get("episode_folder_template") or ""),
                        log=self.log,
                    ):
                        self.log(f"artwork -> {art_path}")
                except Exception as exc:
                    self.log(f"artwork export warning: {exc}")
        hook_cmd = str(
            (scoped_read("post_download_hook", "") if callable(scoped_read) else settings.get("post_download_hook", ""))
            or ""
        ).strip()
        if hook_cmd:
            run_on_failure = bool(
                scoped_read("post_download_hook_on_failure", False)
                if callable(scoped_read)
                else settings.get("post_download_hook_on_failure", False)
            )
            should_run_hook = download_result.ok or (run_on_failure and not download_result.cancelled)
            if should_run_hook:
                try:
                    from .hooks import build_hook_metadata, run_post_download_hook
                    from .naming import quality_of
                    from .transfer_history import selected_streams

                    hook_meta = build_hook_metadata(
                        status="ok" if download_result.ok else "failed",
                        exit_code=exit_code,
                        service=output_service,
                        title=playback.title,
                        save_name=playback.save_name,
                        output_dir=where,
                        artifacts=artifacts,
                        quality=quality_of(selected_streams(tracks)),
                        failure=failure,
                    )
                    run_post_download_hook(hook_cmd, hook_meta, log=self.log)
                except Exception as exc:
                    self.log(f"post-download hook warning: {redact(str(exc))}")
        if effective_source != "scheduled" and not download_result.cancelled:
            try:
                from .notifications import NotificationEvent, send_notification
                from .transfer_history import artifacts_size_bytes, format_size_bytes, summarize_tracks

                ev_kind = "done" if download_result.ok else "failed"
                svc_label = str(getattr(service, "NAME", "") or getattr(playback.title, "service", "") or "")
                size_str = format_size_bytes(artifacts_size_bytes(artifacts or ()))
                qual_str = summarize_tracks(tracks)
                details = {"Service": svc_label}
                if qual_str:
                    details["Quality"] = qual_str
                if size_str:
                    details["Size"] = size_str
                safe_failure = redact(failure) if failure else "Download failed."
                send_notification(
                    settings,
                    NotificationEvent(
                        kind=ev_kind,
                        title=(
                            f"Download complete: {playback.save_name}"
                            if download_result.ok
                            else f"Download failed: {playback.save_name}"
                        ),
                        message=str(where) if download_result.ok else safe_failure,
                        service=str(getattr(playback.title, "service", "") or ""),
                        status=ev_kind,
                        details=details,
                    ),
                    async_dispatch=True,
                )
            except Exception:
                pass
        return download_result

def _hls_variants(text: str, base_url: str, *, append_query: bool = False) -> list[str]:
    """The variant playlist URLs a master lists, in the order it lists them."""
    urls: list[str] = []
    lines = [line.strip() for line in text.splitlines()]
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        for candidate in lines[index + 1 :]:
            if not candidate or candidate.startswith("#"):
                continue
            url = _hls_url(base_url, candidate, append_query=append_query)
            if url not in urls:
                urls.append(url)
            break
    return urls


def _hls_url(base_url: str, candidate: str, *, append_query: bool = False) -> str:
    """Resolve one HLS child, optionally carrying an unsigned child query forward."""
    joined = urljoin(base_url, candidate)
    child = urlsplit(joined)
    parent_query = urlsplit(base_url).query
    if not append_query or child.query or not parent_query:
        return joined
    return urlunsplit((child.scheme, child.netloc, child.path, parent_query, child.fragment))


def _looks_like_hls(url: str) -> str | bool:
    """Whether a manifest URL is an HLS playlist rather than DASH.

    Judged by the extension and the path, because that is all there is before
    fetching it. Wrong in the safe direction: a DASH manifest misread as HLS costs
    one skipped lookup, while an HLS playlist misread as DASH costs one wasted
    fetch that finds nothing.
    """
    lowered = (url or "").split("?", 1)[0].lower()
    return (
        lowered.endswith((".m3u8", ".m3u"))
        or "/hls/" in lowered
        or "/m3u8" in lowered
    )
