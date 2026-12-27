from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, unquote_to_bytes, urlencode, urljoin, urlparse, urlunparse

from ..core.manifest_sources import source_request_headers
from ..core.secureio import atomic_write_text, atomic_write_via
from .bbts import bbts_part_is_complete
from .embedding import (
    DownloadCancelled,
    DownloaderThreadPoolExecutor,
    abort_expired_vod_transfer,
    current_download_runtime,
    managed_popen,
    managed_run,
    with_download_runtime,
)
from .http_client import (
    HttpClientError,
    checked_range_length,
    curl_media_request,
    get_global_http_client,
    http2_download_to_file,
    httpx_http2_available,
    redirect_headers,
    same_origin,
)
from .loader import DEFAULT_USER_AGENT
from .models import SegmentInfo, StreamInfo
from .muxed import is_demux_stream, projection_source
from .postprocess import copy_gzip_mp4_init, split_fragmented_mp4_init_media
from .resume_versions import VersionIndex, observe_media_response, observing_media, strong_digest
from .sabr_ump import (
    SabrUmpError,
    download_sabr_ump_dvr_stream,
    download_sabr_ump_stream,
    probe_sabr_ump_dvr_first_media_sequence,
    probe_sabr_ump_dvr_sequence_window,
)
from .transport_cipher import decrypt_transport_cipher_file, transport_cipher_context, transport_fingerprint
from .utils import (
    WINDOWS_INTERMEDIATE_PATH_LIMIT,
    bounded_child_path,
    bounded_path,
    is_url,
    packed_hls_audio_extension,
    safe_temp_root,
    source_path,
    unique_path,
    windows_long_path,
)

KNOWN_OUTPUT_SUFFIXES = {
    ".aac",
    ".ass",
    ".ac3",
    ".bbts",
    ".eac3",
    ".flac",
    ".m4a",
    ".m4s",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".srt",
    ".ssa",
    ".ts",
    ".ttml",
    ".vtt",
    ".webm",
}

_APPLE_HLS_LOW_SPEED_LIMIT = 64 * 1024
_APPLE_HLS_LOW_SPEED_TIME = 12.0
_APPLE_HLS_LOW_SPEED_MIN_BYTES = 256 * 1024
_APPLE_HLS_READ_CHUNK_SIZE = 256 * 1024
_HEDGED_DOWNLOAD_FACTOR = 3.0
_HEDGED_DOWNLOAD_MIN_WAIT = 5.0

_VOLATILE_RESUME_QUERY_KEYS = {
    "accesskey",
    "access_key",
    "auth",
    "e",
    "ei",
    "exp",
    "expire",
    "expires",
    "hash",
    "hdnea",
    "hdntl",
    "hmac",
    "ip",
    "key-pair-id",
    "keypairid",
    "policy",
    "sig",
    "signature",
    "t",
    "token",
    "x-amz-algorithm",
    "x-amz-credential",
    "x-amz-date",
    "x-amz-expires",
    "x-amz-security-token",
    "x-amz-signature",
}


def _runtime_checkpoint() -> None:
    runtime = current_download_runtime()
    if runtime is not None:
        runtime.checkpoint()


def _runtime_sleep(seconds: float) -> None:
    runtime = current_download_runtime()
    if runtime is None:
        time.sleep(max(0.0, float(seconds)))
    else:
        if runtime.wait(seconds):
            runtime.checkpoint()


def _shutdown_pool(pool: ThreadPoolExecutor, *, cancel_futures: bool = True) -> None:
    """Join cancelled workers when running inside UniDL's embedded runtime.

    The standalone command historically returned immediately from its Ctrl+C
    path.  Embedded downloads, however, must not leave executor threads behind
    after the TUI has gone away.  Closing the runtime's HTTP clients first makes
    in-flight requests unwind, after which joining is bounded by their request
    timeout rather than silently leaking a worker.
    """
    pool.shutdown(
        wait=current_download_runtime() is not None,
        cancel_futures=cancel_futures,
    )


@dataclass(slots=True)
class DownloadResult:
    stream: StreamInfo
    path: Path
    temp_dir: Path | None = None
    sections: list[Path] | None = None
    parts: list[Path] | None = None


@dataclass(frozen=True, slots=True)
class ProgressUpdate:
    stream: StreamInfo
    completed_segments: int
    total_segments: int
    downloaded_bytes: int
    total_bytes: int | None
    elapsed_seconds: float
    done: bool = False
    #: A phase-only update, with no independent network transfer.
    status: str = ""


@dataclass(frozen=True, slots=True)
class HlsCrypto:
    method: str
    key: bytes | None = None
    iv: bytes | None = None
    decryptor: Any | None = None


@dataclass(frozen=True, slots=True)
class _JsonLiveProbeResult:
    ok: bool
    error: str | None = None
    netflix_geo_failed: bool = False


@dataclass(frozen=True, slots=True)
class _RangeProbeResult:
    supported: bool
    size: int | None = None
    url: str | None = None
    crossed_origin: bool = False


class _DeliveryCaches:
    def __init__(self) -> None:
        self.hls: dict[tuple[str, str, str | None], bytes] = {}
        self.dvr: dict[tuple[str, str], tuple[int, int]] = {}
        self.init_epoch = uuid.uuid4().hex
        self.inits: dict[tuple[int, int], tuple[StreamInfo, SegmentInfo, bytes, bytes | None]] = {}
        self.versions: dict[int, tuple[StreamInfo, _MediaVersions]] = {}
        self.lock = threading.Lock()

    def close(self) -> None:
        with self.lock:
            self.hls.clear()
            self.dvr.clear()
            self.inits.clear()
            self.versions.clear()


def _delivery_caches() -> _DeliveryCaches | None:
    runtime = current_download_runtime()
    return runtime.resource(_DeliveryCaches) if runtime is not None else None


_ALLOW_INSECURE_LOCALHOST_HLS_KEYS: ContextVar[bool] = ContextVar("insecure_localhost_hls_keys", default=False)
_HLS_SEGMENT_CIPHER_METHODS = {"AES_128", "AES_128_ECB", "BF_CBC_STRIPE", "CHACHA20"}
_HLS_SAMPLE_ENCRYPTION_METHODS = {"CENC", "CBCS", "SAMPLE_AES", "SAMPLE_AES_CENC", "SAMPLE_AES_CTR", "BBTS"}
# Tencent TV HLS-ENC restarts the original 8-byte-nonce ChaCha20 state at each
# 1024-byte transport chunk. It is not one continuous stream over the whole
# HLS segment, so OpenSSL's one-shot ``enc -chacha20`` path cannot represent it.
_TENCENT_CHACHA20_CHUNK_SIZE = 1024
# Some CDN/S3 frontends reject large byte ranges even though they advertise
# Accept-Ranges. Keep generic single-file ranges below the common 10 MiB cap.
_LARGE_SINGLE_FILE_SPLIT_SIZE = 8 * 1024 * 1024
_LARGE_SINGLE_FILE_SPLIT_THRESHOLD = 2 * _LARGE_SINGLE_FILE_SPLIT_SIZE
_JSON_DIRECT_SINGLE_FILE_SPLIT_SIZE = 4 * 1024 * 1024
_STREAM_COPY_CHUNK_SIZE = 1024 * 1024


class DownloadError(RuntimeError):
    def __init__(self, message: str, url: str | None = None, *, http_status: int | None = None):
        super().__init__(message)
        self.url = url
        self.http_status = http_status


def set_allow_insecure_localhost_hls_keys(enabled: bool) -> None:
    _ALLOW_INSECURE_LOCALHOST_HLS_KEYS.set(bool(enabled))


def _is_sabr_ump_stream(stream: StreamInfo) -> bool:
    return stream.manifest_type == "sabr_ump" or bool(stream.extra.get("sabr_ump"))


def _is_sabr_dvr_vod_stream(stream: StreamInfo) -> bool:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    return _is_sabr_ump_stream(stream) and bool(extra.get("sabr_dvr_as_vod"))


def _is_json_dvr_sequence_stream(stream: StreamInfo) -> bool:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    return stream.manifest_type == "json" and bool(extra.get("json_dvr_sequence"))


def prepare_dvr_sequence_windows(
    streams: list[StreamInfo],
    *,
    headers: dict[str, str] | None = None,
    request_timeout: int = 30,
    retries: int = 3,
    probe_network: bool = True,
) -> None:
    groups: dict[tuple[str, str], list[StreamInfo]] = {}
    for stream in streams:
        key = _dvr_sequence_group_key(stream)
        if key is None:
            continue
        groups.setdefault(key, []).append(stream)

    for group_streams in groups.values():
        if len(group_streams) <= 1:
            continue
        if probe_network:
            _align_sabr_dvr_group_first_media_sequence(
                group_streams,
                headers=headers,
                request_timeout=request_timeout,
                retries=retries,
            )
        if _dvr_group_has_mismatched_starts(group_streams):
            for stream in group_streams:
                extra = stream.extra if isinstance(stream.extra, dict) else {}
                start = _dvr_sequence_start(stream)
                end = _int_extra(extra, _dvr_sequence_end_key(stream))
                if start is None or end is not None or not probe_network:
                    continue
                try:
                    window = _probe_stream_dvr_sequence_window(
                        stream,
                        headers=headers,
                        request_timeout=request_timeout,
                        retries=retries,
                        remember=True,
                    )
                except (DownloadError, SabrUmpError):
                    continue
                if window is not None:
                    _set_dvr_sequence_window(stream, window[0], window[1])
            continue
        cache_key = _dvr_sequence_group_key(group_streams[0])
        caches = _delivery_caches() if cache_key is not None else None
        if caches is not None and not any(_declared_dvr_end(stream) is not None for stream in group_streams):
            with caches.lock:
                cached = caches.dvr.get(cache_key)
            if cached is not None:
                current_starts = [start for start in (_dvr_sequence_start(stream) for stream in group_streams) if start is not None]
                cached_start = max([cached[0], *current_starts]) if current_starts else cached[0]
                cached_end = cached[1]
                if cached_end >= cached_start:
                    for stream in group_streams:
                        _set_dvr_sequence_window(stream, cached_start, cached_end)
                    continue
        if probe_network and _can_probe_json_dvr_group_once(group_streams):
            representative = _json_dvr_group_probe_stream(group_streams)
            try:
                window = _probe_stream_dvr_sequence_window(
                    representative,
                    headers=headers,
                    request_timeout=request_timeout,
                    retries=retries,
                    remember=False,
                )
            except (DownloadError, SabrUmpError):
                window = None
            if window is not None:
                start, end = window
                if caches is not None:
                    with caches.lock:
                        caches.dvr[cache_key] = (int(start), int(end))
                for stream in group_streams:
                    _set_dvr_sequence_window(stream, start, end)
                continue
        windows: list[tuple[StreamInfo, int, int]] = []
        missing: list[StreamInfo] = []
        for stream in group_streams:
            extra = stream.extra if isinstance(stream.extra, dict) else {}
            start = _dvr_sequence_start(stream)
            end = _int_extra(extra, _dvr_sequence_end_key(stream))
            if start is not None and end is not None and end >= start:
                windows.append((stream, start, end))
                continue
            if _is_sabr_dvr_vod_stream(stream):
                missing.append(stream)
                continue
            if not probe_network:
                missing.append(stream)
                continue
            try:
                window = _probe_stream_dvr_sequence_window(
                    stream,
                    headers=headers,
                    request_timeout=request_timeout,
                    retries=retries,
                    remember=False,
                )
            except (DownloadError, SabrUmpError):
                missing.append(stream)
                continue
            if window is None:
                missing.append(stream)
                continue
            windows.append((stream, window[0], window[1]))
        has_json_window = any(_is_json_dvr_sequence_stream(stream) for stream, _start, _end in windows)
        blocking_missing = [
            stream
            for stream in missing
            if not (has_json_window and _is_sabr_dvr_vod_stream(stream))
        ]
        if blocking_missing and probe_network:
            for stream in list(missing):
                try:
                    window = _probe_stream_dvr_sequence_window(
                        stream,
                        headers=headers,
                        request_timeout=request_timeout,
                        retries=retries,
                        remember=False,
                    )
                except (DownloadError, SabrUmpError):
                    continue
                if window is None:
                    continue
                windows.append((stream, window[0], window[1]))
                missing.remove(stream)
        blocking_missing = [
            stream
            for stream in missing
            if not (has_json_window and _is_sabr_dvr_vod_stream(stream))
        ]
        if blocking_missing or not windows:
            continue
        starts = [start for _stream, start, _end in windows]
        ends = [end for _stream, _start, end in windows]
        start = max(starts)
        end = min(ends)
        if end < start:
            continue
        if caches is not None:
            with caches.lock:
                caches.dvr[cache_key] = (int(start), int(end))
        for stream in group_streams:
            _set_dvr_sequence_window(stream, start, end)


def _sabr_progress_total_hint(stream: StreamInfo) -> int:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    start = _int_extra(extra, "sabr_dvr_min_sequence")
    end = _int_extra(extra, "sabr_dvr_end_sequence")
    if start is not None and end is not None and end >= start:
        return end - start + 1
    return max(0, stream.segments_count)


def _can_probe_json_dvr_group_once(streams: list[StreamInfo]) -> bool:
    if len(streams) <= 1 or not all(_is_json_dvr_sequence_stream(stream) for stream in streams):
        return False
    if _dvr_group_has_mismatched_starts(streams):
        return False
    return not any(_int_extra(stream.extra if isinstance(stream.extra, dict) else {}, "json_dvr_sequence_end") is not None for stream in streams)


def _json_dvr_group_probe_stream(streams: list[StreamInfo]) -> StreamInfo:
    return sorted(
        streams,
        key=lambda stream: (
            0 if stream.media_type == "audio" else 1,
            int(stream.bandwidth or 0),
            str(stream.id or ""),
        ),
    )[0]


