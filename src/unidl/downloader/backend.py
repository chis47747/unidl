"""Native implementation of UniDL's Core delivery contract.

The implementation keeps its rich stream objects and transitional integer exit
codes behind the typed Core boundary.  It is packaged inside UniDL and has no
runtime dependency on the former standalone downloader application.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from ..core.delivery import (
    ArtifactEvent,
    DeliveryFailure,
    DeliveryHooks,
    DeliveryPlan,
    DeliveryResult,
    DeliverySource,
    DeliveryStage,
    DeliveryStatus,
    LiveKeyRequest,
    LiveSegmentDescriptor,
    MessageEvent,
    MessageLevel,
    OutputArtifact,
    ParsedManifest,
    ParseRequest,
    SourceKind,
    StageEvent,
    TrackDescriptor,
    TrackProgressEvent,
)
from ..core.manifest_sources import (
    BUNDLE_MARKER,
    ManifestSourceError,
    manifest_json,
    merge_source_metadata,
    source_bundle,
    source_manifest,
    source_metadata,
    track_annotations,
    validate_bundle,
    with_subtitle_sources,
)
from ..core.secureio import (
    atomic_write_text,
    locked_path,
    private_directory,
    private_file,
)
from . import api
from .captions import CAPTION, is_caption
from .embedding import DownloaderThreadPoolExecutor, DownloadRuntime, LiveRecordingStopped, proxy_scope
from .models import SegmentInfo, StreamInfo
from .track_identity import rendition_features
from .utils import looks_like_h266
from .vod_renewal import run_renewable_vod


class NativeManifestError(ValueError):
    """The bundled parser rejected a typed manifest request."""


def _contains_vvc_video(streams: Sequence[StreamInfo]) -> bool:
    return any(
        stream.media_type == "video"
        and looks_like_h266(stream.codecs, stream.url, stream.name)
        for stream in streams
    )


class NativeDownloaderBackend:
    """Run UniDL's bundled download engine behind the typed Core contract."""

    def __init__(self) -> None:
        self._runtime_lock = threading.RLock()
        self._active_runtimes: set[DownloadRuntime] = set()
        self._live_speed_limit_bps: int | None = None

    @property
    def live_speed_limit_bps(self) -> int | None:
        return self._live_speed_limit_bps or None

    def set_live_speed_limit(self, bytes_per_second: int | None) -> None:
        """Apply or clear a live speed cap across all active download runtimes."""
        val = max(0, int(bytes_per_second or 0))
        with self._runtime_lock:
            self._live_speed_limit_bps = val
            for runtime in self._active_runtimes:
                runtime.set_speed_limit(val)

    def shutdown_active_download(self) -> None:
        """Signal a hard stop without blocking the caller on resource cleanup."""
        with self._runtime_lock:
            runtimes = tuple(self._active_runtimes)
        for runtime in runtimes:
            runtime.request_shutdown()

    def _forget_runtime(self, runtime: DownloadRuntime) -> None:
        with self._runtime_lock:
            self._active_runtimes.discard(runtime)

    def interrupt_live_capture(self) -> bool:
        """Wake live capture without cancelling its enclosing delivery."""
        with self._runtime_lock:
            runtimes = tuple(self._active_runtimes)
        started = False
        for runtime in runtimes:
            started = runtime.interrupt_live_capture() or started
        return started

    def parse(self, request: ParseRequest) -> ParsedManifest:
        source = self._materialize(request)
        policy = request.policy
        try:
            streams = api.load_streams(
                api.ParseOptions(
                    input=source,
                    headers=dict(policy.headers),
                    proxy=policy.proxy,
                    use_system_proxy=policy.use_system_proxy,
                    details=policy.details,
                    no_child_playlists=policy.no_child_playlists,
                    no_probe=policy.no_probe,
                    base_url=policy.base_url,
                    append_url_params=policy.append_url_params,
                    ad_keywords=list(policy.ad_keywords),
                    drop_video=policy.drop_video,
                    drop_audio=policy.drop_audio,
                    drop_subtitle=policy.drop_subtitle,
                )
            )
        except (SystemExit, api.DownloaderArgumentError) as exc:
            code = getattr(exc, "code", None)
            detail = f"exit code {code}" if isinstance(code, int) else str(code or exc)
            raise NativeManifestError(
                f"native downloader rejected manifest parser options ({detail})"
            ) from exc
        return self.adopt(request, streams)

    @staticmethod
    def key_ids(streams: Sequence[StreamInfo]) -> list[str]:
        """Return distinct content KIDs without exposing the CLI facade to Core."""
        return api.key_ids(streams)

    @staticmethod
    def audio_formats() -> list[str]:
        """Formats supported by the bundled native audio post-processor."""
        return api.audio_formats()

    def adopt(
        self,
        request: ParseRequest,
        streams: Sequence[StreamInfo],
    ) -> ParsedManifest:
        """Bind an already parsed native ladder to stable Core track IDs.

        This is the migration seam for UniDL's existing track picker. New Core
        callers use :meth:`parse`; both paths produce the same manifest shape.
        """
        state = tuple(streams)
        metadata = source_metadata({
            **request.metadata,
            "url": request.source.reference or request.policy.base_url or "",
        })
        if request.metadata:
            for stream in state:
                if not stream.extra.get("source_metadata"):
                    stream.extra["source_metadata"] = [metadata]
        tracks = tuple(
            self._describe(stream, index)
            for index, stream in enumerate(state, start=1)
        )
        return ParsedManifest(request, tracks, state)

    def hydrate_selected(
        self,
        request: ParseRequest,
        streams: Sequence[StreamInfo],
        *,
        request_timeout: int = 30,
    ) -> None:
        """Resolve the selected tracks' child playlists and init KIDs in place.

        Core must use the same track-level KID that the native downloader will
        use.  A master playlist/MPD can expose a session or adaptation KID that
        is not the KID in the selected rendition's media/init segment.  This is
        deliberately limited to the final selection, so it does not hydrate an
        entire ladder before the picker is shown.
        """
        from . import cli

        policy = request.policy
        headers = dict(policy.headers)
        with proxy_scope(policy.proxy, policy.use_system_proxy):
            for stream in streams:
                try:
                    if stream.manifest_type in {"hls", "m3u"}:
                        cli._hydrate_stream(
                            stream,
                            headers=headers,
                            no_probe=policy.no_probe,
                            base_url=policy.base_url,
                        )
                    if not stream.encrypted:
                        continue
                    cli._hydrate_selected_stream_key_ids(
                        stream,
                        headers=headers,
                        request_timeout=max(1, int(request_timeout or 30)),
                        force=True,
                    )
                except Exception:
                    # One rendition can expire while another remains usable.
                    # The downloader reports failures for selected media it cannot fetch.
                    continue

    def split_muxed_audio(self, manifest: ParsedManifest) -> tuple[ParsedManifest, dict[int, list[StreamInfo]]]:
        """Return independent output tracks plus original-to-projection identities."""
        from .cli import _sort_streams
        from .muxed import split_muxed_stream

        originals = self.streams(manifest)
        projections = {id(stream): split_muxed_stream(stream) for stream in originals}
        if all(projections[id(stream)] == [stream] for stream in originals):
            return manifest, projections
        document = source_bundle(
            [self._source_record(manifest.request)], mode="collection",
            tracks=[self._json_track(stream) for stream in originals],
        )
        document["split_muxed_audio"] = True
        request = replace(manifest.request, source=DeliverySource.from_json(document))
        streams = _sort_streams([child for stream in originals for child in projections[id(stream)]])
        return self.adopt(request, streams), projections

    def with_subtitles(self, manifest: ParsedManifest, references: Sequence[dict]) -> ParsedManifest:
        """Bind API subtitles to native delivery without fetching or converting."""
        from . import cli
        from .parsers.json_manifest import _with_source_subtitles

        document = with_subtitle_sources(
            source_bundle([self._source_record(manifest.request)], mode="collection"),
            list(references),
        )
        streams = _with_source_subtitles(
            "", list(self.streams(manifest)), {"subtitle_sources": list(references)},
            dict(manifest.request.policy.headers),
        )
        request = replace(manifest.request, source=DeliverySource.from_json(document))
        return self.adopt(request, cli._sort_streams(streams))

    @staticmethod
    def _distinct_streams(streams, visible_ids: set[int] | None = None) -> list[StreamInfo]:
        by_fingerprint: dict[tuple[object, ...], StreamInfo] = {}
        for stream in streams:
            # A provider commonly signs the same representation with a new
            # URL for every profile request.  URL (and provider representation
            # id) therefore cannot identify a track across authorized
            # profile manifests.  Use the media properties that the picker
            # actually exposes; retain URL only for records with no useful
            # properties at all (typically an unusual direct sidecar).
            media = str(stream.media_type or "").lower()
            semantic_identity = (
                media,
                str(stream.language or ""),
                str(stream.role or ""),
                str(stream.resolution or ""),
                str(stream.codecs or ""),
                float(stream.frame_rate or 0),
                str(stream.video_range or ""),
                stream.is_3d,
                str(stream.channels or ""),
                int(stream.bandwidth or 0),
                str(stream.extension or ""),
                str(stream.encryption_scheme or ""),
                bool(stream.encrypted),
                bool(stream.extra.get("muxed_audio")),
                tuple(api.stream_key_ids(stream)),
            )
            has_semantic_identity = any(
                value not in {"", 0, ()}
                for value in semantic_identity[1:]
            )
            source_identity = semantic_identity if has_semantic_identity else (
                "url",
                str(stream.url or ""),
                str(stream.id or ""),
                str(stream.group_id or ""),
            )
            fingerprint = (
                source_identity, (stream.name or "") if media in {"audio", "subtitle", "subtitles", "text"} else "",
                rendition_features(stream),
            )
            existing = by_fingerprint.get(fingerprint)
            if existing is None:
                by_fingerprint[fingerprint] = stream
                continue
            prefer = stream.preferred_source and not existing.preferred_source
            if visible_ids is not None:
                prefer = id(stream) in visible_ids and id(existing) not in visible_ids
            if prefer:
                stream.preferred_source = True
                stream, existing = existing, stream
                by_fingerprint[fingerprint] = existing
            existing.extra["source_metadata"] = merge_source_metadata(
                existing.extra.get("source_metadata"), stream.extra.get("source_metadata"),
            )
        return list(by_fingerprint.values())

    def merge(self, manifests: Sequence[ParsedManifest], *, defer_dedup: bool = False) -> ParsedManifest:
        """Merge authorized ladders into one runnable JSON-backed manifest.

        Keep the original manifest sources for command replay, while native
        objects remain the in-memory execution state. Never serialize their
        expanded segment lists into the generated JSON source.
        """
        if not manifests:
            raise ValueError("cannot merge an empty manifest collection")
        first = manifests[0]
        for manifest in manifests[1:]:
            if manifest.request.policy != first.request.policy:
                raise ValueError(
                    "authorized manifest variants must share headers, proxy and "
                    "parser policy before their tracks can be merged"
                )
        all_streams: list[StreamInfo] = []
        for index, manifest in enumerate(manifests):
            for stream in self.streams(manifest):
                if defer_dedup:
                    stream.remote_source_index = index
                all_streams.append(stream)
        if not defer_dedup:
            all_streams = self._distinct_streams(all_streams)
        # Individual profile parsers already return the native order, but
        # concatenating profile ladders would otherwise put profile-B video
        # after profile-A audio/subtitles.  The picker indexes the merged list,
        # so keep one global media grouping before applying the existing quality
        # order: all video first, then audio, then subtitles.
        media_order = {"video": 0, "audio": 1, "subtitle": 2, "subtitles": 2, "text": 2}
        all_streams.sort(
            key=lambda stream: (
                media_order.get(str(stream.media_type or "").lower(), 9),
                1 if str(stream.media_type or "").lower() == "audio" and stream.manifest_type == "sabr_ump" else 0,
                -(stream.bandwidth or 0),
                str(stream.language or ""),
                str(stream.group_id or ""),
                str(stream.name or ""),
            )
        )

        document = source_bundle(
            [self._source_record(manifest.request) for manifest in manifests],
            tracks=[] if defer_dedup else [self._json_track(stream) for stream in all_streams],
        )

        request = ParseRequest(
            DeliverySource.from_json(document),
            policy=first.request.policy,
            scratch_dir=first.request.scratch_dir,
        )
        return self.adopt(request, all_streams)

    def merge_segments(
        self,
        manifests: Sequence[ParsedManifest],
        *,
        duration: float = 0.0,
    ) -> ParsedManifest:
        """Join overlapping finite media windows by absolute segment sequence."""
        if not manifests:
            raise ValueError("cannot merge an empty manifest collection")
        first = manifests[0]
        for manifest in manifests[1:]:
            if manifest.request.policy != first.request.policy:
                raise ValueError(
                    "authorized timeline windows must share headers, proxy and parser policy"
                )

        groups: dict[tuple[object, ...], list[StreamInfo]] = {}
        group_order: list[tuple[object, ...]] = []
        for manifest in manifests:
            for stream in self.streams(manifest):
                key = self._timeline_stream_key(stream)
                if key not in groups:
                    groups[key] = []
                    group_order.append(key)
                groups[key].append(stream)

        merged_streams = [
            self._merge_timeline_streams(groups[key], duration=duration)
            for key in group_order
        ]
        document = source_bundle(
            [self._source_record(manifest.request) for manifest in manifests],
            mode="timeline", duration=duration,
            tracks=[self._json_track(stream) for stream in merged_streams],
        )
        request = ParseRequest(
            DeliverySource.from_json(document),
            policy=first.request.policy,
            scratch_dir=first.request.scratch_dir,
        )
        return self.adopt(request, merged_streams)

    @staticmethod
    def _source_record(request: ParseRequest) -> dict[str, object]:
        source, policy = request.source, request.policy
        if source.kind is SourceKind.REFERENCE:
            record = {"type": "reference", "url": str(source.reference)}
        elif source.kind in {SourceKind.INLINE_HLS, SourceKind.INLINE_DASH}:
            record = {
                "type": "hls" if source.kind is SourceKind.INLINE_HLS else "dash",
                "text": str(source.inline_text), "base_url": policy.base_url or "",
            }
        else:
            record = {"type": "json", "document": source_manifest(source.json_document)}
        if policy.headers:
            record["headers"] = dict(policy.headers)
        if request.metadata:
            record["metadata"] = source_metadata({
                "url": source.reference or policy.base_url or "", **request.metadata,
            })
        if policy.base_url:
            record["base_url"] = policy.base_url
        record["details"] = policy.details and not policy.no_child_playlists
        record["no_probe"] = policy.no_probe
        record["append_url_params"] = policy.append_url_params
        return record

    def finalize_remote_tracks(self, manifest: ParsedManifest, visible_ids: set[int] | None) -> ParsedManifest:
        """Commit labels after the hook, before deduplication and descriptor creation."""
        streams = self.streams(manifest)
        request = manifest.request
        merged = any(stream.remote_source_index is not None for stream in streams)
        if not merged:
            # Keep a standalone manifest refreshable, including live playlists.
            return self.adopt(request, streams)
        distinct = self._distinct_streams(streams, visible_ids)
        # Preserve the winning origin and every annotation before discarding
        # duplicates. Both master replay and frozen media use these records.
        annotations = track_annotations(streams)
        if annotations:
            document = dict(request.source.json_document)
            document["sources"] = [
                {**source, "annotations": annotations[index]} if index in annotations else source
                for index, source in enumerate(document["sources"])
            ]
            request = replace(request, source=DeliverySource.from_json(document))
        return self.adopt(request, distinct)

    def export_media_manifest(self, manifest: ParsedManifest) -> dict[str, object]:
        """Keep original media playlist/MPD/ISM documents, not parsed segments."""
        streams = self.streams(manifest)
        if any(stream.is_live for stream in streams):
            raise ManifestSourceError("A live manifest cannot be exported as finite media playlists.")
        record = self._source_record(manifest.request)
        if streams and all(stream.manifest_type == "direct" for stream in streams):
            # A direct media URL is already the complete source. Never GET the
            # actual media file while producing a metadata-only export.
            return source_bundle([record], mode="collection", tracks=[self._json_track(stream) for stream in streams])
        policy = manifest.request.policy
        with proxy_scope(policy.proxy, policy.use_system_proxy):
            records = self._media_sources(record, dict(policy.headers))
        return source_bundle(records, mode="collection", tracks=[self._json_track(stream) for stream in streams])

    def _media_sources(self, record: dict, inherited_headers: dict[str, str], *, depth: int = 0) -> list[dict]:
        from . import cli
        from .detect import guess_kind
        from .loader import load_text
        from .parser import _headers_with_resource_cookies
        from .parsers.hls import freeze_hls_imports, parse_hls

        if depth >= 12:
            raise ManifestSourceError("Manifest source nesting/cycle exceeds the supported limit.")
        headers = {**inherited_headers, **record.get("headers", {})}
        kind = record.get("type")
        if kind == "json":
            document = record["document"]
            if BUNDLE_MARKER not in document:
                return [{**record, "document": source_manifest(document)}]
            validate_bundle(document)
            nested = []
            for child in document["sources"]:
                nested.extend(self._media_sources(child, headers, depth=depth + 1))
            converted = source_bundle(
                nested, mode=document.get("mode", "merge"),
                duration=document.get("duration", 0), tracks=document.get("tracks"),
            )
            converted = with_subtitle_sources(converted, document.get("subtitle_sources", []))
            if document.get("split_muxed_audio"):
                converted["split_muxed_audio"] = True
            return [{**record, "document": converted}]
        if kind == "reference":
            if "export_entry" in record:
                raise ManifestSourceError(
                    "A legacy segment export can still be imported from its original file; "
                    "create a new media export from the original manifest instead."
                )
            resource = load_text(record["url"], headers=headers)
            headers = _headers_with_resource_cookies(headers, resource.headers) or {}
            text, uri = resource.text or "", record.get("base_url") or resource.uri
            kind = guess_kind(resource.uri, text)
        else:
            text, uri = record.get("text", ""), record.get("base_url", "")
        base = {key: value for key, value in record.items() if key not in {"url", "text", "document", "type"}}
        base.update({"base_url": uri, "headers": headers})
        if kind == "json":
            return self._media_sources(
                {**base, "type": "json", "document": source_manifest(json.loads(text))},
                headers, depth=depth + 1,
            )
        if kind in {"dash", "ism"}:
            return [{**base, "type": kind, "text": text}]
        if kind != "hls":
            raise ManifestSourceError("Media export needs an original manifest/playlist, not expanded download state.")
        children = parse_hls(uri, text, headers=headers, fetch_child_playlists=False)
        if not children:
            raise ManifestSourceError("The source media playlist has no tracks.")
        if any(child.segments for child in children):
            if any(child.is_live for child in children):
                raise ManifestSourceError("A live manifest cannot be exported as finite media playlists.")
            # Already an actual media playlist; preserve the protocol text.
            return [{**base, "type": "hls", "text": text, "details": False}]
        if record.get("append_url_params") or cli.should_append_child_url_params(uri):
            cli._append_input_params(children, uri)
        session_keys = [line.strip() for line in text.splitlines() if line.strip().startswith("#EXT-X-SESSION-KEY:")]

        def snapshot(child):
            media = load_text(child.url, headers=headers)
            child_headers = _headers_with_resource_cookies(dict(headers), media.headers) or {}
            media_text = media.text or ""
            if any(tag in media_text for tag in ("#EXT-X-STREAM-INF:", "#EXT-X-MEDIA:")):
                raise ManifestSourceError("A media playlist unexpectedly points to another master playlist.")
            try:
                media_text = freeze_hls_imports(media_text, child.extra.get("_hls_parent_variables"))
            except ValueError as exc:
                raise ManifestSourceError(str(exc)) from exc
            parsed = parse_hls(media.uri, media_text, headers=child_headers, fetch_child_playlists=False)
            if len(parsed) != 1 or not parsed[0].segments or parsed[0].is_live:
                raise ManifestSourceError("A source is not a finite media playlist; no partial export was written.")
            return {
                **base, "type": "hls", "text": media_text, "headers": child_headers,
                "base_url": media.uri, "details": False, "track": self._json_track(child),
                "session_keys": session_keys, "session_base_url": uri,
            }

        # Read short-lived authorized playlists promptly; never fetch init,
        # segment or key bytes. map preserves the original track order.
        with DownloaderThreadPoolExecutor(max_workers=min(8, len(children))) as pool:
            result = list(pool.map(snapshot, children))
        collection = {"type": "json", "document": source_bundle(result, mode="collection")}
        if record.get("annotations"):
            collection["annotations"] = record["annotations"]
        return [collection]

    @staticmethod
    def _timeline_stream_key(stream: StreamInfo) -> tuple[object, ...]:
        return (
            str(stream.media_type or "").lower(),
            str(stream.language or ""),
            str(stream.role or ""),
            str(stream.resolution or ""),
            str(stream.codecs or ""),
            int(stream.bandwidth or 0),
            str(stream.channels or ""),
            str(stream.extension or ""),
            str(stream.video_range or ""),
            stream.is_3d,
            bool(stream.extra.get("muxed_audio")),
            bool(stream.encrypted),
            str(stream.encryption_scheme or ""),
        )

    @staticmethod
    def _segment_identity(segment: SegmentInfo) -> tuple[object, ...]:
        if segment.index is not None:
            return ("sequence", int(segment.index))
        if segment.program_date_time:
            return ("time", str(segment.program_date_time))
        return ("url", str(segment.url), segment.byte_range)

    def _merge_timeline_streams(
        self,
        streams: Sequence[StreamInfo],
        *,
        duration: float,
    ) -> StreamInfo:
        if not streams:
            raise ValueError("cannot merge an empty timeline stream collection")
        base = streams[0]
        initial: SegmentInfo | None = None
        media: dict[tuple[object, ...], SegmentInfo] = {}
        for stream in streams:
            for segment in stream.segments:
                if segment.index == -1:
                    initial = initial or segment
                    continue
                media.setdefault(self._segment_identity(segment), segment)

        segments = list(media.values())
        if segments and all(segment.index is not None for segment in segments):
            segments.sort(key=lambda segment: int(segment.index or 0))
            sequences = [int(segment.index or 0) for segment in segments]
            missing = [
                (left, right)
                for left, right in zip(sequences, sequences[1:], strict=False)
                if right > left + 1
            ]
            if missing:
                left, right = missing[0]
                raise ValueError(
                    f"authorized timeline is incomplete between media sequences {left} and {right}"
                )

        target = max(0.0, float(duration or 0.0))
        if target > 0:
            selected: list[SegmentInfo] = []
            elapsed = 0.0
            for segment in segments:
                if elapsed >= target:
                    break
                selected.append(segment)
                elapsed += max(0.0, float(segment.duration or 0.0))
            segments = selected
            tolerance = max(
                1.0,
                float(base.extra.get("target_duration") or 0.0),
                max((float(segment.duration or 0.0) for segment in segments), default=0.0),
            )
            if elapsed + tolerance < target:
                raise ValueError(
                    f"authorized timeline is truncated: got {elapsed:.1f}s of {target:.1f}s"
                )

        if initial is not None:
            segments.insert(0, initial)
        total_duration = sum(
            max(0.0, float(segment.duration or 0.0))
            for segment in segments
            if segment.index != -1
        )
        extra = dict(base.extra)
        media_sequences = [
            int(segment.index)
            for segment in segments
            if segment.index is not None and segment.index != -1
        ]
        if media_sequences:
            extra["media_sequence"] = media_sequences[0]
        return replace(
            base,
            duration=total_duration or base.duration,
            is_live=False,
            segments=list(segments),
            extra=extra,
        )

    @staticmethod
    def _json_track(stream: StreamInfo) -> dict[str, object]:
        """Represent one native stream in the parser's portable JSON dialect."""
        record: dict[str, object] = {
            "url": stream.url,
            "original_url": stream.original_url,
            "media_type": stream.media_type,
            "manifest_type": stream.manifest_type,
            "id": stream.id,
            "group_id": stream.group_id,
            "name": stream.name,
            "language": stream.language,
            "role": stream.role,
            "bandwidth": stream.bandwidth,
            "codecs": stream.codecs,
            "resolution": stream.resolution,
            "frame_rate": stream.frame_rate,
            "channels": stream.channels,
            "extension": stream.extension,
            "video_range": stream.video_range,
            "is_3d": stream.is_3d,
            "duration": stream.total_duration,
            "size_bytes": stream.estimated_size_bytes,
            "encrypted": stream.encrypted,
            "encryption_scheme": stream.encryption_scheme,
            "is_live": stream.is_live,
        }
        kids = api.stream_key_ids(stream)
        if labels := stream.annotated_labels():
            record["annotations"] = labels
        if kids:
            record["kid"] = kids[0]
            record["key_ids"] = list(kids)
        # Only retain flags consumed by the native formatter; arbitrary service
        # metadata can contain non-JSON objects and is not needed to download.
        for key in (
            "subtitle_kind",
            "subtitle_original",
            "audio_atmos",
            "muxed_audio",
            "muxed_audio_codec",
            "muxed_audio_channels",
            "muxed_audio_bitrate",
            "audio_language",
            "is_original",
            "original_language",
            "is_default",
            "audio_id",
            "video_id",
            "subtitle_id",
            "group_ids",
            "audio_ids",
            "default",
            "autoselect",
            "channels_raw",
            "video_layout",
            "forced",
            "sdh",
            "cc",
            "dub",
            "commentary",
            "closed_captions",
            "hls_instream_id",
            "hls_caption_source",
            "closed_caption_ids",
            "characteristics",
            "actual_bitrate",
            "dash_full_base_url_mode",
            "media_sequence",
            "target_duration",
            "apple_hls_append_asset_ids",
            "apple_hls_feature_asset_id",
        ):
            if key in stream.extra:
                record[key] = stream.extra[key]
        raw = stream.extra.get("raw")
        if stream.extra.get("source_metadata"):
            record["source_metadata"] = merge_source_metadata(stream.extra["source_metadata"])
        if isinstance(raw, dict):
            for key in ("profile", "kind", "forced", "sdh", "dub", "commentary", "descriptive"):
                if isinstance(raw.get(key), (str, bool)):
                    record[key] = raw[key]
        if stream.media_type == "audio":
            from .mux_audio import original_audio, source_default_audio

            record["is_original"] = original_audio(stream)
            record["is_default"] = source_default_audio(stream)
        return {key: value for key, value in record.items() if value is not None}

    @staticmethod
    def streams(manifest: ParsedManifest) -> list[StreamInfo]:
        """Expose native tracks only to UniDL's transitional picker."""
        state = manifest.backend_state
        if not isinstance(state, tuple) or not all(
            isinstance(stream, StreamInfo) for stream in state
        ):
            raise TypeError("manifest was not parsed by this backend")
        return list(state)

    def command_line(self, plan: DeliveryPlan) -> str:
        options, streams, selected = self._execution(plan)
        return api.command_line(options, streams, selected)

    def run(self, plan: DeliveryPlan, hooks: DeliveryHooks) -> DeliveryResult:
        hooks.cancellation.raise_if_cancelled()
        hooks.emit(StageEvent(DeliveryStage.PREPARING, plan.save_name))
        options, streams, selected = self._execution(plan)
        hooks.emit(StageEvent(DeliveryStage.DOWNLOADING, plan.save_name))
        track_ids = {
            id(stream): track.track_id
            for track, stream in zip(
                plan.manifest.tracks,
                streams,
                strict=True,
            )
        }
        tracks_by_id = {track.track_id: track for track in plan.manifest.tracks}

        def request_live_key(request: api.LiveKeyRequest) -> str | None:
            track_id = track_ids.get(
                id(request.stream),
                str(getattr(request.stream, "id", "") or "unknown"),
            )
            segment = request.segment
            segment_index = getattr(segment, "index", None) if segment else None
            track = tracks_by_id.get(track_id)
            if track is not None and request.media_playlist and hooks.renew_live_source is not None:
                track = replace(track, url=request.media_playlist, original_url=request.manifest_url or track.original_url)

            def describe(value, *, include_init_data=False):
                if value is None:
                    return None
                data = getattr(value, "data", None)
                return LiveSegmentDescriptor(
                    url=str(getattr(value, "url", "") or ""),
                    index=getattr(value, "index", None),
                    duration=getattr(value, "duration", None),
                    byte_range=getattr(value, "byte_range", None),
                    encrypted=bool(getattr(value, "encrypted", False)),
                    encryption_scheme=str(getattr(value, "encryption_scheme", "") or ""),
                    key_id=getattr(value, "key_id", None),
                    key_uri=getattr(value, "key_uri", None),
                    program_date_time=getattr(value, "program_date_time", None),
                    init_data=bytes(data) if include_init_data and data and len(data) <= 131_072 else None,
                )

            def supply() -> str | None:
                return hooks.request_live_key(LiveKeyRequest(
                    kid=request.kid,
                    track_id=track_id,
                    reason=request.reason,
                    segment_index=segment_index,
                    track=track,
                    segment=describe(segment),
                    require_kid=request.require_kid,
                    force=request.force,
                    replace_existing=request.replace_existing,
                    manifest_url=request.manifest_url,
                    initialization=describe(request.initialization, include_init_data=True),
                ))

            if hooks.renew_live_source is None:
                return supply()
            try:
                # Key exchanges in a pipe writer must still stop with capture.
                with runtime.live_authorization.activate():
                    return supply()
            except Exception:
                if hooks.stop_recording_requested and hooks.stop_recording_requested():
                    raise LiveRecordingStopped() from None
                raise

        artifacts: list[OutputArtifact] = []

        def artifact_created(artifact: api.DownloadArtifact) -> None:
            output = OutputArtifact(
                artifact.path,
                kind=artifact.kind,
                track_id=(
                    track_ids.get(id(artifact.stream))
                    if artifact.stream is not None
                    else None
                ),
            )
            artifacts.append(output)
            hooks.emit(ArtifactEvent(output))

        def progress(update: api.DownloadProgress) -> None:
            track_id = track_ids.get(
                id(update.stream),
                str(getattr(update.stream, "id", "") or "unknown"),
            )
            hooks.emit(
                TrackProgressEvent(
                    track_id=track_id,
                    completed_segments=update.completed_segments,
                    total_segments=update.total_segments,
                    downloaded_bytes=update.downloaded_bytes,
                    total_bytes=update.total_bytes,
                    elapsed_seconds=update.elapsed_seconds,
                    speed_bytes_per_second=update.speed_bytes_per_second,
                    eta_seconds=update.eta_seconds,
                    live=update.live,
                    recorded_seconds=update.recorded_seconds,
                    duration_seconds=update.duration_seconds,
                    status=update.status,
                    done=update.done,
                )
            )

        def message(update: api.DownloadMessage) -> None:
            try:
                level = MessageLevel(update.level)
            except ValueError:
                level = MessageLevel.INFO
            hooks.emit(
                MessageEvent(
                    update.text,
                    level=level,
                    transient=update.transient,
                )
            )

        runtime = DownloadRuntime()
        with self._runtime_lock:
            if self._live_speed_limit_bps is not None:
                runtime.set_speed_limit(self._live_speed_limit_bps)
            self._active_runtimes.add(runtime)
        decryptor_close = getattr(options.hls_decryptor, "close", None)
        if callable(decryptor_close):
            runtime.register_closer(decryptor_close)
        download_hooks = api.DownloadHooks(
            live_key_provider=(request_live_key if plan.policy.live.enabled else None),
            renew_live_source=(
                hooks.renew_live_source
                if plan.policy.live.enabled and not plan.policy.live.perform_as_vod else None
            ),
            artifact_created=artifact_created,
            progress=progress,
            message=message,
            cancel_requested=lambda: hooks.cancellation.cancelled or runtime.stopped,
            pause_requested=lambda: hooks.pause.paused,
            runtime=runtime,
            display_width=hooks.display_width,
            console_progress=False,
            console_output=False,
            stop_recording_requested=(
                hooks.stop_recording_requested
                if plan.policy.live.enabled and not plan.policy.live.perform_as_vod
                else None
            ),
        )
        try:
            with runtime.activate():
                if (
                    hooks.renew_vod_source is not None and hooks.vod_asset_id
                    and not plan.policy.live.enabled and not plan.policy.live.perform_as_vod
                ):
                    exit_code = run_renewable_vod(
                        self, plan, hooks, runtime, download_hooks, options, streams, selected, track_ids, lambda: bool(artifacts),
                    )
                else:
                    exit_code = api.download(
                        options,
                        streams,
                        selected,
                        hooks=download_hooks,
                    )
        except (api.DownloadCancelled, KeyboardInterrupt):
            return DeliveryResult(DeliveryStatus.CANCELLED, tuple(artifacts), exit_code=130)
        except SystemExit as exc:
            value = exc.code
            if value is None:
                exit_code = 0
            elif isinstance(value, int):
                exit_code = value
            else:
                exit_code = 1
            if exit_code == 0:
                return DeliveryResult(DeliveryStatus.SUCCEEDED, tuple(artifacts), exit_code=0)
            return DeliveryResult(
                DeliveryStatus.FAILED,
                tuple(artifacts),
                failure=DeliveryFailure(
                    DeliveryStage.DOWNLOADING,
                    str(value or f"Downloader exited with code {exit_code}"),
                    code=f"downloader_exit_{exit_code}",
                ),
                exit_code=exit_code,
            )
        except Exception as exc:  # implementation exceptions become Core data
            if hooks.cancellation.cancelled or runtime.stopped:
                return DeliveryResult(DeliveryStatus.CANCELLED, tuple(artifacts), exit_code=130)
            return DeliveryResult(
                DeliveryStatus.FAILED,
                tuple(artifacts),
                failure=DeliveryFailure(
                    DeliveryStage.DOWNLOADING,
                    str(exc),
                    code=type(exc).__name__,
                ),
                exit_code=1,
            )
        finally:
            self._forget_runtime(runtime)
        if exit_code == 130 or hooks.cancellation.cancelled or runtime.stopped:
            return DeliveryResult(DeliveryStatus.CANCELLED, tuple(artifacts), exit_code=130)
        if exit_code != 0:
            return DeliveryResult(
                DeliveryStatus.FAILED,
                tuple(artifacts),
                failure=DeliveryFailure(
                    DeliveryStage.DOWNLOADING,
                    f"Downloader exited with code {exit_code}",
                    code=f"downloader_exit_{exit_code}",
                ),
                exit_code=exit_code,
            )

        # Old/fake implementations may not publish artifacts yet. Keep an honest
        # directory fallback until every backend satisfies the new callback.
        if not artifacts:
            artifacts.append(OutputArtifact(plan.output_dir, kind="output_directory"))
        hooks.emit(StageEvent(DeliveryStage.COMPLETE, plan.save_name))
        return DeliveryResult(
            DeliveryStatus.SUCCEEDED,
            tuple(artifacts),
            exit_code=0,
        )

    def _execution(
        self,
        plan: DeliveryPlan,
    ) -> tuple[api.DownloadOptions, list[StreamInfo], list[StreamInfo]]:
        state = plan.manifest.backend_state
        if not isinstance(state, tuple) or not all(
            isinstance(stream, StreamInfo) for stream in state
        ):
            raise TypeError("manifest was not parsed by this backend")
        streams = list(state)
        positions = {
            track.track_id: stream
            for track, stream in zip(plan.manifest.tracks, streams, strict=True)
        }
        selected = [positions[track_id] for track_id in plan.selected_track_ids]
        parse = plan.manifest.request.policy
        policy = plan.policy
        live = policy.live
        mux_format = policy.mux_format
        muxer = policy.muxer
        vvc_vod = (
            not live.enabled
            and policy.mux is not False
            and _contains_vvc_video(selected)
        )
        output = policy.output
        stereo_vod = not live.enabled and policy.mux is not False and any(
            stream.media_type == "video" and stream.is_3d for stream in selected
        )
        if stereo_vod and muxer != "none":
            mux_format, muxer = "mp4", "mp4box"
            if output is not None and output.suffix:
                output = output.with_suffix(".mp4")
        elif vvc_vod and muxer not in {"none", "mp4box"}:
            # Keep command export and in-process execution on the same known-good
            # VVC path. The native FFmpeg MP4 muxer writes vvc1; mkvmerge may
            # serialize the same track as V_QUICKTIME.
            mux_format = "mp4"
            muxer = "ffmpeg"
            if output is not None and output.suffix:
                output = output.with_suffix(".mp4")
        elif muxer == "mp4box" and policy.mux is not False and not live.enabled:
            mux_format = "mp4"
            if output is not None and output.suffix:
                output = output.with_suffix(".mp4")
        extra_args: list[str] = []
        if policy.custom_range:
            extra_args += ["--custom-range", policy.custom_range]
        if policy.allow_hls_multi_ext_map:
            extra_args.append("--allow-hls-multi-ext-map")
        if policy.vgc:
            extra_args.append("--vgc")
        if policy.vgc_keep_opaque:
            extra_args.append("--vgc-keep-opaque")
        options = api.DownloadOptions(
            input=self._materialize(plan.manifest.request),
            headers=dict(parse.headers),
            proxy=parse.proxy,
            use_system_proxy=parse.use_system_proxy,
            details=parse.details,
            no_child_playlists=parse.no_child_playlists,
            no_probe=parse.no_probe,
            base_url=parse.base_url,
            append_url_params=parse.append_url_params,
            ad_keywords=list(parse.ad_keywords),
            drop_video=parse.drop_video,
            drop_audio=parse.drop_audio,
            drop_subtitle=parse.drop_subtitle,
            save_name=plan.save_name,
            save_dir=str(plan.output_dir),
            output=str(output) if output else None,
            keys=list(plan.keys),
            service_context=dict(plan.service_context),
            key_text_file=(
                str(policy.key_text_file) if policy.key_text_file else None
            ),
            workers=policy.workers,
            retries=policy.retries,
            concurrent_tracks=policy.concurrent_tracks,
            max_speed=policy.max_speed,
            http_request_timeout=policy.http_timeout,
            check_segments_count=policy.check_segments_count,
            no_resume=policy.resume is False,
            downloader=policy.downloader,
            mux=policy.mux,
            mux_format=mux_format,
            muxer=muxer,
            subtitle_output=policy.subtitle_output,
            default_audio=policy.default_audio,
            default_subtitle=policy.default_subtitle,
            mux_imports=list(policy.mux_imports),
            chapters_file=(
                str(policy.chapters_file) if policy.chapters_file else None
            ),
            sub_format=policy.subtitle_format,
            auto_subtitle_fix=policy.auto_subtitle_fix,
            sub_only=policy.subtitle_only,
            audio_format=policy.audio_format,
            audio_metadata_file=(
                str(policy.audio_metadata_file) if policy.audio_metadata_file else None
            ),
            decode_audio_vivid=policy.decode_audio_vivid,
            audio_vivid_decoder=policy.audio_vivid_decoder,
            audio_vivid_decoder_args=policy.audio_vivid_decoder_args,
            no_decrypt=policy.no_decrypt,
            verify_keys=policy.verify_keys,
            decrypter=policy.decrypter,
            custom_hls_method=policy.hls_method,
            custom_hls_key=policy.hls_key,
            custom_hls_iv=policy.hls_iv,
            hls_decryptor=policy.hls_decryptor,
            tmp_dir=str(policy.temp_dir) if policy.temp_dir else None,
            log_file_path=str(policy.log_file) if policy.log_file else None,
            write_meta_json=policy.write_meta_json,
            no_color=policy.no_color,
            keep_temp=policy.keep_temp,
            no_del_after_done=policy.keep_after_done,
            keep_failed_intermediates=policy.keep_failed_intermediates,
            is_live=live.enabled,
            live_record_limit=live.record_limit,
            live_real_time_merge=live.real_time_merge,
            live_keep_segments=live.keep_segments,
            live_pipe_mux=live.pipe_mux,
            live_perform_as_vod=live.perform_as_vod,
            live_dvr_from_start=live.dvr_from_start,
            live_dvr_start_at=live.dvr_start_at,
            live_dvr_end_at=live.dvr_end_at,
            extra_args=extra_args,
        )
        return options, streams, selected
    @staticmethod
    def _describe(stream: StreamInfo, index: int) -> TrackDescriptor:
        identity = "\x1f".join(
            str(value or "")
            for value in (
                index,
                stream.manifest_type,
                stream.media_type,
                stream.id,
                stream.group_id,
                stream.url,
                stream.bandwidth,
                stream.resolution,
                stream.language,
            )
        )
        track_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
        return TrackDescriptor(
            track_id=track_id,
            remote_track_id=stream.remote_track_id,
            manifest_type=str(stream.manifest_type or ""),
            media_type=str(stream.media_type or "unknown"),
            source_id=str(stream.id or ""),
            group_id=str(stream.group_id or ""),
            url=str(stream.url or ""),
            original_url=str(stream.original_url or ""),
            name=str(stream.name or ""),
            language=str(stream.language or ""),
            role=str(stream.role or ""),
            bandwidth=stream.bandwidth,
            codecs=str(stream.codecs or ""),
            resolution=str(stream.resolution or ""),
            frame_rate=stream.frame_rate,
            channels=str(stream.channels or ""),
            extension=str(stream.extension or ""),
            video_range=str(stream.video_range or ""),
            duration=stream.total_duration,
            size_bytes=stream.estimated_size_bytes,
            encrypted=bool(stream.encrypted),
            encryption_scheme=str(stream.encryption_scheme or ""),
            is_live=bool(stream.is_live),
            key_ids=tuple(api.stream_key_ids(stream)),
            is_3d=stream.is_3d,
            embedded_caption=str(stream.extra[CAPTION]) if is_caption(stream) else "",
        )

    @staticmethod
    def _materialize(request: ParseRequest) -> str:
        source = request.source
        if source.kind is SourceKind.REFERENCE:
            return str(source.reference)
        scratch = private_directory(
            Path(request.scratch_dir or Path.cwd() / ".unidl-core")
        )
        if source.kind is SourceKind.INLINE_HLS:
            payload = str(source.inline_text or "")
            suffix = ".m3u8"
        elif source.kind is SourceKind.INLINE_DASH:
            payload = str(source.inline_text or "")
            suffix = ".mpd"
        else:
            payload = manifest_json(source.json_document)
            suffix = ".json"
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        path = scratch / f"manifest-{digest}{suffix}"
        with locked_path(path):
            if path.is_symlink():
                raise RuntimeError(f"refusing manifest cache symlink: {path}")
            if path.exists() and not path.is_file():
                raise RuntimeError(f"manifest cache path is not a file: {path}")
            try:
                current = path.read_text(encoding="utf-8") if path.is_file() else None
            except OSError:
                current = None
            if current != payload:
                atomic_write_text(path, payload)
            else:
                private_file(path)
        return str(path)


__all__ = ["NativeDownloaderBackend", "NativeManifestError"]