@with_download_runtime
def download_stream(
    stream: StreamInfo,
    output_dir: str | Path,
    filename: str | None = None,
    headers: dict[str, str] | None = None,
    workers: int = 16,
    retries: int = 3,
    keep_temp: bool = False,
    downloader: str = "python",
    progress: Callable[[ProgressUpdate], None] | None = None,
    temp_dir: str | Path | None = None,
    resume: bool = True,
    max_speed: int | None = None,
    hls_crypto: HlsCrypto | None = None,
    request_timeout: int = 30,
    check_segments_count: bool = True,
    assemble_output: bool = True,
    host_limiter: _HostAdaptiveLimiter | None = None,
    gate: Callable[[], None] | None = None,
    diagnostic: Callable[[str], None] | None = None,
) -> DownloadResult:
    # Public options count *retries*. The part, curl and aria2 backends
    # take a total attempt budget, including the initial request.
    retries = max(0, retries) + 1
    headers = source_request_headers(stream.extra, headers)
    output_path = _output_path(stream, output_dir, filename)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if _is_sabr_ump_stream(stream):
        _apply_cached_dvr_sequence_window(stream)
        start = time.monotonic()
        initial_total = max(1, _sabr_progress_total_hint(stream))
        _emit_progress(progress, stream, 0, initial_total, 0, None, start)
        try:
            if gate is not None:
                gate()

            def sabr_progress(completed_segments: int, total_segments: int, media_bytes: int) -> None:
                if gate is not None:
                    gate()
                _emit_progress(progress, stream, completed_segments, total_segments or initial_total, media_bytes, None, start)

            if _is_sabr_dvr_vod_stream(stream):
                stats = download_sabr_ump_dvr_stream(
                    stream,
                    output_path,
                    headers=headers,
                    request_timeout=request_timeout,
                    retries=retries,
                    workers=workers,
                    progress=sabr_progress,
                )
            else:
                stats = download_sabr_ump_stream(
                    stream,
                    output_path,
                    headers=headers,
                    request_timeout=request_timeout,
                    retries=retries,
                    progress=sabr_progress,
                )
        except SabrUmpError as exc:
            raise DownloadError(f"SABR/UMP download failed: {exc}", url=stream.url) from exc
        if gate is not None:
            gate()
        final_size = output_path.stat().st_size if output_path.exists() else stats.media_bytes
        stream.size_bytes = final_size
        final_total = stats.total_segments or stats.completed_segments or initial_total or 1
        final_completed = stats.completed_segments or final_total
        _emit_progress(progress, stream, final_completed, final_total, final_size, final_size, start, done=True)
        return DownloadResult(stream=stream, path=output_path)

    if _is_json_dvr_sequence_stream(stream):
        _apply_cached_dvr_sequence_window(stream)
        discovery_start = time.monotonic()
        _emit_progress(progress, stream, 0, 1, 0, None, discovery_start)
        stream.segments = _discover_json_dvr_sequence_segments(stream, headers=headers, request_timeout=request_timeout, retries=retries)

    versions = None

    def part(*args, **kwargs):
        if gate is not None:
            gate()
        seg = args[0]
        resource = versions.resource(seg) if versions and seg.index != -1 and seg.data is None else None
        if resource is not None:
            with observing_media(seg.url, lambda etag: versions.observe(resource, etag)):
                size = _download_part(*args, **kwargs)
        else:
            size = _download_part(*args, **kwargs)
        runtime = current_download_runtime()
        if runtime is not None and runtime.vod_transfer is not None:
            segment = args[0]
            if size > 0 and segment.index != -1 and segment.data is None and is_url(segment.url):
                runtime.vod_transfer.note_completed((
                    stream.vod_resume_id, segment.index, segment.byte_range,
                    segment.timeline_presentation_time, segment.timeline_time,
                ))
        return size

    urls = _segment_urls(stream)
    _validate_striped_blowfish_input(stream, hls_crypto)
    if resume and not stream.vod_resume_id and not stream.is_live:
        prepare_resume_init(stream, headers or {}, request_timeout)
        if downloader in {"python", "auto"}:
            versions = prepare_media_versions(stream, headers or {}, request_timeout, temp_dir)
        urls = [_verified_init(stream, segment) if segment.index == -1 else segment for segment in urls]
    urls = _apply_json_live_base_fallback(stream, urls, headers=headers, request_timeout=request_timeout)
    urls = _split_single_large_remote_segment(stream, urls, headers=headers, hls_crypto=hls_crypto, request_timeout=request_timeout)
    start = time.monotonic()
    completed = 0
    downloaded_bytes = 0
    total_bytes = _known_segments_total_bytes(urls)
    if total_bytes is None and len(urls) == 1 and stream.size_bytes:
        total_bytes = stream.size_bytes
    runtime = current_download_runtime()
    limiter = (
        RateLimiter(
            max_speed,
            runtime_limit_getter=(lambda: runtime.speed_limit_bps) if runtime is not None else None,
        )
        if (max_speed or runtime is not None)
        else None
    )
    transport_cipher = transport_cipher_context(stream)
    if transport_cipher and not assemble_output:
        raise DownloadError("Transport cipher decryption requires assembled output", url=stream.url)
    if transport_cipher:
        downloader = "python"
    elif downloader == "auto":
        downloader = "python"
    prefer_curl = _should_prefer_curl(stream)
    if host_limiter is None:
        host_max_parallel, host_initial_parallel = _host_parallelism_limits(stream, urls, workers)
        host_limiter = _HostAdaptiveLimiter(
            max_parallel=host_max_parallel,
            initial_parallel=host_initial_parallel,
            diagnostic=diagnostic,
        )
    _emit_progress(progress, stream, completed, len(urls), downloaded_bytes, total_bytes, start)

    if downloader == "aria2c":
        temp_root = _resume_temp_dir(stream, output_path, temp_dir, urls) if resume else _transient_temp_dir(output_path, temp_dir, "aria2")
        sections: list[Path] = []
        try:
            temp_root.mkdir(parents=True, exist_ok=True)
            _prepare_resume_parts(temp_root, stream, output_path, urls, resume=resume)
            _download_with_aria2c(
                urls,
                output_path,
                headers=headers,
                workers=workers,
                temp_dir=temp_root,
                retries=retries,
                max_speed=max_speed,
                request_timeout=request_timeout,
                gate=gate,
                assemble_output=assemble_output,
                check_segments_count=check_segments_count,
                strip_leading_id3=_is_packed_hls_audio_stream(stream),
            )
        except (OSError, subprocess.CalledProcessError, RuntimeError) as exc:
            if not (keep_temp or resume) and temp_root.exists():
                shutil.rmtree(windows_long_path(temp_root), ignore_errors=True)
            if isinstance(exc, DownloadCancelled):
                raise
            raise DownloadError(f"aria2c download failed: {_error_text(exc)}") from exc
        part_paths = [temp_root / f"{index:08d}.part" for index in range(len(urls))]
        size = output_path.stat().st_size if assemble_output and output_path.exists() else _downloaded_part_paths_size(part_paths)
        sections = _write_section_outputs(output_path, part_paths, urls)
        _emit_progress(progress, stream, len(urls), len(urls), size, size, start, done=True)
        if not (keep_temp or resume or sections) and temp_root.exists():
            shutil.rmtree(windows_long_path(temp_root), ignore_errors=True)
        return DownloadResult(stream=stream, path=output_path, temp_dir=temp_root if keep_temp or resume or sections else None, sections=sections or None, parts=part_paths)
    if downloader != "python":
        raise DownloadError(f"Unsupported downloader: {downloader}")

    if len(urls) == 1 and not resume:
        progress_bytes = _part_progress_callback(progress, stream, len(urls), total_bytes, start)
        size = part(
            urls[0],
            output_path,
            headers,
            retries,
            limiter,
            hls_crypto,
            request_timeout,
            prefer_curl,
            progress_bytes=progress_bytes,
            host_limiter=host_limiter,
        )
        _strip_leading_id3_in_place(stream, output_path)
        _decrypt_transport_cipher_output(stream, output_path, hls_crypto=hls_crypto)
        final_size = output_path.stat().st_size if output_path.exists() else size
        _emit_progress(progress, stream, 1, 1, final_size, final_size, start, done=True)
        return DownloadResult(stream=stream, path=output_path)

    if len(urls) == 1:
        temp_root = _resume_temp_dir(stream, output_path, temp_dir, urls) if resume else _transient_temp_dir(output_path, temp_dir, "parts")
        sections: list[Path] = []
        part_paths = [temp_root / "00000000.part"]
        preserve_parts = keep_temp or not assemble_output
        try:
            temp_root.mkdir(parents=True, exist_ok=True)
            _prepare_resume_parts(temp_root, stream, output_path, urls, resume=resume)
            progress_bytes = _part_progress_callback(progress, stream, len(urls), total_bytes, start)
            cached_size = _cached_part_size(part_paths[0], urls[0]) if resume else None
            if cached_size is not None:
                completed = 1
                if progress_bytes is None:
                    downloaded_bytes = cached_size
                else:
                    progress_bytes.add_cached(cached_size)
                    progress_bytes.set_completed(completed)
                    downloaded_bytes = progress_bytes.total
                _emit_progress(progress, stream, completed, len(urls), downloaded_bytes, total_bytes, start)
            else:
                size = part(
                    urls[0],
                    part_paths[0],
                    headers,
                    retries,
                    limiter,
                    hls_crypto,
                    request_timeout,
                    prefer_curl,
                    progress_bytes=progress_bytes,
                    host_limiter=host_limiter,
                )
                completed = 1
                if progress_bytes:
                    progress_bytes.set_completed(completed)
                downloaded_bytes = progress_bytes.total if progress_bytes is not None else size
                _emit_progress(progress, stream, completed, len(urls), downloaded_bytes, total_bytes, start)
            if assemble_output:
                strip_id3 = _is_packed_hls_audio_stream(stream)
                with output_path.open("wb") as output:
                    _copy_stream_part_to_output(part_paths[0], output, segment=urls[0], strip_leading_id3=strip_id3)
                _decrypt_transport_cipher_output(stream, output_path, hls_crypto=hls_crypto)
                final_size = output_path.stat().st_size
            else:
                final_size = _downloaded_part_paths_size(part_paths)
            _emit_progress(progress, stream, 1, 1, final_size, final_size, start, done=True)
            if preserve_parts:
                return DownloadResult(stream=stream, path=output_path, temp_dir=temp_root, parts=part_paths)
        finally:
            if not (preserve_parts or resume or sections) and temp_root.exists():
                shutil.rmtree(windows_long_path(temp_root), ignore_errors=True)
        return DownloadResult(stream=stream, path=output_path, temp_dir=temp_root if resume or preserve_parts else None, parts=part_paths)

    temp_root = _resume_temp_dir(stream, output_path, temp_dir, urls) if resume else _transient_temp_dir(output_path, temp_dir, "parts")
    sections: list[Path] = []
    preserve_parts = keep_temp or not assemble_output
    try:
        temp_root.mkdir(parents=True, exist_ok=True)
        _prepare_resume_parts(temp_root, stream, output_path, urls, resume=resume)
        part_paths: list[Path] = [temp_root / f"{index:08d}.part" for index in range(len(urls))]
        progress_bytes = _part_progress_callback(progress, stream, len(urls), total_bytes, start)
        pool = DownloaderThreadPoolExecutor(max_workers=max(1, workers))
        pool_wait = True
        futures = {}
        try:
            if retries > 1 and _should_hedge_segment_downloads(stream, urls, workers):
                completed, downloaded_bytes = _download_parts_with_hedging(
                    urls=urls,
                    part_paths=part_paths,
                    headers=headers,
                    retries=retries,
                    limiter=limiter,
                    hls_crypto=hls_crypto,
                    request_timeout=request_timeout,
                    prefer_curl=prefer_curl,
                    host_limiter=host_limiter,
                    pool=pool,
                    progress=progress,
                    progress_bytes=progress_bytes,
                    stream=stream,
                    total_bytes=total_bytes,
                    start=start,
                    completed=completed,
                    downloaded_bytes=downloaded_bytes,
                    download_part=part,
                )
                pool_wait = False
            else:
                # Reserve the last attempt for serialized recovery instead of
                # starting a second retry budget after a parallel failure.
                serial_recovery = workers > 1 and retries > 1
                parallel_attempts = retries - int(serial_recovery)
                for index, segment in enumerate(urls):
                    cached_size = _cached_part_size(part_paths[index], segment)
                    if cached_size is not None:
                        completed += 1
                        if progress_bytes is None:
                            downloaded_bytes += cached_size
                        else:
                            progress_bytes.add_cached(cached_size)
                            progress_bytes.set_completed(completed)
                            downloaded_bytes = progress_bytes.total
                        _emit_progress(progress, stream, completed, len(urls), downloaded_bytes, total_bytes, start)
                        continue
                    if gate is not None:
                        gate()
                    futures[
                        pool.submit(
                            part,
                            segment,
                            part_paths[index],
                            headers,
                            parallel_attempts,
                            limiter,
                            hls_crypto,
                            request_timeout,
                            prefer_curl,
                            progress_bytes=progress_bytes,
                            host_limiter=host_limiter,
                        )
                    ] = index
                for future in as_completed(futures):
                    index = futures[future]
                    try:
                        size = future.result()
                    except DownloadError as exc:
                        segment = urls[index]
                        if serial_recovery and _should_retry_failed_parallel_part_serially(segment, exc):
                            size = _retry_failed_parallel_part_serially(
                                segment,
                                part_paths[index],
                                headers,
                                limiter,
                                hls_crypto,
                                request_timeout,
                                prefer_curl,
                                progress_bytes,
                                host_limiter,
                                gate=gate,
                                fetch=part,
                            )
                        else:
                            raise
                    except DownloadCancelled:
                        raise
                    except Exception as exc:
                        segment = urls[index]
                        raise DownloadError(
                            f"Failed to download segment {_segment_label(segment)}: {_error_text(exc)}",
                            url=segment.url,
                        ) from exc
                    completed += 1
                    if progress_bytes is None:
                        downloaded_bytes += size
                    else:
                        progress_bytes.set_completed(completed)
                        downloaded_bytes = progress_bytes.total
                    _emit_progress(progress, stream, completed, len(urls), downloaded_bytes, total_bytes, start)
        except KeyboardInterrupt:
            for future in futures:
                future.cancel()
            _shutdown_pool(pool)
            raise
        except BaseException:
            for future in futures:
                future.cancel()
            _shutdown_pool(pool)
            raise
        else:
            pool.shutdown(wait=pool_wait, cancel_futures=not pool_wait)

        if check_segments_count:
            _check_downloaded_parts_count(part_paths, len(urls))
        part_paths = _split_json_dvr_inline_init_parts(stream, urls, part_paths)
        if len(part_paths) != len(urls):
            urls = _segment_urls(stream)
        if assemble_output:
            strip_id3 = _is_packed_hls_audio_stream(stream)
            with output_path.open("wb") as output:
                for part_path, segment in zip(part_paths, urls, strict=False):
                    _copy_stream_part_to_output(part_path, output, segment=segment, strip_leading_id3=strip_id3)
            _decrypt_transport_cipher_output(stream, output_path, hls_crypto=hls_crypto)
            sections = _write_section_outputs(output_path, part_paths, urls)
            final_size = output_path.stat().st_size
        else:
            final_size = _downloaded_part_paths_size(part_paths)
            sections = _write_section_outputs(output_path, part_paths, urls)
        _emit_progress(progress, stream, len(urls), len(urls), final_size, final_size, start, done=True)
        if preserve_parts:
            return DownloadResult(stream=stream, path=output_path, temp_dir=temp_root, sections=sections or None, parts=part_paths)
    finally:
        if not (preserve_parts or resume or sections) and temp_root.exists():
            shutil.rmtree(windows_long_path(temp_root), ignore_errors=True)
    return DownloadResult(stream=stream, path=output_path, temp_dir=temp_root if preserve_parts or resume or sections else None, sections=sections or None, parts=part_paths)


def _segment_urls(stream: StreamInfo) -> list[SegmentInfo]:
    if stream.segments:
        return list(stream.segments)
    return [SegmentInfo(url=stream.url, duration=stream.duration, index=0)]


def _validate_striped_blowfish_input(stream: StreamInfo, hls_crypto: HlsCrypto | None) -> None:
    if hls_crypto and _hls_method(hls_crypto.method) == "NONE":
        return
    segments = _segment_urls(stream)
    methods = {_hls_method(stream.encryption_scheme)}
    methods.update(_hls_method(segment.encryption_scheme) for segment in segments)
    if hls_crypto:
        methods.add(_hls_method(hls_crypto.method))
    if "BF_CBC_STRIPE" not in methods:
        return
    if stream.is_live or len(segments) != 1 or segments[0].byte_range is not None:
        raise DownloadError("BF_CBC_STRIPE requires one complete file; live, multipart and byte-range inputs are not supported.", url=stream.url)


def _decrypt_transport_cipher_output(
    stream: StreamInfo,
    output_path: Path,
    *,
    hls_crypto: HlsCrypto | None = None,
) -> None:
    if hls_crypto is not None and _hls_method(hls_crypto.method) == "NONE":
        return
    context = transport_cipher_context(stream)
    if context is None:
        return
    decrypt_transport_cipher_file(
        output_path,
        str(context["key"]),
        str(context["iv"]),
        cipher=str(context["cipher"]),
        codec=str(context.get("codec") or ""),
    )


def _copy_stream_part_to_output(
    path: Path,
    output,
    *,
    segment: SegmentInfo | None = None,
    strip_leading_id3: bool = False,
) -> None:
    if segment is not None and segment.index == -1 and copy_gzip_mp4_init(path, output):
        return
    _copy_file_to_output(path, output, strip_leading_id3=strip_leading_id3)


def _downloaded_part_paths_size(part_paths: list[Path]) -> int:
    total = 0
    for path in part_paths:
        try:
            total += path.stat().st_size
        except OSError:
            continue
    return total


def _split_json_dvr_inline_init_parts(stream: StreamInfo, segments: list[SegmentInfo], part_paths: list[Path]) -> list[Path]:
    if not _json_dvr_uses_inline_init_media(stream):
        return part_paths
    if not segments or not part_paths or any(segment.index == -1 for segment in segments):
        return part_paths
    first_part = part_paths[0]
    if not first_part.exists():
        return part_paths
    init_part = first_part.with_name(f"{first_part.stem}.init{first_part.suffix}")
    media_part = first_part.with_name(f"{first_part.stem}.media{first_part.suffix}")
    try:
        init_path, media_path = split_fragmented_mp4_init_media(first_part, init_part, media_part)
    except (OSError, ValueError):
        init_part.unlink(missing_ok=True)
        media_part.unlink(missing_ok=True)
        return part_paths
    if init_path is None:
        media_part.unlink(missing_ok=True)
        return part_paths
    first_part.unlink(missing_ok=True)
    init_segment = replace(
        segments[0],
        index=-1,
        duration=None,
        byte_range=None,
    )
    stream.segments = [init_segment, *segments]
    return [init_path, media_path, *part_paths[1:]]


def _json_dvr_uses_inline_init_media(stream: StreamInfo) -> bool:
    if not _is_json_dvr_sequence_stream(stream):
        return False
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    raw = extra.get("raw")
    if not isinstance(raw, dict):
        return False
    source = str(raw.get("init_range_source") or raw.get("initRangeSource") or "").strip().lower()
    if source != "live_byte_range_fallback":
        return False
    text = " ".join(str(raw.get(key) or "") for key in ("mime_type", "mimeType", "codec", "codecs")).lower()
    return "mp4" in text or not text


def _apply_json_live_base_fallback(
    stream: StreamInfo,
    segments: list[SegmentInfo],
    headers: dict[str, str] | None = None,
    request_timeout: int = 30,
) -> list[SegmentInfo]:
    if stream.extra.get("range_redirect_url"):
        return segments
    bases = _json_live_all_urls(stream)
    if stream.manifest_type != "json" or len(bases) <= 1 or len(segments) <= 1:
        return segments
    probe_segment = next((segment for segment in segments if segment.index != -1 and is_url(segment.url)), None)
    if not probe_segment:
        return segments

    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    for base in bases:
        candidate = _json_live_rebase_segment_url(stream.url, probe_segment.url, base)
        if candidate in seen:
            continue
        seen.add(candidate)
        candidates.append((base, candidate))
    if len(candidates) <= 1:
        return segments

    probe_timeout = max(2, min(3, int(request_timeout or 30)))
    pool = DownloaderThreadPoolExecutor(max_workers=min(len(candidates), 4))
    future_to_base = {
        pool.submit(_json_live_probe_url, candidate, headers, probe_timeout): base
        for base, candidate in candidates
    }
    chosen_base: str | None = None
    failed_probes: list[tuple[str, _JsonLiveProbeResult]] = []
    pending = set(future_to_base)
    deadline = time.monotonic() + probe_timeout
    try:
        while pending and chosen_base is None:
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0:
                break
            done, pending = wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
            if not done:
                break
            for future in done:
                base = future_to_base[future]
                try:
                    result = future.result()
                    if result.ok:
                        chosen_base = base
                        break
                except Exception:
                    result = _JsonLiveProbeResult(False)
                failed_probes.append((base, result))
    finally:
        _shutdown_pool(pool)
    if chosen_base is None and any(result.netflix_geo_failed for _base, result in failed_probes):
        detail = next((result.error for _base, result in failed_probes if result.netflix_geo_failed and result.error), "Netflix geo check failed")
        raise DownloadError(
            f"No usable Netflix JSON live CDN URL: {detail}. Re-export this JSON using the same network/proxy you will download with."
        )
    if not chosen_base or chosen_base == stream.url:
        return segments
    return [replace(segment, url=_json_live_rebase_segment_url(stream.url, segment.url, chosen_base)) for segment in segments]


def _json_live_all_urls(stream: StreamInfo) -> list[str]:
    values = stream.extra.get("all_urls")
    urls: list[str] = []
    if isinstance(values, list):
        urls.extend(value.strip() for value in values if isinstance(value, str) and value.strip())
    elif isinstance(values, dict):
        urls.extend(value.strip() for value in values.values() if isinstance(value, str) and value.strip())
    if stream.url:
        urls.insert(0, stream.url)
    result: list[str] = []
    seen: set[str] = set()
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        result.append(url)
    return result


def _json_live_rebase_segment_url(current_base: str, segment_url: str, new_base: str) -> str:
    segment = urlparse(segment_url)
    base = urlparse(current_base)
    replacement = urlparse(new_base)
    base_path = base.path.rstrip("/")
    if base_path and segment.path.startswith(f"{base_path}/"):
        suffix = segment.path[len(base_path) :]
    elif base_path and segment.path.rstrip("/") == base_path:
        suffix = ""
    else:
        suffix = f"/{segment.path.rsplit('/', 1)[-1]}"
    replacement_path = replacement.path.rstrip("/")
    path = f"{replacement_path}{suffix}" if replacement_path else suffix
    return urlunparse((replacement.scheme, replacement.netloc, path or "/", "", replacement.query, ""))


def _json_live_probe_url(url: str, headers: dict[str, str] | None, timeout: int) -> _JsonLiveProbeResult:
    request_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity", "Range": "bytes=0-0"}
    request_headers.update(headers or {})
    try:
        with get_global_http_client().request("GET", url, headers=request_headers, timeout=timeout) as response:
            response.read(1)
        return _JsonLiveProbeResult(True)
    except Exception as exc:
        error = _error_text(exc)
        return _JsonLiveProbeResult(False, error=error, netflix_geo_failed="netflix geo check failed" in error.lower())


def _known_segments_total_bytes(segments: list[SegmentInfo]) -> int | None:
    if not segments:
        return None
    total = 0
    for segment in segments:
        if segment.data is not None:
            total += len(segment.data)
            continue
        if segment.byte_range:
            start, end = segment.byte_range
            if end < start:
                return None
            total += end - start + 1
            continue
        return None
    return total


def _split_single_large_remote_segment(
    stream: StreamInfo,
    segments: list[SegmentInfo],
    headers: dict[str, str] | None = None,
    hls_crypto: HlsCrypto | None = None,
    request_timeout: int = 30,
) -> list[SegmentInfo]:
    if stream.is_live or stream.media_type in {"subtitle", "subtitles", "text"} or len(segments) != 1:
        return segments
    if hls_crypto and _hls_method(hls_crypto.method) != "NONE":
        return segments
    if _stream_contains_hls_segment_cipher(stream):
        return segments
    segment = segments[0]
    if segment.data is not None or not is_url(segment.url):
        return segments
    if segment.byte_range and segment.byte_range[0] != 0:
        return segments

    known_size = (segment.byte_range[1] + 1) if segment.byte_range else stream.size_bytes
    segment_url_changed = False
    probe_headers = redirect_headers(segment.url, segment.url, headers or {}, crossed_origin=segment.restrict_request_headers)
    probe_result = _probe_range_support(segment.url, headers=probe_headers, timeout=request_timeout, expected_size=known_size)
    if probe_result.url and (probe_result.url != segment.url or probe_result.crossed_origin):
        segment = replace(
            segment, url=probe_result.url,
            restrict_request_headers=segment.restrict_request_headers or probe_result.crossed_origin,
        )
        segment_url_changed = True
        stream.extra["range_redirect_url"] = probe_result.url
    if not probe_result.supported:
        stream.extra["remote_range_supported"] = False
        if _stream_has_trusted_direct_range_size(stream, segment):
            return [replace(segment, byte_range=None)]
        return [segment] if segment_url_changed else segments
    stream.extra["remote_range_supported"] = True
    ranged_size = probe_result.size
    size = ranged_size or known_size
    if ranged_size:
        stream.size_bytes = ranged_size
        stream.extra["remote_content_length_probed"] = True
    split_size = _single_file_split_size(stream, segment)
    split_threshold = _single_file_split_threshold(stream, segment)
    if not size or size < split_threshold:
        return [segment] if segment_url_changed else segments

    duration = segment.duration if segment.duration is not None else stream.duration
    split_segments: list[SegmentInfo] = []
    start = 0
    index = 0
    while start < size:
        end = min(size - 1, start + split_size - 1)
        part_duration = None
        if duration:
            part_duration = duration * ((end - start + 1) / size)
        split_segments.append(
            SegmentInfo(
                url=segment.url,
                duration=part_duration,
                index=index,
                byte_range=(start, end),
                encrypted=segment.encrypted,
                encryption_scheme=segment.encryption_scheme,
                key_id=segment.key_id,
                key_uri=segment.key_uri,
                key_iv=segment.key_iv,
                program_date_time=segment.program_date_time,
                timeline_time=segment.timeline_time,
                timeline_presentation_time=segment.timeline_presentation_time,
                restrict_request_headers=segment.restrict_request_headers,
            )
        )
        index += 1
        start = end + 1
    return split_segments or segments


def _stream_has_trusted_direct_range_size(stream: StreamInfo, segment: SegmentInfo) -> bool:
    return stream.manifest_type == "json" and bool(segment.byte_range and segment.byte_range[0] == 0 and stream.size_bytes)


def _single_file_split_size(stream: StreamInfo, segment: SegmentInfo) -> int:
    if _stream_has_trusted_direct_range_size(stream, segment):
        return _JSON_DIRECT_SINGLE_FILE_SPLIT_SIZE
    return _LARGE_SINGLE_FILE_SPLIT_SIZE


def _single_file_split_threshold(stream: StreamInfo, segment: SegmentInfo) -> int:
    split_size = _single_file_split_size(stream, segment)
    if _stream_has_trusted_direct_range_size(stream, segment):
        return split_size + 1
    return max(split_size + 1, _LARGE_SINGLE_FILE_SPLIT_THRESHOLD)


def _initial_host_parallelism(stream: StreamInfo, segments: list[SegmentInfo], workers: int) -> int:
    worker_count = max(1, int(workers or 1))
    if _is_single_file_range_download(stream, segments):
        return min(worker_count, 4)
    return worker_count


def _host_parallelism_limits(stream: StreamInfo, segments: list[SegmentInfo], workers: int) -> tuple[int, int]:
    worker_count = max(1, int(workers or 1))
    return worker_count, _initial_host_parallelism(stream, segments, worker_count)


def _is_single_file_range_download(stream: StreamInfo, segments: list[SegmentInfo]) -> bool:
    if len(segments) <= 1:
        return False
    urls = {segment.url for segment in segments if segment.url}
    return len(urls) == 1 and all(segment.byte_range for segment in segments)


def _is_json_single_file_range_download(stream: StreamInfo, segments: list[SegmentInfo]) -> bool:
    if stream.manifest_type != "json" or len(segments) <= 1:
        return False
    return _is_single_file_range_download(stream, segments)


def _discover_json_dvr_sequence_segments(
    stream: StreamInfo,
    *,
    headers: dict[str, str] | None,
    request_timeout: int,
    retries: int = 3,
) -> list[SegmentInfo]:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    start = _int_extra(extra, "json_dvr_sequence_start")
    if start is None:
        raise DownloadError("DVR sequence stream is missing min_sq.", url=stream.url)
    reliable_end = _int_extra(extra, "json_dvr_sequence_end")
    if reliable_end is not None and reliable_end >= start:
        end = reliable_end
    else:
        end = _probe_json_dvr_sequence_end(stream, start, headers=headers, request_timeout=request_timeout)
    if end < start:
        raise DownloadError("DVR sequence stream has no available media segments.", url=stream.url)
    duration = _float_extra(extra, "json_dvr_segment_duration")
    segments: list[SegmentInfo] = []
    init_segment = _json_dvr_init_segment(stream)
    if init_segment is not None:
        segments.append(init_segment)
    segments.extend(_json_dvr_sequence_segment(stream, sequence, duration=duration) for sequence in range(start, end + 1))
    return segments


def _align_sabr_dvr_group_first_media_sequence(
    streams: list[StreamInfo],
    *,
    headers: dict[str, str] | None,
    request_timeout: int,
    retries: int,
) -> None:
    if not streams or not all(_is_sabr_dvr_vod_stream(stream) for stream in streams):
        return
    starts = [_dvr_sequence_start(stream) for stream in streams]
    if any(start is None for start in starts):
        return
    actual_starts: list[int] = []
    for stream, current_start in zip(streams, starts, strict=False):
        if current_start is None:
            continue
        try:
            actual_start = probe_sabr_ump_dvr_first_media_sequence(
                stream,
                headers=headers,
                request_timeout=request_timeout,
                retries=retries,
            )
        except (DownloadError, SabrUmpError, HttpClientError, OSError, ValueError):
            continue
        if actual_start is not None and actual_start >= current_start:
            actual_starts.append(int(actual_start))
    if not actual_starts:
        return
    aligned_start = max(max(int(start) for start in starts if start is not None), max(actual_starts))
    for stream in streams:
        _set_dvr_sequence_start(stream, aligned_start)


def _probe_stream_dvr_sequence_window(
    stream: StreamInfo,
    *,
    headers: dict[str, str] | None,
    request_timeout: int,
    retries: int,
    remember: bool = True,
) -> tuple[int, int] | None:
    if _is_sabr_dvr_vod_stream(stream):
        return probe_sabr_ump_dvr_sequence_window(stream, headers=headers, request_timeout=request_timeout, retries=retries)
    if _is_json_dvr_sequence_stream(stream):
        extra = stream.extra if isinstance(stream.extra, dict) else {}
        start = _int_extra(extra, "json_dvr_sequence_start")
        if start is None:
            return None
        reliable_end = _int_extra(extra, "json_dvr_sequence_end")
        end = reliable_end if reliable_end is not None and reliable_end >= start else _probe_json_dvr_sequence_end(
            stream,
            start,
            headers=headers,
            request_timeout=request_timeout,
        )
        if end < start:
            return None
        if remember:
            _remember_dvr_sequence_window(stream, start, end)
        return start, end
    return None


def _apply_cached_dvr_sequence_window(stream: StreamInfo) -> None:
    start = _dvr_sequence_start(stream)
    if start is None or _declared_dvr_end(stream) is not None:
        return
    key = _dvr_sequence_group_key(stream)
    caches = _delivery_caches() if key is not None else None
    if caches is None:
        return
    with caches.lock:
        window = caches.dvr.get(key)
    if window is None:
        return
    _set_dvr_sequence_window(stream, max(start, window[0]), window[1])


def _declared_dvr_end(stream: StreamInfo) -> int | None:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    return _int_extra(extra, _dvr_sequence_end_key(stream))


def _remember_dvr_sequence_window(stream: StreamInfo, start: int, end: int) -> None:
    key = _dvr_sequence_group_key(stream)
    if end < start:
        return
    caches = _delivery_caches() if key is not None else None
    if caches is not None:
        with caches.lock:
            caches.dvr[key] = (int(start), int(end))
    _set_dvr_sequence_window(stream, int(start), int(end))


def _set_dvr_sequence_window(stream: StreamInfo, start: int, end: int) -> None:
    if end < start:
        return
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    if not isinstance(stream.extra, dict):
        stream.extra = extra
    if _is_sabr_dvr_vod_stream(stream):
        extra["sabr_dvr_min_sequence"] = int(start)
        extra["sabr_dvr_end_sequence"] = int(end)
    elif _is_json_dvr_sequence_stream(stream):
        extra["json_dvr_sequence_start"] = int(start)
        extra["json_dvr_sequence_end"] = int(end)


def _set_dvr_sequence_start(stream: StreamInfo, start: int) -> None:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    if not isinstance(stream.extra, dict):
        stream.extra = extra
    if _is_sabr_dvr_vod_stream(stream):
        extra["sabr_dvr_min_sequence"] = int(start)
    elif _is_json_dvr_sequence_stream(stream):
        extra["json_dvr_sequence_start"] = int(start)


def _dvr_sequence_group_key(stream: StreamInfo) -> tuple[str, str] | None:
    start = _dvr_sequence_start(stream)
    if start is None:
        return None
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    title_id = str(extra.get("title_id") or "").strip()
    source_id = title_id or _video_id_from_url(stream.url) or _video_id_from_url(stream.original_url)
    if not source_id:
        return None
    if _is_sabr_dvr_vod_stream(stream):
        coordinate_space = "sabr_ump"
    elif _is_json_dvr_sequence_stream(stream):
        coordinate_space = "json"
    else:
        coordinate_space = str(stream.manifest_type or "unknown")
    return source_id, coordinate_space


def _dvr_group_has_mismatched_starts(streams: list[StreamInfo]) -> bool:
    starts = {_dvr_sequence_start(stream) for stream in streams}
    starts.discard(None)
    return len(starts) > 1


def _dvr_sequence_start(stream: StreamInfo) -> int | None:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    if _is_sabr_dvr_vod_stream(stream):
        return _int_extra(extra, "sabr_dvr_min_sequence")
    if _is_json_dvr_sequence_stream(stream):
        return _int_extra(extra, "json_dvr_sequence_start")
    return None


def _dvr_sequence_end_key(stream: StreamInfo) -> str:
    return "sabr_dvr_end_sequence" if _is_sabr_dvr_vod_stream(stream) else "json_dvr_sequence_end"


def _video_id_from_url(url: str) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    value = params.get("id")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _probe_json_dvr_sequence_end(
    stream: StreamInfo,
    start: int,
    *,
    headers: dict[str, str] | None,
    request_timeout: int,
) -> int:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    probe_timeout = max(0.8, min(1.25, float(request_timeout or 30)))
    confirm_timeout = max(probe_timeout, min(5.0, max(1.0, float(request_timeout or 30) / 4.0)))
    confirmed_misses: set[int] = set()
    availability: dict[int, bool] = {}

    def available(sequence: int) -> bool:
        if sequence not in availability:
            is_available = _json_dvr_sequence_available(stream, sequence, headers=headers, timeout=probe_timeout)
            if not is_available and sequence not in confirmed_misses and confirm_timeout > probe_timeout:
                confirmed_misses.add(sequence)
                is_available = _json_dvr_sequence_available(stream, sequence, headers=headers, timeout=confirm_timeout)
            availability[sequence] = is_available
        return availability[sequence]

    if not available(start):
        raise DownloadError(f"DVR sequence {start} is not available.", url=stream.url)

    lower = start
    hint = _int_extra(extra, "json_dvr_sequence_end_hint")
    if hint is not None and hint >= start and available(hint):
        lower = hint

    step = max(1, lower - start + 1)
    max_count = _int_extra(extra, "json_dvr_sequence_max_count")
    if max_count is None:
        duration = _float_extra(extra, "json_dvr_duration_seconds")
        segment_duration = _float_extra(extra, "json_dvr_segment_duration") or 5.0
        if duration is not None and duration > 0 and segment_duration > 0:
            max_count = max(1, int(math.ceil(duration / segment_duration)) + 12)
    max_probe_span = max(1, _int_extra(extra, "json_dvr_sequence_max_probe_span") or 20000)
    if max_count is not None and max_count > 0:
        max_probe_span = min(max_probe_span, max(1, max_count - 1))
    max_sequence = start + max_probe_span
    high = lower + step
    while high <= max_sequence and available(high):
        lower = high
        step *= 2
        high = lower + step

    if high > max_sequence:
        high = max_sequence + 1
        if max_sequence > lower and available(max_sequence):
            return max_sequence

    lo = lower + 1
    hi = high - 1
    end = lower
    while lo <= hi:
        mid = (lo + hi) // 2
        if available(mid):
            end = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return end


def _json_dvr_sequence_available(
    stream: StreamInfo,
    sequence: int,
    *,
    headers: dict[str, str] | None,
    timeout: int,
) -> bool:
    segment = _json_dvr_sequence_segment(stream, sequence, duration=None)
    request_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity", "Range": "bytes=0-0"}
    request_headers.update(headers or {})
    current_url = segment.url
    redirect_chain: list[str] = []
    try:
        for _ in range(5):
            with get_global_http_client().request("GET", current_url, headers=request_headers, timeout=timeout) as response:
                response_url = getattr(response, "url", current_url)
                redirect_url, data = _json_dvr_probe_response(response, response_url)
                if redirect_url:
                    if redirect_url in redirect_chain:
                        return False
                    redirect_chain.append(redirect_url)
                    request_headers = _handoff_headers(current_url, redirect_url, request_headers, response)
                    current_url = redirect_url
                    continue
                return _json_dvr_probe_has_media(response, data)
        return False
    except (TimeoutError, URLError, OSError, http.client.HTTPException) as exc:
        if _is_timeout_like_error(exc):
            return False
        raise DownloadError(f"Failed to probe DVR sequence {sequence}: {_error_text(exc)}", url=current_url) from exc
    except HttpClientError as exc:
        if _is_missing_http_error(exc) or _is_timeout_like_error(exc):
            return False
        raise DownloadError(f"Failed to probe DVR sequence {sequence}: {_error_text(exc)}", url=current_url) from exc


def _json_dvr_probe_response(response, base_url: str) -> tuple[str | None, bytes]:
    response_headers = getattr(response, "headers", {}) or {}
    status = int(getattr(response, "status", 200) or 200)
    content_type = _header_value(response_headers, "Content-Type").lower()
    content_length = _header_content_length(response_headers)
    if status == 206 and ("text/" not in content_type and "url" not in content_type):
        return None, response.read(32)
    if content_type and "text/" not in content_type and "url" not in content_type:
        return None, response.read(32)
    if content_length is not None and content_length > 8192:
        return None, response.read(32)
    data = response.read(8193)
    if data.lstrip().startswith((b"http://", b"https://")):
        redirect_url = _text_url_redirect_from_bytes(data, response_headers, base_url=base_url)
        if redirect_url:
            return redirect_url, b""
    return None, data[:32]


def _json_dvr_probe_has_media(response, data: bytes) -> bool:
    if not data:
        return False
    response_headers = getattr(response, "headers", {}) or {}
    status = int(getattr(response, "status", 200) or 200)
    content_type = _header_value(response_headers, "Content-Type").lower()
    if content_type.startswith(("video/", "audio/")):
        return True
    if content_type in {"application/octet-stream", "binary/octet-stream"}:
        return True
    if status == 206 and "text/" not in content_type:
        return True
    if not content_type:
        return True
    return _looks_like_media_bytes(data)


def _looks_like_media_bytes(data: bytes) -> bool:
    if len(data) >= 8 and data[4:8] in _MP4_TOP_LEVEL_BOXES:
        return True
    if data.startswith((bytes.fromhex("1a45dfa3"), bytes.fromhex("1f43b675"))):
        return True
    return bool(data and data[0] == 0x47)


def _json_dvr_sequence_segment(stream: StreamInfo, sequence: int, *, duration: float | None) -> SegmentInfo:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    key_id = extra.get("key_id") if isinstance(extra.get("key_id"), str) else None
    return SegmentInfo(
        url=_url_with_query_value(stream.url, "sq", str(int(sequence))),
        duration=duration,
        index=int(sequence),
        encrypted=stream.encrypted,
        encryption_scheme=stream.encryption_scheme,
        key_id=key_id,
    )


def _json_dvr_init_segment(stream: StreamInfo) -> SegmentInfo | None:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    raw = extra.get("raw")
    if not isinstance(raw, dict):
        return None
    if str(raw.get("init_range_source") or raw.get("initRangeSource") or "").strip().lower() == "live_byte_range_fallback":
        return None
    init_range = _parse_json_byte_range(
        raw.get("init_range")
        or raw.get("initRange")
        or raw.get("initialization_range")
        or raw.get("initializationRange")
    )
    if init_range is None:
        return None
    key_id = extra.get("key_id") if isinstance(extra.get("key_id"), str) else None
    return SegmentInfo(
        url=stream.url,
        index=-1,
        byte_range=init_range,
        encrypted=stream.encrypted,
        encryption_scheme=stream.encryption_scheme,
        key_id=key_id,
    )


def _url_with_query_value(url: str, key: str, value: str) -> str:
    parsed = urlparse(url)
    params = [(name, item) for name, item in parse_qsl(parsed.query, keep_blank_values=True) if name != key]
    params.append((key, value))
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, urlencode(params), parsed.fragment))


def _int_extra(extra: dict[str, object], key: str) -> int | None:
    value = extra.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _float_extra(extra: dict[str, object], key: str) -> float | None:
    value = extra.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _parse_json_byte_range(value: object) -> tuple[int, int] | None:
    if isinstance(value, dict):
        start = _int_value(value.get("start"))
        end = _int_value(value.get("end"))
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        start = _int_value(value[0])
        end = _int_value(value[1])
    elif isinstance(value, str) and "-" in value:
        left, right = value.split("-", 1)
        start = _int_value(left)
        end = _int_value(right)
    else:
        return None
    if start is None or end is None or end < start:
        return None
    return start, end


def _int_value(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _is_timeout_like_error(exc: BaseException | None) -> bool:
    text = _error_text(exc).lower()
    return "timed out" in text or "timeout" in text


def probe_remote_stream_size(
    stream: StreamInfo,
    headers: dict[str, str] | None = None,
    request_timeout: int = 30,
) -> int | None:
    if stream.is_live or stream.media_type in {"subtitle", "subtitles", "text"} or len(stream.segments) != 1:
        return None
    segment = stream.segments[0]
    if segment.data is not None or not is_url(segment.url):
        return None
    if segment.byte_range:
        size = segment.byte_range[1] - segment.byte_range[0] + 1
    else:
        size = _probe_range_size(segment.url, headers=headers, timeout=request_timeout)
    if size and size > 0:
        stream.size_bytes = size
        stream.extra["remote_content_length_probed"] = True
        return size
    return None


def prepare_remote_stream_download_plan(
    stream: StreamInfo,
    headers: dict[str, str] | None = None,
    hls_crypto: HlsCrypto | None = None,
    request_timeout: int = 30,
) -> list[SegmentInfo]:
    planned = _split_single_large_remote_segment(
        stream,
        list(stream.segments),
        headers=headers,
        hls_crypto=hls_crypto,
        request_timeout=request_timeout,
    )
    if planned and planned != stream.segments:
        stream.segments = planned
    return planned


def fetch_segment_probe_bytes(
    segment: SegmentInfo,
    headers: dict[str, str] | None = None,
    request_timeout: int = 30,
) -> bytes:
    if segment.byte_range and is_url(segment.url):
        return _fetch_probe_range_bytes(segment.url, segment.byte_range, headers=headers, request_timeout=request_timeout)
    return _fetch_bytes(segment, headers=headers, retries=1, request_timeout=request_timeout)


def _fetch_probe_range_bytes(
    url: str,
    byte_range: tuple[int, int],
    headers: dict[str, str] | None = None,
    request_timeout: int = 30,
    redirects_remaining: int = 2,
) -> bytes:
    start, end = byte_range
    request_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"}
    request_headers.update(headers or {})
    request_headers["Range"] = f"bytes={start}-{end}"
    try:
        with get_global_http_client().request("GET", url, headers=request_headers, timeout=request_timeout) as response:
            if response.status == 206:
                return response.read()
            redirect_url = _text_url_redirect_from_response(response)
            if redirect_url and redirects_remaining > 0:
                safe_headers = _handoff_headers(url, redirect_url, request_headers, response)
                return _fetch_probe_range_bytes(redirect_url, byte_range, headers=safe_headers, request_timeout=request_timeout, redirects_remaining=redirects_remaining - 1)
    except Exception as exc:
        raise DownloadError(f"Failed to fetch init range {start}-{end}: {_error_text(exc)}", url=url) from exc
    raise DownloadError(f"Range probe {start}-{end} was not honored.", url=url)


def _probe_range_size(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> int | None:
    result = _probe_range_support(url, headers=headers, timeout=timeout)
    return result.size if result.supported else None


def _probe_range_support(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
    expected_size: int | None = None,
    redirects_remaining: int = 2,
) -> _RangeProbeResult:
    request_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"}
    request_headers.update(headers or {})
    range_headers = dict(request_headers)
    range_headers["Range"] = "bytes=0-0"
    try:
        with get_global_http_client().request("GET", url, headers=range_headers, timeout=timeout) as response:
            if response.status == 206:
                response.read(1)
                return _RangeProbeResult(True, _content_range_total(response.get_header("Content-Range")) or expected_size, url)
            redirect_url = _text_url_redirect_from_response(response)
            if redirect_url and redirects_remaining > 0:
                crossed = bool(getattr(response, "crossed_origin", False)) or not same_origin(url, redirect_url)
                safe_headers = _handoff_headers(url, redirect_url, request_headers, response)
                nested = _probe_range_support(redirect_url, headers=safe_headers, timeout=timeout, expected_size=expected_size, redirects_remaining=redirects_remaining - 1)
                return replace(nested, url=nested.url or redirect_url, crossed_origin=crossed or nested.crossed_origin)
    except Exception:
        return _RangeProbeResult(False)
    return _RangeProbeResult(False)


def _content_range_total(value: str | None) -> int | None:
    if not value or "/" not in value:
        return None
    total = value.rsplit("/", 1)[-1].strip()
    return int(total) if total.isdigit() else None


def _text_url_redirect_from_response(response) -> str | None:
    if _header_content_length(response.headers) is not None and _header_content_length(response.headers) > 8192:
        return None
    data = response.read(8193)
    return _text_url_redirect_from_bytes(data, response.headers, base_url=getattr(response, "url", ""))


def _handoff_headers(source: str, target: str, headers: dict[str, str], response) -> dict[str, str]:
    return redirect_headers(source, target, headers, crossed_origin=bool(getattr(response, "crossed_origin", False)))


def _text_url_redirect_from_bytes(data: bytes, headers: dict[str, str] | None = None, *, base_url: str = "") -> str | None:
    if len(data) > 8192:
        return None
    headers = headers or {}
    content_type = _header_value(headers, "Content-Type").lower()
    content_length = _header_content_length(headers)
    if content_length is not None and content_length > 8192:
        return None
    stripped = data.lstrip()
    looks_like_url = stripped.startswith((b"http://", b"https://"))
    if content_type and "text/" not in content_type and "url" not in content_type and not looks_like_url:
        return None
    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    # A URL handoff is a single URL, not the first line of a subtitle,
    # manifest, HTML error page, or other short text response.
    if not text or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in text):
        return None
    if not text.startswith(("http://", "https://", "/")) or "\\" in text:
        return None
    try:
        parsed = urlparse(urljoin(base_url, text))
    except ValueError:
        return None
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
    return None


def _header_content_length(headers) -> int | None:
    value = headers.get("Content-Length") or headers.get("content-length")
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def _header_value(headers: dict[str, str], name: str) -> str:
    lower = name.lower()
    for key, value in headers.items():
        if key.lower() == lower:
            return value
    return ""


def _follow_text_url_redirect(segment: SegmentInfo, redirect_url: str, chain: list[str]) -> SegmentInfo:
    target = urljoin(segment.url, redirect_url)
    if target in chain:
        raise DownloadError("Text URL redirect loop while downloading segment.", url=segment.url)
    chain.append(target)
    if len(chain) > 4:
        raise DownloadError("Text URL redirect chain was too long while downloading segment.", url=segment.url)
    return replace(segment, url=target)


def _segment_may_return_text_url_redirect(segment: SegmentInfo) -> bool:
    if not is_url(segment.url):
        return False
    parsed = urlparse(segment.url)
    host = (parsed.hostname or "").lower()
    if not host.endswith("googlevideo.com"):
        return False
    if not parsed.path.rstrip("/").endswith("/videoplayback"):
        return False
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    return bool(segment.byte_range or params.get("sq"))


def _should_prefer_curl(stream: StreamInfo) -> bool:
    return False


def _should_use_aria2c(stream: StreamInfo, segments: list[SegmentInfo], hls_crypto: HlsCrypto | None = None) -> bool:
    return False


def _stream_uses_segmented_webm_media(stream: StreamInfo) -> bool:
    if stream.manifest_type not in {"dash", "ism", "hls"}:
        return False
    segments = _segment_urls(stream)
    if len(segments) <= 1 and not any(segment.byte_range for segment in segments):
        return False
    return any(is_url(segment.url) for segment in segments)


def _is_live_remote_hls_media(stream: StreamInfo) -> bool:
    if stream.manifest_type != "hls" or not stream.is_live:
        return False
    return _is_live_remote_media(stream)


def _stream_uses_webm_container(stream: StreamInfo) -> bool:
    extension = (stream.extension or "").lower()
    if extension:
        return extension == "webm"
    raw = stream.extra.get("raw") if isinstance(stream.extra, dict) else None
    mime_type = ""
    if isinstance(raw, dict):
        mime_type = str(raw.get("mime_type") or raw.get("mimeType") or "").lower()
    if mime_type:
        return "webm" in mime_type
    codecs = (stream.codecs or "").lower()
    return extension == "webm" or any(token in codecs for token in ("vp9", "vp09", "vp8", "vp08"))


def _is_live_remote_media(stream: StreamInfo) -> bool:
    if not stream.is_live:
        return False
    if stream.media_type in {"subtitle", "subtitles", "text"}:
        return False
    return any(is_url(segment.url) for segment in _segment_urls(stream))


def _stream_contains_hls_segment_cipher(stream: StreamInfo) -> bool:
    candidates = [stream.encryption_scheme]
    candidates.extend(segment.encryption_scheme for segment in _segment_urls(stream))
    methods = {_hls_method(value) for value in candidates}
    if "BF_CBC_STRIPE" in methods:
        return True
    return stream.manifest_type == "hls" and bool(methods & _HLS_SEGMENT_CIPHER_METHODS)


def _write_section_outputs(output_path: Path, part_paths: list[Path], segments: list[SegmentInfo]) -> list[Path]:
    ranges = _init_section_ranges(segments)
    if len(ranges) <= 1:
        return []
    section_dir = bounded_child_path(
        part_paths[0].parent,
        "sections",
        max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
    )
    section_dir.mkdir(parents=True, exist_ok=True)
    suffix = output_path.suffix or ".mp4"
    paths: list[Path] = []
    for section_index, (start, end) in enumerate(ranges, start=1):
        # The parent already identifies the task and track.  Repeating the
        # complete output title here needlessly creates very long Windows
        # paths (and can surface as Errno 2 when the final file is opened).
        section_path = section_dir / f"section_{section_index:03d}{suffix}"
        with section_path.open("wb") as output:
            for part_path, segment in zip(part_paths[start:end], segments[start:end], strict=True):
                _copy_stream_part_to_output(part_path, output, segment=segment)
        paths.append(section_path)
    return paths


def _init_section_ranges(segments: list[SegmentInfo]) -> list[tuple[int, int]]:
    starts = [index for index, segment in enumerate(segments) if segment.index == -1]
    if len(starts) <= 1:
        return [(0, len(segments))] if segments else []
    ranges: list[tuple[int, int]] = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(segments)
        if end > start:
            ranges.append((start, end))
    return ranges


def _default_tmp_root() -> Path:
    return Path(__file__).resolve().parents[2] / "tmp"


def _transient_temp_dir(output_path: Path, temp_dir: str | Path | None, label: str) -> Path:
    root = Path(temp_dir).expanduser() if temp_dir else output_path.parent
    root = safe_temp_root(root, max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT)
    root.mkdir(parents=True, exist_ok=True)
    # This directory is nested below the task/track root.  Keep its readable
    # prefix deliberately short; the output title is already present in the
    # surrounding task metadata and must not consume the Windows path budget.
    prefix = _short_temp_label(output_path.stem, 18)
    return Path(tempfile.mkdtemp(prefix=f"{prefix}_{label}_", dir=str(root)))


def _resume_temp_dir(
    stream: StreamInfo,
    output_path: Path,
    temp_dir: str | Path | None,
    segments: list[SegmentInfo] | None = None,
) -> Path:
    root = Path(temp_dir).expanduser() if temp_dir else _default_tmp_root()
    root = safe_temp_root(root, max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT)
    key = _stream_resume_key(stream, segments=segments)
    if stream.vod_resume_id:
        return bounded_child_path(
            root, f"renew_{stream.vod_resume_id[:12]}_{key[:16]}",
            max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
        )
    label = _safe_name("-".join(part for part in [stream.media_type, stream.resolution, stream.language, str(stream.bandwidth or "")] if part))
    return bounded_child_path(
        root,
        f"{_short_temp_label(label or output_path.stem, 20)}_{key[:16]}",
        max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
    )


def _stream_resume_identity(stream: StreamInfo) -> str:
    """Stable identity used to find parts after a manifest refresh.

    Unlike the full resume key this intentionally excludes the segment list.
    Segment URLs and counts may change between two parses of the same VOD, but
    the canonical manifest/track identity remains the same.  It is only used
    for a conservative directory migration after the exact key was not found.
    """

    payload = {
        "manifest_type": stream.manifest_type,
        "source_version": str(stream.extra.get("source_version") or ""),
        **({"transport": scope} if (scope := transport_fingerprint(stream)) else {}),
        "media_type": stream.media_type,
        "url": _resume_url_key(stream.url),
        "original_url": _resume_url_key(stream.original_url),
        "id": stream.id,
        "group_id": stream.group_id,
        "name": stream.name,
        "language": stream.language,
        "bandwidth": stream.bandwidth,
        "resolution": stream.resolution,
    }
    data = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha1(data).hexdigest()


def _stream_resume_key(stream: StreamInfo, segments: list[SegmentInfo] | None = None) -> str:
    if stream.vod_resume_id:
        urls = segments if segments is not None else _segment_urls(stream)
        return hashlib.sha256(json.dumps(_vod_part_fingerprints(stream, urls)).encode()).hexdigest()
    segment_list = segments if segments is not None else _segment_urls(stream)
    payload = (_RESUME_PARTS_VERSION, _stream_resume_identity(stream), _resume_part_fingerprints(stream, segment_list))
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


_RESUME_PARTS_VERSION = 5

_EPHEMERAL_WORK_DIR_RE = re.compile(r"^\.(.+?)\.[0-9a-f]{12}\.work$")
_TRUNCATED_WORK_DIR_RE = re.compile(r"^\..+_[0-9a-f]{8}\.work$")


def _resume_output_key(output: Path) -> str:
    """Stable target identity that strips per-run random workspace IDs."""
    parts = list(output.parts)
    for idx, part in enumerate(parts[:-1]):
        match = _EPHEMERAL_WORK_DIR_RE.match(part)
        if match:
            parts[idx] = f".{match.group(1)}.work"
        elif _TRUNCATED_WORK_DIR_RE.match(part) and idx + 1 < len(parts) - 1 and parts[idx + 1] == "tracks":
            parts[idx] = ".work"
    return str(Path(*parts)) if parts else str(output)


def _verified_init(stream: StreamInfo, segment: SegmentInfo) -> SegmentInfo:
    if segment.data is None and (cache := _delivery_caches()) is not None:
        with cache.lock:
            entry = cache.inits.get((id(stream), id(segment)))
        if entry is not None and entry[3] is not None:
            return replace(segment, data=entry[3])
    return segment


class _MediaVersions:
    def __init__(self, index: VersionIndex):
        self.index = index
        self.original = index.snapshot()
        self.resources: dict[tuple[str, bool], str] = {}
        self.expected: dict[str, str] = {}
        self.changed: dict[str, str] = {}
        self.lock = threading.Lock()

    def resource(self, seg: SegmentInfo) -> str | None:
        return self.resources.get((seg.url, seg.restrict_request_headers))

    def observe(self, resource: str, etag: str | None) -> None:
        digest = strong_digest(etag)
        with self.lock:
            if expected := self.expected.get(resource):
                if digest != expected:
                    raise RuntimeError("Media changed during transfer; retry to revalidate the resume cache.")
            elif digest:
                if resource not in self.original and self.index.baseline(resource, digest) != digest:
                    raise RuntimeError("Media changed during transfer; retry to revalidate the resume cache.")
                self.expected[resource] = digest


def prepare_media_versions(
    stream: StreamInfo, headers: dict[str, str], timeout: int, temp_dir: str | Path | None,
) -> _MediaVersions | None:
    """Probe only previously observed validators, before restoring parts or whole-track checkpoints."""
    if stream.is_live or stream.vod_resume_id or (cache := _delivery_caches()) is None:
        return None
    with cache.lock:
        if entry := cache.versions.get(id(stream)):
            return entry[1]
    root = safe_temp_root(Path(temp_dir).expanduser() if temp_dir else _default_tmp_root(),
                          max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT)
    # A demuxed projection has its own checkpoint but shares the physical
    # request with its video/audio sibling. Consult that source's validators.
    source = projection_source(stream) if is_demux_stream(stream) else stream
    state = _MediaVersions(VersionIndex(root / ".versions" / (_stream_resume_identity(source)[:24] + ".db")))
    probes = {}
    for seg in _segment_urls(stream):
        key = (seg.url, seg.restrict_request_headers)
        if seg.index == -1 or seg.data is not None or key in state.resources or not is_url(seg.url):
            continue
        if _segment_may_return_text_url_redirect(seg):
            continue  # This response describes a handoff, not the media.
        # Two signed paths may differ only by a volatile query yet refer to
        # distinct segments. Anchor each URL at its first media position;
        # repeated ranges of the very same URL still need just one probe.
        resource = hashlib.sha256(json.dumps([_resume_part_identity(seg), key[1]]).encode()).hexdigest()
        state.resources[key] = resource
        if resource in state.original:
            probes[resource] = seg

    def probe(item):
        resource, seg = item
        _runtime_checkpoint()
        base = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity", **headers}
        base = _segment_request_headers(seg, base)
        for method in ("HEAD", "GET"):
            opts = {k: v for k, v in base.items() if k.lower() != "range"}
            if method == "GET":
                opts["Range"] = "bytes=0-0"
            try:
                with get_global_http_client().request(method, seg.url, headers=opts, timeout=timeout) as response:
                    if response.status in {200, 206} and (digest := strong_digest(response.get_header("ETag"))):
                        return resource, digest
            except (OSError, http.client.HTTPException, HttpClientError) as exc:
                if not (method == "HEAD" and getattr(exc, "http_status", None) in {405, 501}):
                    break
        return resource, ""

    if probes:
        with DownloaderThreadPoolExecutor(max_workers=min(8, len(probes))) as pool:
            for resource, current in pool.map(probe, probes.items()):
                state.expected[resource] = current
                if current != state.original[resource]:
                    state.changed[resource] = current or cache.init_epoch
    with cache.lock:
        cache.versions[id(stream)] = (stream, state)
    return state


def _resume_part_fingerprints(stream: StreamInfo, segments: list[SegmentInfo]) -> list[str]:
    result = []
    init = ""
    cache = _delivery_caches()
    versions = cache.versions.get(id(stream)) if cache is not None else None
    for segment in segments:
        if segment.index == -1:
            segment = _verified_init(stream, segment)
        part = _resume_part_identity(segment)
        if versions and segment.index != -1 and (resource := versions[1].resource(segment)):
            part += ":" + resource + ":" + versions[1].changed.get(resource, "")
        if segment.index == -1:
            init = part
            if segment.data is None and (cache := _delivery_caches()) is not None:
                # URL and range alone don't prove these bytes stayed the same.
                init += ":" + cache.init_epoch
        result.append(hashlib.sha256(f"{init}:{part}".encode()).hexdigest() if init else part)
    return result


def prepare_resume_init(stream: StreamInfo, headers: dict[str, str], timeout: int) -> None:
    """Verify the selected track's init before restoring any derived artifact.

    Keep bytes only for this delivery and reuse them for the actual transfer;
    don't modify the picker inventory or trust bytes from a previous job.
    """
    if stream.is_live or stream.vod_resume_id:
        return
    if not any(segment.index == -1 and segment.data is None for segment in stream.segments):
        return
    memo = {}
    header_tag = hashlib.sha256(json.dumps(sorted((k.lower(), v) for k, v in headers.items())).encode()).digest()
    for segment in stream.segments:
        if segment.index != -1 or segment.data is not None:
            continue
        cache = _delivery_caches()
        if cache is None:
            return
        slot = (id(stream), id(segment))
        with cache.lock:
            if (prior := cache.inits.get(slot)) is not None and prior[2] == header_tag:
                continue
        key = (segment.url, segment.byte_range, segment.restrict_request_headers)
        if key not in memo:
            try:
                memo[key] = _read_resume_init(segment, headers, timeout)
            except (OSError, ValueError, http.client.HTTPException, HttpClientError):
                memo[key] = None
        with cache.lock:
            cache.inits[slot] = (stream, segment, header_tag, memo[key])


def _read_resume_init(segment: SegmentInfo, headers: dict[str, str], timeout: int) -> bytes | None:
    limit = 2 * 1024 * 1024
    expected = None
    if segment.byte_range is not None:
        start, end = segment.byte_range
        expected = end - start + 1
        if start < 0 or not 0 < expected <= limit:
            return None
    if is_url(segment.url):
        request_headers = _segment_request_headers(segment, {**headers, "Accept-Encoding": "identity"})
        with get_global_http_client().request("GET", segment.url, headers=request_headers, timeout=timeout) as response:
            if segment.byte_range and (
                response.status != 206 or not (response.get_header("Content-Range") or "").startswith(f"bytes {start}-{end}/")
            ):
                return None
            length = _expected_response_size(response)
            if length is not None and length > limit:
                return None
            data = response.read(limit + 1)
            if length is not None and len(data) != length:
                return None
    else:
        with source_path(segment.url).open("rb") as handle:
            if segment.byte_range:
                handle.seek(start)
            data = handle.read(expected or (limit + 1))
    return data if data and len(data) <= limit and (expected is None or len(data) == expected) else None


def _resume_part_identity(segment: SegmentInfo) -> str:
    # Media sequence is also the default AES IV. An added init may shift file
    # slots without changing the sequence or identity of a media segment.
    # Include segment duration and timeline position so switching to a
    # re-segmented source with unchanged init bytes and URLs invalidates stale parts.
    payload = (
        _resume_url_key(segment.url), segment.index, segment.byte_range,
        segment.duration, segment.timeline_time, segment.timeline_presentation_time,
        hashlib.sha256(segment.data).hexdigest() if segment.data is not None else None,
        segment.encrypted, segment.encryption_scheme, segment.key_id,
        _resume_url_key(segment.key_uri), segment.key_iv.hex() if segment.key_iv is not None else None,
        segment.gap, segment.discontinuity_after, segment.allow_range_status_200,
    )
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def verify_vod_resume_inputs(
    stream: StreamInfo, headers: dict[str, str], timeout: int, hls_crypto: HlsCrypto | None = None,
) -> None:
    """Hash bounded init/transport key bytes before restoring VOD checkpoints."""
    headers = source_request_headers(stream.extra, headers) or {}
    max_init = 2 * 1024 * 1024
    key_fingerprints: dict[tuple[str, str | None], str] = {}
    for segment in stream.segments:
        if segment.index == -1 and segment.data is None and is_url(segment.url):
            if segment.byte_range and segment.byte_range[1] - segment.byte_range[0] + 1 > max_init:
                continue
            try:
                request_headers = _segment_request_headers(segment, {**headers, "Accept-Encoding": "identity"})
                with get_global_http_client().request("GET", segment.url, headers=request_headers, timeout=timeout) as response:
                    length = _expected_response_size(response)
                    if length is not None and length > max_init:
                        continue
                    if segment.byte_range:
                        start, end = segment.byte_range
                        content_range = response.get_header("Content-Range") or ""
                        if response.status != 206 or not content_range.startswith(f"bytes {start}-{end}/"):
                            continue
                    data = response.read(max_init + 1)
                    if data and len(data) <= max_init and (length is None or len(data) == length):
                        if segment.byte_range is None or len(data) == end - start + 1:
                            segment.data = data
            except (HTTPError, URLError, OSError, http.client.HTTPException, HttpClientError) as exc:
                abort_expired_vod_transfer(exc, phase="initialization")
        if _hls_method(segment.encryption_scheme) not in _HLS_SEGMENT_CIPHER_METHODS:
            continue
        if hls_crypto is not None and hls_crypto.key:
            segment.vod_key_fingerprint = hashlib.sha256(hls_crypto.key + (hls_crypto.iv or b"")).hexdigest()
            continue
        if not segment.key_uri or hls_crypto and _hls_method(hls_crypto.method) == "NONE":
            continue
        key_identity = (segment.key_uri, segment.key_id)
        if key_identity not in key_fingerprints and len(key_fingerprints) < 64:
            try:
                key = _load_hls_key(segment, headers, 1, timeout)
                key_fingerprints[key_identity] = hashlib.sha256(key).hexdigest() if key else ""
            except DownloadError:
                key_fingerprints[key_identity] = ""
        segment.vod_key_fingerprint = key_fingerprints.get(key_identity, "")




def _vod_part_fingerprints(stream: StreamInfo, segments: list[SegmentInfo]) -> list[str]:
    """Only media from the same verified initialization/crypto scope can mix."""
    fingerprints = []
    init = ""
    track_kid = str(stream.extra.get("key_id") or stream.extra.get("kid") or "")
    transport = transport_fingerprint(stream)
    for segment in segments:
        inline = hashlib.sha256(segment.data).hexdigest() if segment.data is not None else None
        scheme = _hls_method(segment.encryption_scheme or stream.encryption_scheme)
        opaque_crypto = (
            not segment.vod_key_fingerprint if scheme in _HLS_SEGMENT_CIPHER_METHODS
            else (segment.encrypted or stream.encrypted) and not (segment.key_id or track_kid)
        )
        identity = (
            stream.vod_resume_id, _resume_url_key(segment.url), segment.index,
            segment.byte_range, segment.duration, segment.timeline_time, segment.timeline_presentation_time,
            inline, segment.encrypted, scheme, segment.key_id, track_kid,
            segment.vod_key_fingerprint,
            _resume_url_key(segment.key_uri), segment.key_iv.hex() if segment.key_iv else None,
            segment.gap, segment.discontinuity_after, segment.allow_range_status_200,
            stream.vod_resume_generation if opaque_crypto else "",
        )
        if transport:
            identity = (*identity, transport)
        value = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        if segment.index == -1:
            init = value if inline is not None else f"{value}:{stream.vod_resume_generation}"
        fingerprints.append(hashlib.sha256(f"{init}:{value}".encode()).hexdigest())
    return fingerprints


def _prepare_vod_resume_parts(target: Path, stream: StreamInfo, segments: list[SegmentInfo]) -> None:
    fingerprints = _vod_part_fingerprints(stream, segments)
    marker = target / "vod-parts.json"
    expected = {"version": 1, "id": stream.vod_resume_id, "parts": fingerprints}
    if target.is_symlink() or marker.is_symlink():
        raise RuntimeError("VOD resume cache contains an unexpected symlink")
    for partial in target.glob("*.part*.tmp"):
        partial.unlink(missing_ok=True)
    if marker.exists():
        if json.loads(marker.read_text("utf-8")) != expected:
            raise RuntimeError("VOD resume cache does not match the verified media inventory")
        if any(part.is_symlink() for part in target.glob("*.part")):
            raise RuntimeError("VOD resume cache contains an unexpected part symlink")
        return
    # Nothing without a published inventory is accepted, even if numbered
    # files happen to be present. Reused parts were atomically completed.
    for orphan in target.glob("*.part"):
        orphan.unlink()
    waiting: dict[str, list[int]] = {}
    for index, fingerprint in enumerate(fingerprints):
        waiting.setdefault(fingerprint, []).append(index)
    for candidate in target.parent.glob(f"renew_{stream.vod_resume_id[:12]}_*"):
        if not waiting or candidate == target or candidate.is_symlink():
            continue
        previous_marker = candidate / "vod-parts.json"
        if previous_marker.is_symlink():
            continue
        try:
            prior = json.loads(previous_marker.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        if (
            not isinstance(prior, dict) or prior.get("version") != 1
            or prior.get("id") != stream.vod_resume_id or not isinstance(prior.get("parts"), list)
        ):
            continue
        for slot, fingerprint in enumerate(prior["parts"]):
            if not isinstance(fingerprint, str) or fingerprint not in waiting:
                continue
            source = candidate / f"{slot:08d}.part"
            if source.is_symlink() or not source.is_file():
                continue
            for index in tuple(waiting[fingerprint]):
                destination = target / f"{index:08d}.part"
                try:
                    size = source.stat().st_size
                    if size <= 0 or not _cached_part_is_complete(source, size, segments[index]):
                        continue
                    try:
                        os.link(source, destination)
                    except OSError:
                        atomic_write_via(destination, lambda path, source=source: shutil.copyfile(source, path))
                except OSError:
                    continue
                waiting[fingerprint].remove(index)
            if not waiting[fingerprint]:
                del waiting[fingerprint]
    atomic_write_text(marker, json.dumps(expected, separators=(",", ":")))


def _resume_url_key(url: str | None) -> str | None:
    if not url:
        return url
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return str(url)
    query_items = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not _is_volatile_resume_query_key(key)
    ]
    query = urlencode(sorted(query_items), doseq=True)
    path = _stable_resume_path(parsed.path)
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, "", query, ""))


def _is_volatile_resume_query_key(key: str) -> bool:
    normalized = key.strip().lower()
    return normalized in _VOLATILE_RESUME_QUERY_KEYS or normalized.startswith("x-amz-")


def _stable_resume_path(path: str) -> str:
    # Disney-style signed paths can prefix the real media path with a dvt2 token.
    marker = "/grn/"
    position = path.find(marker)
    if position > 0:
        return path[position:]
    return path


def _prepare_resume_parts(
    target: Path, stream: StreamInfo, output: Path, segments: list[SegmentInfo], *, resume: bool,
) -> None:
    if not resume:
        return
    if stream.vod_resume_id:
        _prepare_vod_resume_parts(target, stream, segments)
        return
    fingerprints = _resume_part_fingerprints(stream, segments)
    marker = target / "resume.json"
    if not marker.exists() and not stream.extra.get("asset_filter_adam_id"):
        _reuse_verified_parts(target, _stream_resume_identity(stream), output, segments, fingerprints)
    _write_resume_manifest(target, stream, output, len(segments), fingerprints=fingerprints)


def _reuse_verified_parts(
    target: Path, identity: str, output: Path, segments: list[SegmentInfo], fingerprints: list[str],
) -> None:
    # Old numbered parts have no identity. Title and count alone are not
    # sufficient to associate them with the refreshed manifest.
    pending: dict[str, list[int]] = {}
    for slot, fingerprint in enumerate(fingerprints):
        pending.setdefault(fingerprint, []).append(slot)
    try:
        candidates = list(target.parent.iterdir())
    except OSError:
        return
    expected_output_key = _resume_output_key(output)
    for candidate in candidates:
        if not pending:
            break
        if candidate == target or not candidate.is_dir() or candidate.is_symlink():
            continue
        try:
            prior = json.loads((candidate / "resume.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(prior, dict) or prior.get("parts_version") != _RESUME_PARTS_VERSION:
            continue
        prior_output_key = prior.get("output_key") or _resume_output_key(Path(str(prior.get("output") or "")))
        if prior.get("identity") != identity or prior_output_key != expected_output_key:
            continue
        old_parts = prior.get("parts")
        if not isinstance(old_parts, list):
            continue
        for slot, fingerprint in enumerate(old_parts):
            if not isinstance(fingerprint, str) or fingerprint not in pending:
                continue
            source = candidate / f"{slot:08d}.part"
            if not source.is_file() or source.is_symlink():
                continue
            for new_slot in list(pending[fingerprint]):
                destination = target / f"{new_slot:08d}.part"
                try:
                    size = source.stat().st_size
                    if size <= 0 or not _cached_part_is_complete(source, size, segments[new_slot]):
                        continue
                    # Both paths are in the same cache root. Never replace
                    # another worker's completed part.
                    try:
                        os.link(source, destination)
                    except FileExistsError:
                        pass
                    except OSError:
                        if not destination.exists():
                            atomic_write_via(destination, lambda temporary, source=source: shutil.copyfile(source, temporary))
                except OSError:
                    continue
                pending[fingerprint].remove(new_slot)
            if not pending[fingerprint]:
                del pending[fingerprint]


def _write_resume_manifest(
    temp_root: Path, stream: StreamInfo, output_path: Path, total_segments: int,
    *, fingerprints: list[str] | None = None,
) -> None:
    if fingerprints is None:
        fingerprints = _resume_part_fingerprints(stream, _segment_urls(stream))
    manifest = {
        "parts_version": _RESUME_PARTS_VERSION,
        "output": str(output_path),
        "output_key": _resume_output_key(output_path),
        "identity": _stream_resume_identity(stream),
        "total_segments": total_segments,
        "parts": fingerprints,
    }
    try:
        atomic_write_text(temp_root / "resume.json", json.dumps(manifest, separators=(",", ":")))
    except OSError:
        pass


def _cached_part_size(path: Path, segment: SegmentInfo | None = None) -> int | None:
    try:
        if not path.exists():
            return None
        size = path.stat().st_size
        if size <= 0:
            return None
        if not _cached_part_is_complete(path, size, segment):
            path.unlink(missing_ok=True)
            return None
        return size
    except OSError:
        return None
    return None


def _cached_part_is_complete(path: Path, size: int, segment: SegmentInfo | None = None) -> bool:
    # A stopped aria2 transfer can leave a full-sized sparse file. Do not
    # reuse it, even when migrating a previous task to a new cache.
    if path.suffix == ".part" and path.with_suffix(".part.aria2").exists():
        return False
    if segment and segment.byte_range:
        start, end = segment.byte_range
        if size != end - start + 1:
            return False
        if _segment_uses_bbts(segment):
            return bbts_part_is_complete(path, size)
        return True
    if segment and _segment_uses_bbts(segment):
        return bbts_part_is_complete(path, size)
    # iQ .amp4 HLS media URLs partition one top-level mdat across several files.
    if segment and segment.index != -1 and urlparse(segment.url).path.lower().endswith(".amp4"):
        return True
    expected_webm_size = _webm_declared_segment_size(path)
    if expected_webm_size is not None and size < expected_webm_size:
        return False
    mp4_complete = _mp4_part_is_complete(path, size)
    if mp4_complete is False:
        return False
    return True


_NON_BBTS_MEDIA_SUFFIXES = (
    ".ts",
    ".m2ts",
    ".mts",
    ".m4s",
    ".mp4",
    ".m4v",
    ".m4a",
    ".aac",
    ".vtt",
    ".srt",
)


def _segment_uses_bbts(segment: SegmentInfo) -> bool:
    path = urlparse(segment.url).path.lower()
    if path.endswith(".bbts"):
        return True
    if path.endswith(_NON_BBTS_MEDIA_SUFFIXES):
        return False
    scheme = (segment.encryption_scheme or "").upper().replace("-", "_")
    return scheme == "BBTS"


_MP4_TOP_LEVEL_BOXES = {
    b"ftyp",
    b"styp",
    b"sidx",
    b"ssix",
    b"moov",
    b"moof",
    b"mdat",
    b"mfra",
    b"uuid",
    b"pssh",
    b"free",
    b"skip",
    b"wide",
    b"emsg",
    b"prft",
}


def _mp4_part_is_complete(path: Path, file_size: int) -> bool | None:
    try:
        with path.open("rb") as file:
            first = file.read(8)
            if len(first) < 8:
                return None
            first_type = first[4:8]
            if first_type not in _MP4_TOP_LEVEL_BOXES:
                return None
            position = 0
            header = first
            while True:
                if len(header) < 8:
                    return False
                box_size = int.from_bytes(header[:4], "big")
                box_type = header[4:8]
                header_size = 8
                if box_type not in _MP4_TOP_LEVEL_BOXES:
                    return False
                if box_size == 1:
                    extended = file.read(8)
                    if len(extended) < 8:
                        return False
                    box_size = int.from_bytes(extended, "big")
                    header_size = 16
                elif box_size == 0:
                    box_size = file_size - position
                if box_size < header_size:
                    return False
                next_position = position + box_size
                if next_position > file_size:
                    return False
                if next_position == file_size:
                    return True
                file.seek(next_position)
                header = file.read(8)
                position = next_position
    except OSError:
        return None


def _webm_declared_segment_size(path: Path) -> int | None:
    try:
        with path.open("rb") as file:
            header = file.read(16)
    except OSError:
        return None
    if not header:
        return None
    parsed_id = _read_ebml_id(header, 0)
    if parsed_id is None:
        return None
    element_id, id_length = parsed_id
    # DASH WebM media chunks usually start with a Cluster element. The init
    # segment commonly uses an unknown-size Segment, so only media chunks can be
    # validated cheaply here.
    if element_id != 0x1F43B675:
        return None
    parsed_size = _read_ebml_size(header, id_length)
    if parsed_size is None:
        return None
    value, size_length, unknown = parsed_size
    if unknown:
        return None
    return id_length + size_length + value


def _read_ebml_id(data: bytes, offset: int) -> tuple[int, int] | None:
    length = _ebml_vint_length(data, offset, max_len=4)
    if length is None or offset + length > len(data):
        return None
    return int.from_bytes(data[offset:offset + length], "big"), length


def _read_ebml_size(data: bytes, offset: int) -> tuple[int, int, bool] | None:
    length = _ebml_vint_length(data, offset, max_len=8)
    if length is None or offset + length > len(data):
        return None
    marker = 1 << (8 - length)
    value = data[offset] & (marker - 1)
    for byte in data[offset + 1:offset + length]:
        value = (value << 8) | byte
    return value, length, value == (1 << (7 * length)) - 1


def _ebml_vint_length(data: bytes, offset: int, max_len: int) -> int | None:
    if offset >= len(data):
        return None
    marker = 0x80
    first = data[offset]
    for length in range(1, max_len + 1):
        if first & marker:
            return length
        marker >>= 1
    return None


def _check_downloaded_parts_count(part_paths: list[Path], expected_count: int) -> None:
    actual_count = sum(1 for path in part_paths if path.exists())
    if actual_count != expected_count:
        raise DownloadError(f"Downloaded segment count mismatch: expected {expected_count}, got {actual_count}.")


def _emit_progress(
    progress: Callable[[ProgressUpdate], None] | None,
    stream: StreamInfo,
    completed_segments: int,
    total_segments: int,
    downloaded_bytes: int,
    total_bytes: int | None,
    start: float,
    done: bool = False,
) -> None:
    if not progress:
        return
    progress(
        ProgressUpdate(
            stream=stream,
            completed_segments=completed_segments,
            total_segments=total_segments,
            downloaded_bytes=downloaded_bytes,
            total_bytes=total_bytes,
            elapsed_seconds=max(0.001, time.monotonic() - start),
            done=done,
        )
    )


class _PartProgress:
    def __init__(
        self,
        callback: Callable[[ProgressUpdate], None],
        stream: StreamInfo,
        total_segments: int,
        total_bytes: int | None,
        start: float,
    ):
        self.callback = callback
        self.stream = stream
        self.total_segments = total_segments
        self.total_bytes = total_bytes
        self.start = start
        self._completed_bytes = 0
        self._active_bytes: dict[str, int] = {}
        self.completed_segments = 0
        self.last_emit = 0.0
        self.lock = threading.Lock()

    @property
    def total(self) -> int:
        with self.lock:
            return self._total_locked()

    def _total_locked(self) -> int:
        return self._completed_bytes + sum(self._active_bytes.values())

    def set_completed(self, completed_segments: int) -> None:
        with self.lock:
            self.completed_segments = max(self.completed_segments, min(self.total_segments, completed_segments))

    def add_cached(self, size: int) -> None:
        if size <= 0:
            return
        with self.lock:
            self._completed_bytes += size

    def remove_cached(self, size: int) -> None:
        """Undo a speculative partial-file contribution.

        A partial file is counted optimistically so a resumed delivery starts
        at its on-disk byte position.  If the server rejects the range and we
        have to discard that file, remove the contribution before retrying from
        zero; otherwise the progress line would permanently over-report bytes.
        """

        if size <= 0:
            return
        with self.lock:
            self._completed_bytes = max(0, self._completed_bytes - size)

    def add(self, size: int, part_id: str | None = None) -> None:
        if size <= 0:
            return
        now = time.monotonic()
        with self.lock:
            if part_id:
                self._active_bytes[part_id] = self._active_bytes.get(part_id, 0) + size
            else:
                self._completed_bytes += size
            downloaded = self._total_locked()
            completed = self.completed_segments
            if now - self.last_emit < 0.25:
                return
            self.last_emit = now
        _emit_progress(
            self.callback,
            self.stream,
            completed,
            self.total_segments,
            downloaded,
            self.total_bytes,
            self.start,
        )

    def complete_part(self, part_id: str) -> None:
        with self.lock:
            self._completed_bytes += self._active_bytes.pop(part_id, 0)

    def discard_part(self, part_id: str) -> None:
        with self.lock:
            self._active_bytes.pop(part_id, None)


def _part_progress_callback(
    progress: Callable[[ProgressUpdate], None] | None,
    stream: StreamInfo,
    total_segments: int,
    total_bytes: int | None,
    start: float,
) -> _PartProgress | None:
    if not progress:
        return None
    return _PartProgress(progress, stream, total_segments, total_bytes, start)


def _should_hedge_segment_downloads(stream: StreamInfo, segments: list[SegmentInfo], workers: int) -> bool:
    if workers <= 1 or len(segments) <= 1:
        return False
    return stream.media_type == "video" and any(_is_apple_hls_video_segment(segment) for segment in segments)


def _download_parts_with_hedging(
    *,
    urls: list[SegmentInfo],
    part_paths: list[Path],
    headers: dict[str, str] | None,
    retries: int,
    limiter: RateLimiter | None,
    hls_crypto: HlsCrypto | None,
    request_timeout: int,
    prefer_curl: bool,
    host_limiter: _HostAdaptiveLimiter | None,
    pool: ThreadPoolExecutor,
    progress: Callable[[ProgressUpdate], None] | None,
    progress_bytes: _PartProgress | None,
    stream: StreamInfo,
    total_bytes: int | None,
    start: float,
    completed: int,
    downloaded_bytes: int,
    download_part: Callable[..., int] | None = None,
) -> tuple[int, int]:
    max_workers = max(1, getattr(pool, "_max_workers", 1))
    futures: dict[object, tuple[int, Path, float, bool]] = {}
    completed_indices: set[int] = set()
    hedged_indices: set[int] = set()
    original_started: dict[int, float] = {}
    original_durations: list[float] = []
    attempts = 0
    _cleanup_hedged_attempt_files(part_paths)
    fetch = download_part or _download_part

    def submit_attempt(index: int, hedge: bool = False) -> None:
        nonlocal attempts
        attempts += 1
        attempt_path = part_paths[index].with_name(f"{part_paths[index].name}.attempt{attempts:04d}")
        started = time.monotonic()
        if not hedge:
            original_started[index] = started
        future = pool.submit(
            fetch,
            urls[index],
            attempt_path,
            headers,
            retries,
            limiter,
            hls_crypto,
            request_timeout,
            prefer_curl,
            progress_bytes=None,
            host_limiter=host_limiter,
            claimed=lambda index=index: index in completed_indices,
        )
        futures[future] = (index, attempt_path, started, hedge)

    for index, segment in enumerate(urls):
        cached_size = _cached_part_size(part_paths[index], segment)
        if cached_size is not None:
            completed_indices.add(index)
            completed += 1
            if progress_bytes is None:
                downloaded_bytes += cached_size
            else:
                progress_bytes.add_cached(cached_size)
                progress_bytes.set_completed(completed)
                downloaded_bytes = progress_bytes.total
            _emit_progress(progress, stream, completed, len(urls), downloaded_bytes, total_bytes, start)
            continue
        submit_attempt(index)

    try:
        while futures:
            _submit_slow_hedges(
                futures=futures,
                original_started=original_started,
                original_durations=original_durations,
                completed_indices=completed_indices,
                hedged_indices=hedged_indices,
                max_workers=max_workers,
                submit_attempt=submit_attempt,
            )
            done, _pending = wait(futures, timeout=0.25, return_when=FIRST_COMPLETED)
            if not done:
                continue
            for future in done:
                index, attempt_path, attempt_started, hedge = futures.pop(future)
                try:
                    size = future.result()
                except DownloadError:
                    attempt_path.unlink(missing_ok=True)
                    if index in completed_indices:
                        continue
                    raise
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    attempt_path.unlink(missing_ok=True)
                    if index in completed_indices:
                        continue
                    segment = urls[index]
                    raise DownloadError(
                        f"Failed to download segment {_segment_label(segment)}: {_error_text(exc)}",
                        url=segment.url,
                    ) from exc
                if index in completed_indices:
                    attempt_path.unlink(missing_ok=True)
                    continue
                completed_indices.add(index)
                if not hedge:
                    original_durations.append(max(0.001, time.monotonic() - attempt_started))
                if attempt_path != part_paths[index]:
                    attempt_path.replace(part_paths[index])
                completed += 1
                if progress_bytes is None:
                    downloaded_bytes += size
                else:
                    progress_bytes.add_cached(size)
                    progress_bytes.set_completed(completed)
                    downloaded_bytes = progress_bytes.total
                _emit_progress(progress, stream, completed, len(urls), downloaded_bytes, total_bytes, start)
                if len(completed_indices) == len(urls):
                    _drain_hedged_losers(futures, timeout=1.5)
                    _cleanup_hedged_attempt_files(part_paths)
                    return completed, downloaded_bytes
    finally:
        for _future, (_index, attempt_path, _started, _hedge) in list(futures.items()):
            attempt_path.unlink(missing_ok=True)

    return completed, downloaded_bytes


def _drain_hedged_losers(futures: dict[object, tuple[int, Path, float, bool]], timeout: float) -> None:
    if not futures:
        return
    done, _pending = wait(futures, timeout=max(0.0, timeout), return_when=FIRST_COMPLETED)
    for future in done:
        _index, attempt_path, _started, _hedge = futures.pop(future)
        try:
            future.result()
        except Exception:
            pass
        attempt_path.unlink(missing_ok=True)


def _cleanup_hedged_attempt_files(part_paths: list[Path]) -> None:
    parents = {path.parent for path in part_paths}
    for parent in parents:
        try:
            candidates = list(parent.glob("*.part.attempt*"))
        except OSError:
            continue
        for path in candidates:
            try:
                path.unlink()
            except OSError:
                pass


def _submit_slow_hedges(
    *,
    futures: dict[object, tuple[int, Path, float, bool]],
    original_started: dict[int, float],
    original_durations: list[float],
    completed_indices: set[int],
    hedged_indices: set[int],
    max_workers: int,
    submit_attempt: Callable[[int, bool], None],
) -> None:
    if not original_durations or len(futures) >= max_workers:
        return
    threshold = max(_HEDGED_DOWNLOAD_MIN_WAIT, _HEDGED_DOWNLOAD_FACTOR * _median(original_durations))
    now = time.monotonic()
    active_indices = {index for index, _path, _started, _hedge in futures.values()}
    spare = max_workers - len(futures)
    for index, started in sorted(original_started.items(), key=lambda item: item[1]):
        if spare <= 0:
            break
        if index in completed_indices or index in hedged_indices or index not in active_indices:
            continue
        if now - started < threshold:
            continue
        hedged_indices.add(index)
        submit_attempt(index, True)
        spare -= 1


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    sorted_values = sorted(values)
    midpoint = len(sorted_values) // 2
    if len(sorted_values) % 2:
        return sorted_values[midpoint]
    return (sorted_values[midpoint - 1] + sorted_values[midpoint]) / 2


def _should_retry_failed_parallel_part_serially(segment: SegmentInfo, exc: BaseException | None) -> bool:
    if not is_url(segment.url) or _is_declared_hls_gap_segment(segment):
        return False
    if _is_skippable_missing_hls_boundary_segment(segment, exc):
        return False
    return _is_adaptive_retryable_error(exc) or _is_ssl_transport_error(exc)


def _retry_failed_parallel_part_serially(
    segment: SegmentInfo,
    out: Path,
    headers: dict[str, str] | None,
    limiter: RateLimiter | None,
    hls_crypto: HlsCrypto | None,
    request_timeout: int,
    prefer_curl: bool,
    progress_bytes: _PartProgress | None,
    host_limiter: _HostAdaptiveLimiter | None,
    gate: Callable[[], None] | None = None,
    fetch: Callable | None = None,
) -> int:
    if progress_bytes:
        progress_bytes.discard_part(str(out))
    _runtime_sleep(_retry_delay(0))
    if gate is not None:
        gate()
    return (fetch or _download_part)(
        segment,
        out,
        headers,
        1,
        limiter,
        hls_crypto,
        request_timeout,
        prefer_curl,
        progress_bytes=progress_bytes,
        host_limiter=host_limiter,
    )


class RateLimiter:
    def __init__(
        self,
        bytes_per_second: int | None = None,
        *,
        runtime_limit_getter: Callable[[], int | None] | None = None,
    ):
        self.bytes_per_second = max(1, int(bytes_per_second)) if bytes_per_second else None
        self._runtime_limit_getter = runtime_limit_getter
        self._active_limit = self._effective_limit()
        self.started = time.monotonic()
        self.consumed = 0
        self.lock = threading.Lock()

    def _effective_limit(self) -> int | None:
        if self._runtime_limit_getter is not None:
            dyn = self._runtime_limit_getter()
            if dyn is not None:
                return max(1, int(dyn)) if dyn > 0 else None
        return self.bytes_per_second

    def consume(self, size: int) -> None:
        if size <= 0:
            return
        with self.lock:
            limit = self._effective_limit()
            if limit is None:
                self._active_limit = None
                self.consumed = 0
                return
            now = time.monotonic()
            if limit != self._active_limit:
                self._active_limit = limit
                self.started = now
                self.consumed = 0
            self.consumed += size
            target_elapsed = self.consumed / limit
            deadline = self.started + target_elapsed
        while (remaining := deadline - time.monotonic()) > 0:
            if self._runtime_limit_getter is None:
                _runtime_sleep(remaining)
                return
            # Do not leave this chunk waiting for an obsolete cap after L
            # switches to Unlimited. The next chunk starts the new budget.
            if self._effective_limit() != limit:
                return
            _runtime_sleep(min(remaining, 0.25))


class _HostAdaptiveLimiter:
    def __init__(self, max_parallel: int, initial_parallel: int | None = None, *, diagnostic: Callable[[str], None] | None = None):
        self.max_parallel = max(1, int(max_parallel or 1))
        self.initial_parallel = max(1, min(self.max_parallel, int(initial_parallel or self.max_parallel)))
        self._states: dict[str, _HostAdaptiveState] = {}
        self._lock = threading.Lock()
        self._diagnostic = diagnostic

    def acquire(self, url: str) -> _HostPermit | None:
        key = _adaptive_host_key(url)
        if not key:
            return None
        with self._lock:
            state = self._states.get(key)
            if state is None:
                state = _HostAdaptiveState(self.max_parallel, self.initial_parallel, origin=key, diagnostic=self._diagnostic)
                self._states[key] = state
        epoch = state.acquire()
        return _HostPermit(state, epoch)


class _HostAdaptiveState:
    def __init__(self, max_parallel: int, initial_parallel: int | None = None, *, origin: str = "", diagnostic: Callable[[str], None] | None = None):
        self.max_parallel = max(1, max_parallel)
        self.limit = max(1, min(self.max_parallel, int(initial_parallel or self.max_parallel)))
        self.active = 0
        self.failure_streak = 0
        self.success_streak = 0
        self.cooldown_until = 0.0
        self.condition = threading.Condition()
        self.epoch = 0
        self._last_failure_kind = ""
        self._batch_limit = self.limit
        self._failures = 0
        self._origin = origin
        self._diagnostic = diagnostic
        self._report(f"start parallel={self.limit}/{self.max_parallel}")

    def _report(self, message: str) -> None:
        if self._diagnostic is not None:
            try:
                self._diagnostic(f"network host={self._origin} {message}")
            except Exception:
                pass  # Diagnostics must never stop a media transfer.

    def acquire(self) -> int:
        with self.condition:
            while True:
                _runtime_checkpoint()
                now = time.monotonic()
                wait_for = self.cooldown_until - now
                if wait_for > 0:
                    self.condition.wait(min(wait_for, 1.0))
                    continue
                if self.active < max(1, min(self.limit, self.max_parallel)):
                    self.active += 1
                    return self.epoch
                self.condition.wait(0.1)

    def release_success(self, epoch: int | None = None) -> None:
        message = ""
        with self.condition:
            self.active = max(0, self.active - 1)
            # Successes already in flight before a backoff do not prove the
            # origin recovered, and must not cancel its cooldown.
            if epoch is None or epoch == self.epoch:
                self.success_streak += 1
                if self.success_streak >= max(4, self.limit // 2):
                    self.success_streak = 0
                    self.failure_streak = 0
                    previous = self.limit
                    self.limit = min(self.max_parallel, self.limit + max(1, self.limit // 2))
                    if self.limit != previous:
                        message = f"recovery parallel={previous}->{self.limit}/{self.max_parallel} active={self.active}"
            self.condition.notify_all()
        if message:
            self._report(message)

    def release_failure(self, retryable: bool, *, epoch: int | None = None, kind: str = "server") -> None:
        with self.condition:
            self.active = max(0, self.active - 1)
            self._failures += 1
            current_batch = epoch is None or epoch == self.epoch
            # A server refusal from the same batch may upgrade a mild
            # transport backoff, but never repeatedly halve that batch.
            upgrade = (
                retryable and not current_batch and epoch == self.epoch - 1
                and self._last_failure_kind == "transport" and kind in {"server", "throttle"}
            )
            applied = retryable and (current_batch or upgrade)
            if applied:
                if current_batch:
                    self._batch_limit = self.limit
                    self.epoch += 1
                    self.failure_streak = min(self.failure_streak + 1, 6)
                self.success_streak = 0
                self._last_failure_kind = kind
                if kind == "transport":
                    self.limit = max(1, self.limit - max(1, self.limit // 4))
                    cooldown = min(0.1 * (2 ** (self.failure_streak - 1)), 1.0)
                else:
                    self.limit = max(1, min(self.limit, self._batch_limit // 2))
                    cooldown = min(0.5 * (2 ** (self.failure_streak - 1)), 6.0)
                self.cooldown_until = max(self.cooldown_until, time.monotonic() + cooldown)
            message = (
                f"failure={kind} retryable={retryable} backoff={applied} "
                f"parallel={self.limit}/{self.max_parallel} active={self.active} "
                f"cooldown={max(0.0, self.cooldown_until - time.monotonic()):.2f}s failures={self._failures}"
            )
            self.condition.notify_all()
        self._report(message)


class _HostPermit:
    def __init__(self, state: _HostAdaptiveState, epoch: int | None = None):
        self.state = state
        self.epoch = state.epoch if epoch is None else epoch
        self.closed = False

    def success(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.state.release_success(self.epoch)

    def failure(self, retryable: bool, *, error: BaseException | None = None) -> None:
        if self.closed:
            return
        self.closed = True
        self.state.release_failure(retryable, epoch=self.epoch, kind=_adaptive_failure_kind(error, retryable))


def _adaptive_failure_kind(error: BaseException | None, retryable: bool) -> str:
    if not retryable:
        return "nonretryable" if error is not None else "interrupted"
    if error is None:
        return "server"  # Preserve conservative behavior for boolean-only callers.
    text = _error_text(error).lower()
    if getattr(error, "code", None) == 429 or "http error 429" in text or "too many requests" in text:
        return "throttle"
    if getattr(error, "code", None) in {500, 502, 503, 504} or any(
        token in text for token in ("http error 500", "http error 502", "http error 503", "http error 504",
                                   "temporarily unavailable", "service unavailable")
    ):
        return "server"
    return "transport"


def _adaptive_host_key(url: str) -> str | None:
    if not is_url(url):
        return None
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.hostname:
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{parsed.scheme.lower()}://{parsed.hostname.lower()}:{port}"


def _is_adaptive_retryable_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    text = _error_text(exc).lower()
    retry_tokens = (
        "http error 429",
        "http error 500",
        "http error 502",
        "http error 503",
        "http error 504",
        "temporarily unavailable",
        "service unavailable",
        "too many requests",
        "timed out",
        "timeout",
        "connection reset",
        "connection aborted",
        "remote end closed",
        "broken pipe",
        "ssl",
        "tls",
        "record layer failure",
        "unexpected_eof",
        "unexpected eof",
        "eof occurred",
        "eof while reading",
        "incomplete segment",
        "got ",
    )
    if "range request was not honored" in text:
        return False
    if isinstance(exc, HttpClientError):
        return any(token in text for token in retry_tokens)
    if isinstance(exc, (TimeoutError, URLError, http.client.HTTPException, ssl.SSLError)):
        return True
    return any(token in text for token in retry_tokens)


def _is_ssl_transport_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    if isinstance(exc, ssl.SSLError):
        return True
    text = _error_text(exc).lower()
    ssl_tokens = (
        "ssl",
        "tls",
        "record layer failure",
        "unexpected_eof",
        "unexpected eof",
        "eof occurred",
        "eof while reading",
        "_ssl.c",
    )
    return any(token in text for token in ssl_tokens)


def _download_part(
    segment: SegmentInfo,
    out: Path,
    headers: dict[str, str] | None,
    retries: int,
    limiter: RateLimiter | None = None,
    hls_crypto: HlsCrypto | None = None,
    request_timeout: int = 30,
    prefer_curl: bool = False,
    progress_bytes: _PartProgress | None = None,
    host_limiter: _HostAdaptiveLimiter | None = None,
    claimed: Callable[[], bool] | None = None,
) -> int:
    _runtime_checkpoint()
    if _is_declared_hls_gap_segment(segment):
        return _write_empty_part(out, progress_bytes=progress_bytes, part_id=str(out))
    if _can_stream_part(segment, hls_crypto):
        return _stream_part_to_file(
            segment,
            out,
            headers=headers,
            retries=retries,
            limiter=limiter,
            request_timeout=request_timeout,
            prefer_curl=prefer_curl,
            progress_bytes=progress_bytes,
            host_limiter=host_limiter,
            claimed=claimed,
        )
    try:
        data = _fetch_bytes(segment, headers=headers, retries=retries, limiter=limiter, hls_crypto=hls_crypto, request_timeout=request_timeout, prefer_curl=prefer_curl, host_limiter=host_limiter)
    except DownloadError as exc:
        if _is_skippable_missing_hls_boundary_segment(segment, exc):
            return _write_empty_part(out, progress_bytes=progress_bytes, part_id=str(out))
        raise
    tmp_out = out.with_name(f"{out.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp_out.write_bytes(data)
        if not _cached_part_is_complete(tmp_out, len(data), segment):
            tmp_out.unlink(missing_ok=True)
            raise DownloadError(f"Incomplete segment {_segment_label(segment)}: got {len(data)} bytes.", url=segment.url)
        tmp_out.replace(out)
    except BaseException:
        tmp_out.unlink(missing_ok=True)
        raise
    if progress_bytes:
        progress_bytes.add(len(data))
    return len(data)


def _can_stream_part(segment: SegmentInfo, hls_crypto: HlsCrypto | None) -> bool:
    if segment.data is not None:
        return False
    if _segment_may_return_text_url_redirect(segment):
        return False
    segment_method = _hls_method(segment.encryption_scheme)
    if segment.encrypted and segment_method in _HLS_SEGMENT_CIPHER_METHODS:
        return False
    if getattr(segment, "key_uri", None) and segment_method in _HLS_SEGMENT_CIPHER_METHODS:
        return False
    return not (hls_crypto and (hls_crypto.key or hls_crypto.decryptor))


def _stream_part_to_file(
    segment: SegmentInfo,
    out: Path,
    headers: dict[str, str] | None,
    retries: int,
    limiter: RateLimiter | None = None,
    request_timeout: int = 30,
    prefer_curl: bool = False,
    progress_bytes: _PartProgress | None = None,
    host_limiter: _HostAdaptiveLimiter | None = None,
    claimed: Callable[[], bool] | None = None,
) -> int:
    _runtime_checkpoint()
    tmp_out = out.with_suffix(out.suffix + ".tmp")
    tmp_out.parent.mkdir(parents=True, exist_ok=True)
    part_id = str(out)
    if not is_url(segment.url):
        return _stream_local_part_to_file(segment, tmp_out, out, limiter, progress_bytes, part_id=part_id)

    base_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"}
    base_headers.update(headers or {})

    proof = tmp_out.with_suffix(tmp_out.suffix + ".version")
    resource = hashlib.sha256(repr((segment.url, segment.byte_range)).encode()).hexdigest()

    def read_proof() -> str:
        try:
            data = proof.read_text("ascii").split()
            if len(data) == 2 and data[0] == resource and re.fullmatch(r"[0-9a-f]{64}", data[1]):
                return data[1]
        except (OSError, UnicodeError):
            pass
        return ""

    last_error: Exception | None = None
    if prefer_curl:
        proof.unlink(missing_ok=True)
        permit = host_limiter.acquire(segment.url) if host_limiter else None
        try:
            request_headers = _segment_request_headers(segment, base_headers)
            size = _curl_download_to_file(segment, tmp_out, headers=request_headers, retries=retries, request_timeout=request_timeout, limiter=limiter)
            if not _cached_part_is_complete(tmp_out, size, segment):
                raise DownloadError(f"Incomplete segment {_segment_label(segment)}: got {size} bytes.", url=segment.url)
            if progress_bytes:
                progress_bytes.add(size)
            tmp_out.replace(out)
            if permit:
                permit.success()
                permit = None
            return size
        except DownloadError as exc:
            last_error = exc
            if permit:
                permit.failure(_is_adaptive_retryable_error(exc), error=exc)
                permit = None
            abort_expired_vod_transfer(exc)
            try:
                tmp_out.unlink()
            except OSError:
                pass
        except BaseException:
            if permit:
                permit.failure(False)
                permit = None
            raise

    # A query-only response from one CDN says nothing about the next URL.
    plain_query_fallback = False
    partial_seeded = 0
    # Reserve a separate attempt for this segment's plain GET.
    attempt_count = max(1, retries) + int(segment.allow_range_status_200)
    restart_after_version_change = False
    for attempt in range(attempt_count + 1):
        if attempt == attempt_count and not restart_after_version_change:
            break
        restart_after_version_change = False
        if claimed and claimed():
            raise DownloadError("download superseded by another attempt", url=segment.url)
        existing_size = tmp_out.stat().st_size if tmp_out.is_file() else 0
        expected_tag = read_proof() if existing_size and not plain_query_fallback else ""
        expected_range_size = _segment_range_size(segment)
        if not expected_tag or (expected_range_size is not None and existing_size >= expected_range_size):
            existing_size = 0
            expected_tag = ""
            proof.unlink(missing_ok=True)
            if partial_seeded and progress_bytes:
                progress_bytes.remove_cached(partial_seeded)
            partial_seeded = 0
        if existing_size > partial_seeded and progress_bytes:
            progress_bytes.add_cached(existing_size - partial_seeded)
            partial_seeded = existing_size
        if plain_query_fallback:
            if progress_bytes:
                progress_bytes.discard_part(part_id)
                if partial_seeded:
                    progress_bytes.remove_cached(partial_seeded)
            partial_seeded = 0
            try:
                tmp_out.unlink()
            except OSError:
                pass
        request_headers = (
            dict(base_headers)
            if plain_query_fallback
            else _segment_request_headers(segment, base_headers, resume_offset=existing_size)
        )
        mode = "ab" if existing_size else "wb"
        response_etag = None

        def check_etag(tag, expected=expected_tag):
            nonlocal response_etag
            if expected and strong_digest(tag) != expected:
                raise HttpClientError("Range request was not honored: object version changed.")
            response_etag = tag

        permit = host_limiter.acquire(segment.url) if host_limiter else None
        try:
            with observing_media(segment.url, check_etag), tmp_out.open(mode, buffering=_STREAM_COPY_CHUNK_SIZE) as file:
                low_speed_limit, low_speed_time, low_speed_min_bytes = _native_low_speed_policy(segment)
                progress_callback = (
                    (lambda chunk_size: progress_bytes.add(chunk_size, part_id=part_id))
                    if progress_bytes and not plain_query_fallback
                    else None
                )
                if _should_use_native_http2(segment):
                    size, response = http2_download_to_file(
                        segment.url,
                        file,
                        headers=request_headers,
                        timeout=request_timeout,
                        chunk_size=_native_read_chunk_size(segment),
                        limiter=limiter,
                        progress=progress_callback,
                        low_speed_limit=low_speed_limit,
                        low_speed_time=low_speed_time,
                        low_speed_min_bytes=low_speed_min_bytes,
                        should_stop=claimed,
                    )
                else:
                    size, response = get_global_http_client().download_to_file(
                        segment.url,
                        file,
                        headers=request_headers,
                        timeout=request_timeout,
                        chunk_size=_native_read_chunk_size(segment),
                        limiter=limiter,
                        progress=progress_callback,
                        low_speed_limit=low_speed_limit,
                        low_speed_time=low_speed_time,
                        low_speed_min_bytes=low_speed_min_bytes,
                        should_stop=claimed,
                        allow_range_status_200=segment.allow_range_status_200 and segment.byte_range is not None and not existing_size,
                    )
            if plain_query_fallback and expected_range_size is not None:
                received_size = tmp_out.stat().st_size if tmp_out.exists() else size
                if received_size < expected_range_size:
                    raise DownloadError(
                        f"Incomplete segment {_segment_label(segment)}: got "
                        f"{received_size} of {expected_range_size} bytes.",
                        url=segment.url,
                    )
                if received_size > expected_range_size:
                    offset = segment.byte_range[0]
                    if offset and received_size >= offset + expected_range_size:
                        # A full object and a padded query slice are indistinguishable.
                        # Never cache a speculative prefix for a nonzero window.
                        raise DownloadError(
                            f"Ambiguous query range for segment {_segment_label(segment)}: "
                            f"got {received_size} bytes, expected {expected_range_size}.",
                            url=segment.url,
                        )
                    with tmp_out.open("r+b") as file:
                        file.truncate(expected_range_size)
                size = expected_range_size
                if progress_bytes:
                    progress_bytes.add(size, part_id=part_id)
                expected_size = expected_range_size
            else:
                expected_size = _expected_response_size(response) if response is not None else size
            if expected_size is not None and size != expected_size:
                raise DownloadError(f"Incomplete segment {_segment_label(segment)}: got {size} of {expected_size} bytes.", url=segment.url)
            total_size = tmp_out.stat().st_size if tmp_out.exists() else existing_size + size
            if not _cached_part_is_complete(tmp_out, total_size, segment):
                raise DownloadError(f"Incomplete segment {_segment_label(segment)}: got {total_size} bytes.", url=segment.url)
            if existing_size and response_etag is None:
                raise HttpClientError("Range request was not honored: missing object version.")
            observe_media_response(segment.url, response_etag)
            proof.unlink(missing_ok=True)
            tmp_out.replace(out)
            if progress_bytes:
                progress_bytes.complete_part(part_id)
            if permit:
                permit.success()
            return total_size
        except (HTTPError, URLError, TimeoutError, OSError, http.client.HTTPException, HttpClientError, DownloadError) as exc:
            last_error = exc
            abort_expired_vod_transfer(exc)
            invalid_query_bbts = (
                segment.allow_range_status_200
                and not plain_query_fallback
                and _segment_uses_bbts(segment)
                and tmp_out.exists()
                and not bbts_part_is_complete(tmp_out)
            )
            try:
                tmp_size = tmp_out.stat().st_size if tmp_out.exists() else 0
            except OSError:
                tmp_size = 0
            truncated_query_range = (
                segment.allow_range_status_200
                and not plain_query_fallback
                and existing_size == 0
                and expected_range_size is not None
                and 0 < tmp_size < expected_range_size
                and isinstance(exc, DownloadError)
                and "incomplete segment" in _error_text(exc).lower()
            )
            if (
                segment.allow_range_status_200
                and not plain_query_fallback
                and (
                    _is_query_range_fallback_error(exc, truncated_range_response=truncated_query_range)
                    or invalid_query_bbts
                )
            ):
                if permit:
                    permit.failure(False, error=exc)
                plain_query_fallback = True
                if progress_bytes:
                    progress_bytes.discard_part(part_id)
                try:
                    tmp_out.unlink()
                except OSError:
                    pass
                continue
            if permit:
                permit.failure(_is_adaptive_retryable_error(exc), error=exc)
            if (
                existing_size > 0
                and (_is_range_not_honored_error(exc) or _is_range_not_satisfiable_error(exc))
            ):
                # The probe succeeded but this request was redirected to an
                # origin which did not honour Range.  Drop the prefix and retry
                # once from zero rather than risking duplicated media bytes.
                restart_after_version_change = True
                proof.unlink(missing_ok=True)
                if progress_bytes:
                    progress_bytes.discard_part(part_id)
                    if partial_seeded:
                        progress_bytes.remove_cached(partial_seeded)
                partial_seeded = 0
                try:
                    tmp_out.unlink()
                except OSError:
                    pass
                continue
            # Any bytes reported by the active response are now represented by
            # the on-disk temporary.  Remove the in-flight contribution before
            # the next attempt seeds that file size, otherwise a retry would
            # count the same prefix twice.
            if progress_bytes:
                progress_bytes.discard_part(part_id)
            if not _keep_partial_range_tmp(
                tmp_out,
                segment,
                allow_non_range=not segment.byte_range,
            ):
                if progress_bytes:
                    if partial_seeded:
                        progress_bytes.remove_cached(partial_seeded)
                partial_seeded = 0
                try:
                    tmp_out.unlink()
                except OSError:
                    pass
            if attempt + 1 < attempt_count:
                _runtime_sleep(_retry_delay(attempt))
        except BaseException:
            if permit:
                permit.failure(False)
            raise
        finally:
            # Persist only on interruption, never on the normal completed-part path.
            if response_etag and tmp_out.is_file() and (digest := strong_digest(response_etag)):
                try:
                    atomic_write_text(proof, f"{resource} {digest}")
                except OSError:
                    pass
    if _should_try_curl_fallback(segment, last_error):
        try:
            if progress_bytes:
                progress_bytes.discard_part(part_id)
            try:
                tmp_out.unlink()
            except OSError:
                pass
            request_headers = _segment_request_headers(segment, base_headers)
            size = _curl_download_to_file(segment, tmp_out, headers=request_headers, retries=retries, request_timeout=request_timeout, limiter=limiter)
            if not _cached_part_is_complete(tmp_out, size, segment):
                raise DownloadError(f"Incomplete segment {_segment_label(segment)}: got {size} bytes.", url=segment.url)
            if progress_bytes:
                progress_bytes.add(size)
            tmp_out.replace(out)
            return size
        except DownloadError as exc:
            last_error = exc
            try:
                tmp_out.unlink()
            except OSError:
                pass
    if _is_skippable_missing_hls_boundary_segment(segment, last_error):
        return _write_empty_part(out, progress_bytes=progress_bytes, part_id=part_id)
    if progress_bytes:
        progress_bytes.discard_part(part_id)
    # Closing a socket wakes the last attempt with a transport error; callers
    # must still see cancellation, not a failed track eligible for retry.
    _runtime_checkpoint()
    raise DownloadError(
        f"Failed to download segment {_segment_label(segment)} after {max(1, retries)} attempts: {_error_text(last_error)}",
        url=segment.url,
    )


def _write_empty_part(out: Path, progress_bytes: _PartProgress | None = None, part_id: str | None = None) -> int:
    tmp_out = out.with_name(f"{out.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp_out.parent.mkdir(parents=True, exist_ok=True)
    try:
        tmp_out.write_bytes(b"")
        tmp_out.replace(out)
    except BaseException:
        tmp_out.unlink(missing_ok=True)
        raise
    if progress_bytes and part_id:
        progress_bytes.complete_part(part_id)
    return 0


def _content_length_from_headers(headers: dict[str, str] | None) -> int | None:
    if not headers:
        return None
    value = headers.get("Content-Length") or headers.get("content-length")
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def _is_declared_hls_gap_segment(segment: SegmentInfo) -> bool:
    return bool(getattr(segment, "gap", False))


def _is_skippable_missing_hls_boundary_segment(segment: SegmentInfo, exc: BaseException | None) -> bool:
    if _is_declared_hls_gap_segment(segment):
        return True
    if not _is_missing_http_error(exc):
        return False
    if not getattr(segment, "discontinuity_after", False):
        return False
    duration = segment.duration
    return duration is not None and duration <= 0.5


def _is_missing_http_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    if isinstance(exc, HTTPError):
        return exc.code in {404, 410}
    text = _error_text(exc).lower()
    return "http error 404" in text or "http error 410" in text or "404: not found" in text or "410: gone" in text


def _is_range_not_satisfiable_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    if isinstance(exc, HTTPError):
        return exc.code == 416
    text = _error_text(exc).lower()
    return "http error 416" in text or "range not satisfiable" in text


def _is_range_not_honored_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    text = _error_text(exc).lower()
    return "range request was not honored" in text or "range was not honored" in text


def _is_query_range_fallback_error(
    exc: BaseException | None,
    *,
    truncated_range_response: bool = False,
) -> bool:
    if exc is None:
        return False
    if truncated_range_response or _is_range_not_satisfiable_error(exc) or _is_range_not_honored_error(exc):
        return True
    text = _error_text(exc).lower()
    return any(
        token in text
        for token in (
            "content-range does not match",
            "invalid or missing content-range",
            "content-length disagrees with content-range",
        )
    )


def _segment_request_headers(segment: SegmentInfo, base_headers: dict[str, str], resume_offset: int = 0) -> dict[str, str]:
    request_headers = redirect_headers(
        segment.url, segment.url, base_headers, crossed_origin=segment.restrict_request_headers,
    ) if segment.restrict_request_headers else dict(base_headers)
    if segment.byte_range:
        start, end = segment.byte_range
        start += max(0, resume_offset)
        request_headers["Range"] = f"bytes={start}-{end}"
    elif resume_offset > 0:
        # Ordinary direct files do not have a manifest byte range, but a
        # previous interrupted response can still be resumed when the origin
        # explicitly honours HTTP Range.  The caller probes that capability
        # before passing this offset.
        request_headers["Range"] = f"bytes={resume_offset}-"
    return request_headers


def _segment_range_size(segment: SegmentInfo) -> int | None:
    if not segment.byte_range:
        return None
    start, end = segment.byte_range
    if end < start:
        return None
    return end - start + 1


def _keep_partial_range_tmp(path: Path, segment: SegmentInfo, *, allow_non_range: bool = False) -> bool:
    expected_size = _segment_range_size(segment)
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if expected_size is None:
        # A non-range temporary is retained for a later capability probe.  It
        # is never appended blindly: the next attempt first verifies that the
        # origin supports Range and deletes it when it does not.
        return bool(allow_non_range and size > 0)
    return 0 < size < expected_size


def _stream_local_part_to_file(segment: SegmentInfo, tmp_out: Path, out: Path, limiter: RateLimiter | None, progress_bytes: _PartProgress | None = None, part_id: str | None = None) -> int:
    path = source_path(segment.url)
    try:
        with path.open("rb") as source, tmp_out.open("wb", buffering=_STREAM_COPY_CHUNK_SIZE) as target:
            if segment.byte_range:
                start, end = segment.byte_range
                source.seek(start)
                size = _copy_limited_stream(source, target, end - start + 1, limiter, progress_bytes, part_id=part_id)
            else:
                size = _copy_stream(source, target, limiter, progress_bytes, part_id=part_id)
        tmp_out.replace(out)
        if progress_bytes and part_id:
            progress_bytes.complete_part(part_id)
        return size
    except OSError as exc:
        if progress_bytes and part_id:
            progress_bytes.discard_part(part_id)
        try:
            tmp_out.unlink()
        except OSError:
            pass
        raise DownloadError(f"Failed to read segment {_segment_label(segment)}: {_error_text(exc)}", url=segment.url) from exc


def _copy_stream(source, target, limiter: RateLimiter | None, progress_bytes: _PartProgress | None = None, part_id: str | None = None) -> int:
    total = 0
    while True:
        chunk = source.read(_STREAM_COPY_CHUNK_SIZE)
        if not chunk:
            break
        if limiter:
            limiter.consume(len(chunk))
        target.write(chunk)
        total += len(chunk)
        if progress_bytes:
            progress_bytes.add(len(chunk), part_id=part_id)
    return total


def _response_header_ci(response, name: str) -> str | None:
    getter = getattr(response, "get_header", None)
    if callable(getter):
        val = getter(name)
        if val is not None:
            return str(val)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    target = name.lower()
    if hasattr(headers, "items"):
        for key, value in headers.items():
            if str(key).lower() == target and value is not None:
                return str(value)
    return None


def _expected_response_size(response) -> int | None:
    content_range_size = _content_range_response_size(_response_header_ci(response, "Content-Range"))
    if content_range_size is not None:
        return content_range_size
    content_encoding = (_response_header_ci(response, "Content-Encoding") or "").strip().lower()
    if content_encoding not in {"", "identity"}:
        return None
    content_length = (_response_header_ci(response, "Content-Length") or "").strip()
    if content_length.isascii() and content_length.isdigit():
        return int(content_length)
    return None


def _content_range_response_size(value: str | None) -> int | None:
    if not value:
        return None
    try:
        unit, range_and_total = value.strip().split(None, 1)
        if unit.lower() != "bytes":
            return None
        range_text = range_and_total.split("/", 1)[0]
        start_text, end_text = range_text.split("-", 1)
        start = int(start_text)
        end = int(end_text)
    except (ValueError, TypeError):
        return None
    if end < start:
        return None
    return end - start + 1


def _copy_limited_stream(source, target, length: int, limiter: RateLimiter | None, progress_bytes: _PartProgress | None = None, part_id: str | None = None) -> int:
    total = 0
    remaining = max(0, length)
    while remaining:
        chunk = source.read(min(_STREAM_COPY_CHUNK_SIZE, remaining))
        if not chunk:
            break
        if limiter:
            limiter.consume(len(chunk))
        target.write(chunk)
        total += len(chunk)
        remaining -= len(chunk)
        if progress_bytes:
            progress_bytes.add(len(chunk), part_id=part_id)
    return total


def _fetch_bytes(
    segment: SegmentInfo,
    headers: dict[str, str] | None,
    retries: int,
    limiter: RateLimiter | None = None,
    hls_crypto: HlsCrypto | None = None,
    request_timeout: int = 30,
    prefer_curl: bool = False,
    host_limiter: _HostAdaptiveLimiter | None = None,
    stop_on_http_auth: bool = False,
) -> bytes:
    _runtime_checkpoint()
    if segment.data is not None:
        return _apply_hls_crypto(segment.data, segment, hls_crypto, headers=headers, retries=retries, request_timeout=request_timeout)

    if not is_url(segment.url):
        path = source_path(segment.url)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise DownloadError(f"Failed to read segment {_segment_label(segment)}: {_error_text(exc)}", url=segment.url) from exc
        if segment.byte_range:
            start, end = segment.byte_range
            return _apply_hls_crypto(data[start : end + 1], segment, hls_crypto, headers=headers, retries=retries, request_timeout=request_timeout)
        return _apply_hls_crypto(data, segment, hls_crypto, headers=headers, retries=retries, request_timeout=request_timeout)

    base_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"}
    base_headers.update(headers or {})
    current_segment = segment
    redirect_chain: list[str] = []

    last_error: Exception | None = None
    if prefer_curl:
        permit = host_limiter.acquire(current_segment.url) if host_limiter else None
        try:
            request_headers = _segment_request_headers(current_segment, base_headers)
            data = _curl_fetch_bytes(current_segment, headers=request_headers, retries=retries, request_timeout=request_timeout, limiter=limiter)
            if permit:
                permit.success()
                permit = None
            return _apply_hls_crypto(data, current_segment, hls_crypto, headers=request_headers, retries=retries, request_timeout=request_timeout)
        except DownloadError as exc:
            last_error = exc
            if permit:
                permit.failure(_is_adaptive_retryable_error(exc), error=exc)
                permit = None
            abort_expired_vod_transfer(exc)
        except BaseException:
            if permit:
                permit.failure(False)
                permit = None
            raise

    for attempt in range(max(1, retries)):
        while True:
            request_headers = _segment_request_headers(current_segment, base_headers)
            permit = host_limiter.acquire(current_segment.url) if host_limiter else None
            non_retryable_crypto_error: DownloadError | None = None
            try:
                data, response = _native_fetch_bytes(current_segment.url, request_headers, request_timeout, limiter)
                redirect_url = (
                    _text_url_redirect_from_bytes(data, response.headers, base_url=getattr(response, "url", current_segment.url))
                    if _segment_may_return_text_url_redirect(current_segment)
                    else None
                )
                if redirect_url:
                    if permit:
                        permit.success()
                    base_headers = _handoff_headers(current_segment.url, redirect_url, base_headers, response)
                    current_segment = _follow_text_url_redirect(current_segment, redirect_url, redirect_chain)
                    continue
                if (
                    current_segment.byte_range
                    and response.status != 206
                    and not (current_segment.allow_range_status_200 and response.status == 200)
                ):
                    raise DownloadError(f"Range request was not honored: HTTP {response.status} {response.reason}", url=current_segment.url)
                expected_size = _expected_response_size(response)
                if expected_size is not None and len(data) != expected_size:
                    raise DownloadError(f"Incomplete segment {_segment_label(current_segment)}: got {len(data)} of {expected_size} bytes.", url=current_segment.url)
                try:
                    output = _apply_hls_crypto(data, current_segment, hls_crypto, headers=request_headers, retries=retries, request_timeout=request_timeout)
                    if permit:
                        permit.success()
                        permit = None
                    return output
                except DownloadError as exc:
                    if not _is_retryable_hls_crypto_error(current_segment, exc):
                        if permit:
                            permit.failure(False, error=exc)
                            permit = None
                        non_retryable_crypto_error = exc
                        raise
                    last_error = exc
                    if permit:
                        permit.failure(_is_adaptive_retryable_error(exc), error=exc)
                        permit = None
                    _runtime_checkpoint()
                    if attempt + 1 < retries:
                        _runtime_sleep(_retry_delay(attempt))
                        break
                    break
            except (HTTPError, URLError, TimeoutError, OSError, http.client.HTTPException, HttpClientError, DownloadError) as exc:
                if exc is non_retryable_crypto_error:
                    raise
                last_error = exc
                if permit:
                    permit.failure(_is_adaptive_retryable_error(exc), error=exc)
                    permit = None
                abort_expired_vod_transfer(exc)
                _runtime_checkpoint()
                if stop_on_http_auth and (
                    exc.code if isinstance(exc, HTTPError) else getattr(exc, "http_status", None)
                ) in {401, 403}:
                    raise
                if attempt + 1 < retries:
                    _runtime_sleep(_retry_delay(attempt))
                break
            except BaseException:
                if permit:
                    permit.failure(False)
                raise
    if _should_try_curl_fallback(segment, last_error):
        request_headers = _segment_request_headers(current_segment, base_headers)
        data = _curl_fetch_bytes(current_segment, headers=request_headers, retries=retries, request_timeout=request_timeout, limiter=limiter)
        return _apply_hls_crypto(data, current_segment, hls_crypto, headers=request_headers, retries=retries, request_timeout=request_timeout)
    raise DownloadError(
        f"Failed to download segment {_segment_label(segment)} after {max(1, retries)} attempts: {_error_text(last_error)}",
        url=segment.url,
    )


def _should_try_curl_fallback(segment: SegmentInfo, exc: BaseException | None) -> bool:
    return False


def _native_low_speed_policy(segment: SegmentInfo) -> tuple[int | None, float | None, int]:
    if _is_apple_hls_video_segment(segment):
        return _APPLE_HLS_LOW_SPEED_LIMIT, _APPLE_HLS_LOW_SPEED_TIME, _APPLE_HLS_LOW_SPEED_MIN_BYTES
    return None, None, 0


def _native_read_chunk_size(segment: SegmentInfo) -> int:
    if _is_apple_hls_video_segment(segment):
        return _APPLE_HLS_READ_CHUNK_SIZE
    return _STREAM_COPY_CHUNK_SIZE


def _should_use_native_http2(segment: SegmentInfo) -> bool:
    return httpx_http2_available() and _is_apple_hls_video_segment(segment)


def _is_apple_hls_video_segment(segment: SegmentInfo) -> bool:
    if not is_url(segment.url):
        return False
    parsed = urlparse(segment.url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if host != "hls.itunes.apple.com":
        return False
    path = parsed.path.lower()
    return "/itunes-assets/" in path and ("hlssportsvodvideo" in path or "_video_" in path)


def _native_fetch_bytes(
    url: str,
    headers: dict[str, str],
    request_timeout: int,
    limiter: RateLimiter | None,
):
    _runtime_checkpoint()
    with get_global_http_client().request("GET", url, headers=headers, timeout=request_timeout) as response:
        chunks: list[bytes] = []
        while True:
            _runtime_checkpoint()
            chunk = response.read(_STREAM_COPY_CHUNK_SIZE)
            if not chunk:
                break
            if limiter:
                limiter.consume(len(chunk))
            chunks.append(chunk)
        return b"".join(chunks), response


def _curl_fetch_bytes(
    segment: SegmentInfo,
    headers: dict[str, str] | None,
    retries: int,
    request_timeout: int,
    limiter: RateLimiter | None,
) -> bytes:
    result = _run_curl(segment, headers=headers, retries=retries, request_timeout=request_timeout, output_path=None)
    data = result.stdout
    if limiter:
        limiter.consume(len(data))
    return data


def _curl_download_to_file(
    segment: SegmentInfo,
    output_path: Path,
    headers: dict[str, str] | None,
    retries: int,
    request_timeout: int,
    limiter: RateLimiter | None,
    resume: bool = False,
) -> int:
    _run_curl(
        segment,
        headers=headers,
        retries=retries,
        request_timeout=request_timeout,
        output_path=output_path,
        resume=resume,
    )
    size = output_path.stat().st_size if output_path.exists() else 0
    if limiter:
        limiter.consume(size)
    return size


def _run_curl(
    segment: SegmentInfo,
    headers: dict[str, str] | None,
    retries: int,
    request_timeout: int,
    output_path: Path | None,
    resume: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    offset = output_path.stat().st_size if resume and output_path and output_path.is_file() else 0
    if not segment.byte_range and not offset:
        return _run_curl_request(segment, headers, retries, request_timeout, output_path, resume)
    requested = (f"bytes={segment.byte_range[0]}-{segment.byte_range[1]}"
                 if segment.byte_range else f"bytes={offset}-")
    with tempfile.TemporaryDirectory(prefix="unidl-range-") as directory:
        dump = Path(directory) / "headers"
        verified = False
        try:
            result = _run_curl_request(segment, headers, retries, request_timeout, output_path, resume, dump)
            # Curl may dump proxy negotiation, redirects and retries before the
            # final response. Never use an intermediate response's range.
            blocks = re.split(rb"\r?\n\r?\n", dump.read_bytes())
            final = next((b for b in reversed(blocks) if b.startswith(b"HTTP/")), b"")
            lines = final.decode("latin1").splitlines()
            status = lines[0].split()[1:2] if lines else []
            received = (output_path.stat().st_size - offset if output_path is not None else len(result.stdout))
            if status == ["200"] and segment.allow_range_status_200 and segment.byte_range and not offset:
                if received != segment.byte_range[1] - segment.byte_range[0] + 1:
                    raise HttpClientError("Unexpected size for range-addressed response.")
                verified = True
                return result
            if status != ["206"]:
                raise HttpClientError("Range request was not honored by curl response.")
            fields = {}
            for line in lines[1:]:
                name, separator, value = line.partition(":")
                if separator:
                    fields[name.lower()] = value.strip()
            expected = checked_range_length(requested, fields.get("content-range"), fields.get("content-length"))
            if received != expected:
                raise HttpClientError("Incomplete curl range response.")
            verified = True
            return result
        except (HttpClientError, OSError) as exc:
            raise DownloadError(f"curl range verification failed: {exc}", url=segment.url) from exc
        finally:
            # Failed transfers must not seed the next retry with unverified bytes.
            if output_path is not None and not verified and output_path.exists():
                if offset:
                    with output_path.open("r+b") as target:
                        target.truncate(offset)
                else:
                    output_path.unlink(missing_ok=True)


def _run_curl_request(
    segment: SegmentInfo, headers: dict[str, str] | None, retries: int, request_timeout: int,
    output_path: Path | None, resume: bool, header_dump: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    executable = shutil.which("curl")
    if not executable:
        raise DownloadError("curl fallback is unavailable.", url=segment.url)
    args = [
        executable,
        "--fail",
        "--silent",
        "--show-error",
        "--max-time",
        str(max(1, request_timeout)),
        "--connect-timeout",
        str(max(1, request_timeout)),
        "--retry",
        str(max(0, retries - 1)),
        "--retry-delay",
        "1",
        "--retry-all-errors",
    ]
    if header_dump is not None:
        args.extend(["--dump-header", str(header_dump)])
    if resume:
        if output_path is None:
            raise DownloadError("curl resume needs a file target.", url=segment.url)
        args.extend(["--continue-at", "-"])
    if segment.byte_range:
        start, end = segment.byte_range
        args.extend(["-r", f"{start}-{end}"])
    request_headers = {key: value for key, value in (headers or {}).items() if key.lower() not in {"accept-encoding", "range"}}
    try:
        result, _ = curl_media_request(args, segment.url, request_headers, output=output_path, resume=resume)
    except (HttpClientError, OSError, ValueError) as exc:
        raise DownloadError(f"curl fallback failed: {_error_text(exc)}", url=segment.url) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        status = re.search(r"requested URL returned error: (401|403)\b", detail) if result.returncode == 22 else None
        raise DownloadError(
            f"curl fallback failed: {detail or f'exit {result.returncode}'}", url=segment.url,
            http_status=int(status[1]) if status else None,
        )
    return result


def _apply_hls_crypto(
    data: bytes,
    segment: SegmentInfo,
    hls_crypto: HlsCrypto | None,
    headers: dict[str, str] | None = None,
    retries: int = 3,
    request_timeout: int = 30,
) -> bytes:
    if hls_crypto and str(hls_crypto.method).upper() in {"FAIRPLAY", "CUSTOM_REMOTE_DRM"}:
        decryptor = hls_crypto.decryptor
        if not callable(getattr(decryptor, "decrypt", None)):
            raise DownloadError("Custom media decryptor is unavailable", url=segment.url)
        try:
            return decryptor.decrypt(data, segment)
        except Exception as exc:
            raise DownloadError("Custom media decryption failed", url=segment.url) from exc
    if hls_crypto and _hls_method(hls_crypto.method) == "NONE":
        return data
    segment_method = _hls_method(segment.encryption_scheme)
    custom_method = _hls_method(hls_crypto.method) if hls_crypto and hls_crypto.method else None
    forced_custom = bool(custom_method and custom_method in _HLS_SEGMENT_CIPHER_METHODS and not segment.encryption_scheme)
    if segment_method in _HLS_SEGMENT_CIPHER_METHODS:
        method = custom_method if custom_method in _HLS_SEGMENT_CIPHER_METHODS else segment_method
    elif forced_custom:
        method = custom_method
    elif not segment.encryption_scheme and hls_crypto and hls_crypto.key:
        method = custom_method or "AES_128"
    else:
        method = segment_method
    if method in {"NONE", "UNKNOWN", "SABR"} or method in _HLS_SAMPLE_ENCRYPTION_METHODS:
        return data
    if method == "ENC":
        return data
    if method not in _HLS_SEGMENT_CIPHER_METHODS:
        raise DownloadError(f"Unsupported custom HLS method: {hls_crypto.method if hls_crypto else segment.encryption_scheme}", url=segment.url)
    if not segment.encrypted and not forced_custom:
        return data
    if method == "BF_CBC_STRIPE" and segment.byte_range is not None:
        raise DownloadError("BF_CBC_STRIPE requires a complete file; byte-range inputs are not supported.", url=segment.url)
    # A non-HTTP KEY URI can be a service ticket rather than key bytes. Preserve
    # the live service decryptor instead of sending such a URI to the generic
    # key loader. Ordinary HTTP/data/file AES-128 remains on the normal path.
    key_uri = str(getattr(segment, "key_uri", "") or "").strip()
    key_scheme = urlparse(key_uri).scheme.lower() if key_uri else ""
    if (
        hls_crypto
        and hls_crypto.decryptor is not None
        and key_scheme
        and key_scheme not in {"http", "https", "data", "file"}
        and method in {"AES_128", "AES_128_ECB"}
    ):
        decryptor = hls_crypto.decryptor
        if not callable(getattr(decryptor, "decrypt", None)):
            raise DownloadError("Service HLS decryption helper is unavailable.", url=segment.url)
        try:
            return decryptor.decrypt(data, segment)
        except Exception as exc:
            raise DownloadError(f"Service HLS decryption failed: {_error_text(exc)}", url=segment.url) from exc
    if method in {"AES_128", "AES_128_ECB"} and len(data) % 16:
        raise DownloadError(f"HLS AES segment is incomplete or not block aligned ({len(data)} bytes).", url=segment.url)

    key = hls_crypto.key if hls_crypto and hls_crypto.key else _load_hls_key(segment, headers, retries, request_timeout)
    if not key:
        if method == "BF_CBC_STRIPE":
            raise DownloadError("BF_CBC_STRIPE needs --custom-hls-key or a declared key URI.", url=segment.url)
        raise DownloadError("AES-128 HLS key not found in playlist; use --custom-hls-key for this stream.", url=segment.url)
    iv = hls_crypto.iv if hls_crypto and hls_crypto.iv else segment.key_iv
    if method == "BF_CBC_STRIPE":
        from .blowfish import decrypt_stripes

        try:
            return decrypt_stripes(data, key, iv)
        except ValueError as exc:
            raise DownloadError(str(exc), url=segment.url) from exc
    if method == "AES_128" and iv is None:
        sequence = segment.index if segment.index is not None and segment.index >= 0 else 0
        iv = int(sequence).to_bytes(16, "big")
    return _openssl_decrypt(data, method, key, iv)


def _hls_method(value: str | None) -> str:
    return (value or "NONE").upper().replace("-", "_")


def _is_retryable_hls_crypto_error(segment: SegmentInfo, exc: DownloadError) -> bool:
    if _hls_method(segment.encryption_scheme) not in _HLS_SEGMENT_CIPHER_METHODS:
        return False
    message = str(exc).lower()
    return "block aligned" in message or "wrong final block length" in message


def _load_hls_key(segment: SegmentInfo, headers: dict[str, str] | None, retries: int, request_timeout: int) -> bytes | None:
    key_uri = segment.key_uri
    if not key_uri:
        return None
    caches = _delivery_caches()
    if caches is None:
        return _fetch_hls_key(key_uri, headers, retries, request_timeout)
    header_values = sorted((name.casefold(), value) for name, value in (headers or {}).items() if name.casefold() != "range")
    session = hashlib.sha256(json.dumps(header_values).encode()).hexdigest()
    cache_key = (key_uri, session, segment.key_id)
    with caches.lock:
        if (cached := caches.hls.get(cache_key)) is not None:
            return cached
    data = _fetch_hls_key(key_uri, headers, retries, request_timeout)
    with caches.lock:
        return caches.hls.setdefault(cache_key, data)


def _fetch_hls_key(key_uri: str, headers: dict[str, str] | None, retries: int, request_timeout: int) -> bytes:
    if key_uri.lower().startswith("data:"):
        return _decode_data_uri(key_uri)
    parsed = urlparse(key_uri)
    if parsed.scheme in {"http", "https"}:
        request_headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*"}
        request_headers.update({key: value for key, value in (headers or {}).items() if key.lower() != "range"})
        last_error: Exception | None = None
        for attempt in range(max(1, retries)):
            try:
                if _should_fetch_hls_key_with_insecure_localhost_tls(parsed):
                    return _fetch_https_localhost_hls_key_unverified(key_uri, request_headers, request_timeout)
                return get_global_http_client().fetch_bytes(key_uri, headers=request_headers, timeout=request_timeout)
            except (HTTPError, URLError, TimeoutError, OSError, http.client.HTTPException, HttpClientError) as exc:
                abort_expired_vod_transfer(exc, phase="hls_key")
                last_error = exc
                if attempt + 1 < retries:
                    _runtime_sleep(_retry_delay(attempt))
        status = last_error.code if isinstance(last_error, HTTPError) else getattr(last_error, "http_status", None)
        raise DownloadError(
            f"Failed to fetch HLS key after {max(1, retries)} attempts: {_error_text(last_error)}",
            url=key_uri, http_status=status,
        ) from last_error
    try:
        return source_path(key_uri).read_bytes()
    except OSError as exc:
        raise DownloadError(f"Failed to read HLS key: {_error_text(exc)}", url=key_uri) from exc


def _should_fetch_hls_key_with_insecure_localhost_tls(parsed) -> bool:
    if not _ALLOW_INSECURE_LOCALHOST_HLS_KEYS.get() or parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"}


def _fetch_https_localhost_hls_key_unverified(key_uri: str, headers: dict[str, str], request_timeout: int) -> bytes:
    parsed = urlparse(key_uri)
    if parsed.scheme != "https" or not parsed.hostname:
        raise HttpClientError(f"Invalid local HTTPS key URL: {key_uri}")
    context = ssl._create_unverified_context()
    connection = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=request_timeout, context=context)
    path = urlunparse(("", "", parsed.path or "/", parsed.params, parsed.query, parsed.fragment))
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        data = response.read()
        if response.status >= 400:
            raise HttpClientError(f"HTTP Error {response.status}: {response.reason}")
        return data
    finally:
        connection.close()


def _decode_data_uri(value: str) -> bytes:
    if "," not in value:
        raise DownloadError("Invalid HLS data URI key.")
    metadata, payload = value.split(",", 1)
    if ";base64" in metadata.lower():
        return base64.b64decode(payload)
    return unquote_to_bytes(payload)


def _openssl_decrypt(data: bytes, method: str, key: bytes, iv: bytes | None) -> bytes:
    """Decrypt one HLS AES segment in-process when cryptography is available.

    AES-128 HLS is common on finite streams. Keeping this path in the current
    worker avoids starting an ``openssl`` process for every segment while the
    command fallback below still supports stripped-down legacy installations.
    """
    if method in {"AES_128", "AES_128_ECB"}:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        except ImportError:
            # ``cryptography`` is a normal UniDL dependency, but preserving the
            # old path gives a useful result for manually assembled runtimes.
            pass
        else:
            if len(key) != 16:
                raise DownloadError(f"{method} custom HLS key must be 16 bytes.")
            if method == "AES_128":
                if iv is None or len(iv) != 16:
                    raise DownloadError("AES_128 custom HLS IV must be 16 bytes.")
                cipher_mode = modes.CBC(iv)
            else:
                cipher_mode = modes.ECB()
            try:
                decryptor = Cipher(algorithms.AES(key), cipher_mode).decryptor()
                clear = decryptor.update(data) + decryptor.finalize()
            except ValueError as exc:
                raise DownloadError(f"custom HLS decryption failed: {exc}") from exc
            return _pkcs7_unpad(clear)

    executable = shutil.which("openssl")
    if not executable:
        raise DownloadError("openssl not found; custom HLS segment decryption needs openssl.")
    if method == "AES_128":
        if len(key) != 16:
            raise DownloadError("AES_128 custom HLS key must be 16 bytes.")
        if iv is None or len(iv) != 16:
            raise DownloadError("AES_128 custom HLS IV must be 16 bytes.")
        cipher_args = ["-aes-128-cbc", "-K", key.hex(), "-iv", iv.hex(), "-nopad"]
        unpad = True
    elif method == "AES_128_ECB":
        if len(key) != 16:
            raise DownloadError("AES_128_ECB custom HLS key must be 16 bytes.")
        cipher_args = ["-aes-128-ecb", "-K", key.hex(), "-nopad"]
        unpad = True
    else:
        if len(key) != 32:
            raise DownloadError("CHACHA20 custom HLS key must be 32 bytes.")
        if iv is None or len(iv) not in {8, 12, 16}:
            raise DownloadError("CHACHA20 custom HLS IV must be 8, 12, or 16 bytes.")
        if len(iv) == 8:
            try:
                from Crypto.Cipher import ChaCha20
            except ImportError as exc:
                raise DownloadError(
                    "8-byte-nonce CHACHA20 HLS decryption needs pycryptodome."
                ) from exc
            clear = bytearray()
            for offset in range(0, len(data), _TENCENT_CHACHA20_CHUNK_SIZE):
                cipher = ChaCha20.new(key=key, nonce=iv)
                clear.extend(cipher.decrypt(data[offset : offset + _TENCENT_CHACHA20_CHUNK_SIZE]))
            return bytes(clear)
        cipher_args = ["-chacha20", "-K", key.hex(), "-iv", iv.hex()]
        unpad = False
    result = managed_run([executable, "enc", "-d", *cipher_args], input=data, capture_output=True)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        raise DownloadError(f"custom HLS decryption failed: {detail or 'openssl failed'}")
    output = result.stdout
    return _pkcs7_unpad(output) if unpad else output


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data:
        return data
    pad = data[-1]
    if pad < 1 or pad > 16 or data[-pad:] != bytes([pad]) * pad:
        return data
    return data[:-pad]


def _segment_label(segment: SegmentInfo) -> str:
    if segment.index is None:
        return "unknown"
    if segment.index == -1:
        return "init"
    return str(segment.index)


def _error_text(exc: BaseException | None) -> str:
    if exc is None:
        return "unknown error"
    message = str(exc).strip()
    if message:
        return message
    return exc.__class__.__name__


def _retry_delay(attempt: int) -> float:
    return min(2 * (2**attempt), 12)


def _download_with_aria2c(
    segments: list[SegmentInfo],
    output_path: Path,
    headers: dict[str, str] | None,
    workers: int,
    temp_dir: Path,
    retries: int,
    max_speed: int | None = None,
    request_timeout: int = 30,
    gate: Callable[[], None] | None = None,
    assemble_output: bool = True,
    check_segments_count: bool = True,
    strip_leading_id3: bool = False,
) -> None:
    executable = shutil.which("aria2c") or shutil.which("aria2")
    if not executable:
        raise RuntimeError("aria2c not found. Install aria2c or use --downloader python.")
    if any(segment.byte_range for segment in segments):
        raise RuntimeError("aria2c mode does not support byte-range segments yet; use --downloader python.")

    temp_dir.mkdir(parents=True, exist_ok=True)
    part_paths = [temp_dir / f"{index:08d}.part" for index in range(len(segments))]
    input_lines: list[str] = []
    for index, segment in enumerate(segments):
        if gate is not None:
            gate()
        part = part_paths[index]
        control = part.with_suffix(".part.aria2")
        if control.exists():
            # Restart only the interrupted segment, even on servers without
            # Range support. Discard the data before its control file.
            part.unlink(missing_ok=True)
            control.unlink()
        if _is_declared_hls_gap_segment(segment):
            _write_empty_part(part)
            continue
        if _cached_part_size(part, segment) is not None:
            continue
        if segment.data is not None or not is_url(segment.url):
            _download_part(segment, part_paths[index], headers, retries, request_timeout=request_timeout)
            continue
        input_lines.append(f"{segment.url}\n\tdir={temp_dir}\n\tout={index:08d}.part")

    if input_lines:
        input_text = "\n".join(input_lines)
        input_path = temp_dir / ".aria2.input"
        input_path.write_text(input_text, encoding="utf-8")
        args = [
            executable,
            "--no-conf",
            "-c",
            f"--max-tries={max(1, retries)}",
            "--retry-wait=1",
            "-x",
            str(max(1, min(workers, 16))),
            "-j",
            str(max(1, workers)),
            "-s",
            str(max(1, min(workers, 16))),
            "--allow-overwrite=true",
            "--auto-file-renaming=false",
            "--file-allocation=none",
            "--summary-interval=0",
            "--console-log-level=error",
            "--show-console-readout=false",
            "--download-result=hide",
            "--timeout",
            str(request_timeout),
            "--connect-timeout",
            str(request_timeout),
            "-i",
            str(input_path),
        ]
        if max_speed:
            args.extend(["--max-download-limit", str(max_speed)])
        for key, value in (headers or {}).items():
            if key.lower() == "accept-encoding":
                continue
            args.extend(["--header", f"{key}: {value}"])
        process = None
        try:
            process = managed_popen(args)  # noqa: S603 - executable is resolved from PATH
            while process.poll() is None:
                if gate is not None:
                    gate()
                _runtime_sleep(0.1)
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, args)
        except BaseException:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise
        finally:
            try:
                input_path.unlink()
            except OSError:
                pass

    if gate is not None:
        gate()
    if check_segments_count:
        _check_downloaded_parts_count(part_paths, len(segments))
    for part, segment in zip(part_paths, segments, strict=True):
        if not _is_declared_hls_gap_segment(segment) and _cached_part_size(part, segment) is None:
            raise DownloadError(f"aria2c did not complete segment {_segment_label(segment)}")
    if assemble_output:
        with output_path.open("wb") as output:
            for part, segment in zip(part_paths, segments, strict=True):
                _copy_stream_part_to_output(part, output, segment=segment, strip_leading_id3=strip_leading_id3)


def _output_path(stream: StreamInfo, output_dir: str | Path, filename: str | None) -> Path:
    output_dir = Path(output_dir).expanduser()
    if filename:
        path = Path(filename)
        if _has_known_output_suffix(path):
            candidate = path if path.is_absolute() else output_dir / path
            return unique_path(bounded_path(candidate, max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT))
        candidate = output_dir / f"{filename}.{_default_extension(stream)}"
        return unique_path(bounded_path(candidate, max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT))
    stem = _safe_name(stream.name or stream.id or stream.display_prefix().lower())
    candidate = output_dir / f"{stem}.{_default_extension(stream)}"
    return unique_path(bounded_path(candidate, max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT))


def _id3v2_prefix_length(source) -> int:
    source.seek(0, 2)
    total = source.tell()
    offset = 0
    while True:
        if offset + 10 > total:
            return offset
        source.seek(offset)
        header = source.read(10)
        if len(header) < 10 or header[:3] != b"ID3":
            return offset
        if any(byte & 0x80 for byte in header[6:10]):
            return offset
        size = 0
        for byte in header[6:10]:
            size = (size << 7) | byte
        footer = 10 if (header[3] == 4 and (header[5] & 0x10)) else 0
        next_offset = offset + 10 + size + footer
        if next_offset > total:
            return offset
        offset = next_offset


def _strip_leading_id3_in_place(stream: StreamInfo, output_path: Path) -> None:
    if not _is_packed_hls_audio_stream(stream) or not output_path.is_file():
        return
    tmp_path = None
    try:
        with output_path.open("rb") as source:
            skip = _id3v2_prefix_length(source)
            if skip <= 0:
                return
            tmp_path = output_path.with_suffix(f"{output_path.suffix}.noid3")
            with tmp_path.open("wb") as dst:
                source.seek(skip)
                shutil.copyfileobj(source, dst, length=1024 * 1024)
        # Windows may refuse to replace the destination while it is open.
        os.replace(tmp_path, output_path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _copy_file_to_output(path: Path, output, *, strip_leading_id3: bool = False) -> None:
    with path.open("rb") as source:
        if strip_leading_id3:
            skip = _id3v2_prefix_length(source)
            source.seek(skip)
        shutil.copyfileobj(source, output, length=1024 * 1024)


def _is_packed_hls_audio_stream(stream: StreamInfo) -> bool:
    return (
        getattr(stream, "manifest_type", None) == "hls"
        and getattr(stream, "media_type", None) == "audio"
        and not getattr(stream, "encrypted", False)
        and _default_extension(stream) in {"aac", "ac3", "eac3"}
    )


def _default_extension(stream: StreamInfo) -> str:
    extension = (stream.extension or "").lower()
    if extension == "bbts":
        return "ts"
    if extension in {"ec3", "ac3", "eac3", "aac"} or (
        extension == "es" and getattr(stream, "media_type", None) == "audio"
    ):
        if packed := packed_hls_audio_extension(getattr(stream, "codecs", None), extension):
            return packed
    if extension in {"ts", "mp3", "flac", "m4a", "mp4", "aac", "ac3", "eac3", "vtt", "srt", "ass", "ssa", "ttml", "webm"}:
        return extension
    if stream.media_type in {"subtitle", "subtitles", "text"}:
        codec = (stream.codecs or "").lower()
        if codec in {"ass", "ssa"}:
            return codec
        if extension in {"m4s", "m4v", "mov"} and any(token in codec for token in ("wvtt", "stpp", "ttml")):
            return "mp4"
        return "vtt" if extension == "webvtt" else "ttml"
    return "mp4"


def _has_known_output_suffix(path: Path) -> bool:
    return path.suffix.lower() in KNOWN_OUTPUT_SUFFIXES


def _safe_name(value: str) -> str:
    keep = []
    for char in value:
        if char.isalnum() or char in {"-", "_", "."}:
            keep.append(char)
        elif char.isspace():
            keep.append("_")
    result = "".join(keep).strip("._")
    return result or "stream"


def _short_temp_label(value: str, limit: int = 36) -> str:
    """Bound a temporary path component without losing useful identity."""
    safe = _safe_name(str(value))
    if not safe:
        return "stream"
    if len(safe) <= limit:
        return safe
    digest = hashlib.sha1(str(value).encode("utf-8", "replace")).hexdigest()[:8]
    keep = max(1, limit - len(digest) - 1)
    return f"{safe[:keep]}_{digest}"
