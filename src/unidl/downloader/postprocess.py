from __future__ import annotations

import json
import math
import mmap
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import zlib
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath

from .cenc_fragment import (
    MMAP_DECRYPT_THRESHOLD,
    CencInitMetadata,
    CencProgressCallback,
    decrypt_cenc_fragment,
    decrypt_cenc_fragment_bytes,
    load_cenc_init_metadata,
)
from .crypto_backend import use_rust_decrypter
from .embedding import DownloadRuntime, current_download_runtime, managed_popen, managed_run
from .mp4_metadata import box_ranges, normalize_empty_c608_samples
from .mp4box import (
    join_stereo_sections,
    mp4_copy_options,
    preserve_section_dovi,
    require_mp4box,
    stereo_configurations,
    validate_stereo,
)
from .mux_diagnostics import mux_step, mux_tool_step
from .subtitles import SubtitleConversionError, convert_subtitle_file
from .utils import (
    WINDOWS_INTERMEDIATE_PATH_LIMIT,
    bounded_path,
    looks_like_h266,
    normalize_mux_language,
    safe_temp_root,
)

DecryptEventCallback = Callable[[str], None]
_DEFAULT_DECRYPT_CENC_FRAGMENT = decrypt_cenc_fragment


@dataclass(frozen=True, slots=True)
class _MkvmergeWarningPolicy:
    """The output created by a mkvmerge invocation whose warnings are safe.

    mkvmerge uses exit status 1 for warnings and status 2 for errors.  Keep
    this policy in a context variable so the common external-tool runner can
    accept a completed warning run without changing its call signature.  The
    latter matters for the small test doubles and service hooks that wrap the
    runner.
    """

    output: Path
    previous_signature: tuple[int, int] | None
    quiet: bool = False


_MKVMERGE_WARNING_POLICY: ContextVar[_MkvmergeWarningPolicy | None] = ContextVar(
    "unidl_mkvmerge_warning_policy", default=None
)
_MKVMERGE_ERROR_PREFIXES = (
    "error:", "错误:", "错误：", "錯誤:", "錯誤：", "エラー:", "エラー：",
    "fehler:", "erreur:", "ошибка:", "오류:", "errore:", "erro:", "błąd:",
)
_MKVMERGE_WARNING_PREFIXES = (
    "warning:", "警告:", "警告：", "warnung:", "avertissement:", "advertencia:",
    "предупреждение:", "경고:", "avviso:", "aviso:", "ostrzeżenie:",
)
_MKVMERGE_COMPLETION_PREFIXES = (
    "multiplexing took ", "混流耗时", "混流耗時", "多重化にかかった時間",
    "das multiplexen dauerte", "le multiplexage a pris", "el multiplexado tardó",
    "мультиплексирование заняло", "멀티플렉싱",
)
_MKVMERGE_FATAL_WARNING_MARKERS = (
    "will be skipped",
    "was skipped",
    "skipping track",
    "cannot be appended",
    "could not be appended",
    "truncated",
    "corrupt",
    "aborted",
    "aborting",
    "out of memory",
    "no space left",
    "disk full",
    "i/o error",
    "write error",
    "read error",
    "将被跳过",
    "已损坏",
    "截断",
)
_EBML_HEADER_MAGIC = b"\x1a\x45\xdf\xa3"
_MKVMERGE_UI_LANGUAGE_CACHE: dict[tuple[str, tuple[int, int] | None], tuple[str, ...]] = {}
_MKVMERGE_UI_LANGUAGE_ERROR_MARKERS = (
    "no translation available for",
    "--ui-language",
    "没有适用于",
    "沒有適用於",
    "keine übersetzung",
    "aucune traduction",
    "no hay traducción",
    "нет перевода",
    "翻訳がありません",
    "번역이 없",
)


class _MP4MetadataBuffer:
    """Read-only media mapping plus small, private fixed-size metadata pages.

    Unlike ACCESS_COPY, this does not reserve file-sized copy-on-write commit
    on Windows. Only pages actually edited are buffered; source/checkpoint
    inodes are never modified, including when the destination is the source.
    """

    PAGE_SIZE = 4096

    def __init__(self, source):
        self.source = source
        self.pages: dict[int, bytearray] = {}

    def __len__(self):
        return len(self.source)

    def __getitem__(self, key):
        if isinstance(key, int):
            index = key + len(self) if key < 0 else key
            if not 0 <= index < len(self):
                raise IndexError("MP4 metadata index out of range")
            page = self.pages.get(index // self.PAGE_SIZE)
            return page[index % self.PAGE_SIZE] if page is not None else self.source[index]
        start, stop, step = key.indices(len(self))
        if step != 1:
            return bytes(self[index] for index in range(start, stop, step))
        result = self.source[start:stop]
        patched = None
        if self.pages and stop > start:
            for index in range(start // self.PAGE_SIZE, (stop - 1) // self.PAGE_SIZE + 1):
                page = self.pages.get(index)
                if page is None:
                    continue
                if patched is None:
                    patched = bytearray(result)
                page_start = index * self.PAGE_SIZE
                begin, end = max(start, page_start), min(stop, page_start + len(page))
                patched[begin - start:end - start] = page[begin - page_start:end - page_start]
        return bytes(patched) if patched is not None else result

    def __setitem__(self, key, value):
        if isinstance(key, int):
            index = key + len(self) if key < 0 else key
            if not 0 <= index < len(self):
                raise IndexError("MP4 metadata index out of range")
            key, value = slice(index, index + 1), bytes([value])
        start, stop, step = key.indices(len(self))
        if step != 1 or len(value) != stop - start:
            raise ValueError("MP4 metadata edits must preserve byte offsets and file size")
        if self[key] == value:
            return
        cursor = start
        while cursor < stop:
            index = cursor // self.PAGE_SIZE
            page_start = index * self.PAGE_SIZE
            page = self.pages.get(index)
            if page is None:
                page = bytearray(self.source[page_start:min(page_start + self.PAGE_SIZE, len(self))])
                self.pages[index] = page
            end = min(stop, page_start + len(page))
            page[cursor - page_start:end - page_start] = value[cursor - start:end - start]
            cursor = end


def _mp4_file_view(handle):
    return mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) if os.fstat(handle.fileno()).st_size else nullcontext(b"")


def _read_mp4_metadata(path, read):
    with Path(path).open("rb") as handle, _mp4_file_view(handle) as data:
        return read(data)


def _rewrite_mp4_metadata(input_path, output_path, edit, *, ignore_input_errors=False):
    """Publish a streamed source copy with only the edited metadata pages."""
    source_path, output = Path(input_path), Path(output_path)
    temporary = None
    try:
        try:
            source = source_path.open("rb")
        except OSError:
            if ignore_input_errors:
                return False
            raise
        with source:
            try:
                view = _mp4_file_view(source)
            except OSError:
                if ignore_input_errors:
                    return False
                raise
            with view as data:
                buffer = _MP4MetadataBuffer(data)
                result = edit(buffer)
                if output == source_path and not buffer.pages:
                    return result
                with tempfile.NamedTemporaryFile("w+b", prefix=".unidl-mp4-", suffix=".tmp", dir=output.parent, delete=False) as target:
                    temporary = Path(target.name)
                    source.seek(0)
                    shutil.copyfileobj(source, target, length=8 * 1024 * 1024)
                    for index, page in sorted(buffer.pages.items()):
                        target.seek(index * buffer.PAGE_SIZE)
                        target.write(page)
        # Close every source handle/mapping before replacing an in-place
        # destination: Windows does not permit replacing an open mapped file.
        temporary.replace(output)
        return result
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class FFmpegProgress:
    processed_seconds: float = 0.0
    duration_seconds: float | None = None
    speed: float | None = None
    finalizing: bool = False
    finished: bool = False

    @property
    def percent(self) -> float | None:
        if self.duration_seconds is None:
            return None
        if self.finished:
            return 100.0
        # An end marker can precede a failed trailer write. Only a successful
        # process exit may publish completion.
        return min(99.9, 100 * self.processed_seconds / self.duration_seconds)

    @property
    def eta_seconds(self) -> float | None:
        if self.duration_seconds is None or self.speed is None:
            return None
        return max(0.0, self.duration_seconds - self.processed_seconds) / self.speed


MEDIA_SUFFIXES = {
    ".aac",
    ".ac3",
    ".eac3",
    ".m4a",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".ts",
    ".webm",
}


@dataclass(frozen=True, slots=True)
class RawKey:
    key: str
    kid: str | None = None


@dataclass(frozen=True, slots=True)
class MuxInput:
    path: Path
    language: str | None = None
    name: str | None = None
    default: bool | None = None
    forced: bool | None = None
    delay_ms: int | None = None
    trim_start_ms: int | None = None
    media_type: str | None = None
    track_type_filter: str | None = None
    codecs: str | None = None
    kind: str | None = None
    original: bool = False
    exclude_subtitles: bool = False
    is_3d: bool = False


def parse_keys(values: list[str] | None) -> list[RawKey]:
    keys: list[RawKey] = []
    for index, raw in enumerate(values or [], start=1):
        parsed = _parse_key_value(raw, f"--key #{index}")
        if parsed is None:
            continue
        keys.append(parsed)
    return keys


def parse_key_text_file(path: str | Path | None) -> list[RawKey]:
    if not path:
        return []
    key_path = Path(path).expanduser()
    keys: list[RawKey] = []
    for line_number, line in enumerate(key_path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parsed = _parse_key_value(line.split("#", 1)[0].strip(), f"{key_path}:{line_number}")
        if parsed is not None:
            keys.append(parsed)
    return keys


def parse_mux_import(value: str) -> MuxInput:
    parts = _split_mux_import(value)
    options: dict[str, str] = {}
    path_value: str | None = None
    for part in parts:
        if "=" not in part:
            path_value = part.strip().strip('"')
            continue
        key, raw = part.split("=", 1)
        key = key.strip().lower()
        raw = raw.strip().strip('"')
        if key in {"path", "file", "input"}:
            path_value = raw
        else:
            options[key] = raw
    if not path_value:
        raise ValueError(f"Invalid --mux-import {value!r}; expected a file path or path=FILE.")
    imported = Path(path_value).expanduser()
    if not imported.exists():
        raise ValueError(f"Mux import file not found: {imported}")
    return MuxInput(
        path=imported,
        language=options.get("lang") or options.get("language"),
        name=options.get("name") or options.get("title"),
        default=_bool_option(options.get("default")),
        forced=_bool_option(options.get("forced")),
        kind=options.get("kind") or options.get("subtitle_kind"),
        original=bool(_bool_option(options.get("original"))),
    )


def decrypt_file(
    input_path: str | Path,
    keys: list[RawKey],
    decrypter: str = "internal",
    stream_type: str = "video",
    output_path: str | Path | None = None,
    expected_kids: Iterable[str | None] | None = None,
    event_callback: DecryptEventCallback | None = None,
    progress_callback: CencProgressCallback | None = None,
) -> Path:
    if not keys:
        raise ValueError("Encrypted stream needs at least one --key KID:KEY or --key KEY.")
    _ensure_matching_keys(keys, expected_kids)
    input_path = Path(input_path)
    output = Path(output_path) if output_path else _decrypted_output_path(input_path)
    _ensure_decryption_free_space(input_path, output)
    label = "internal MP4/CENC/CBCS (Rust)" if use_rust_decrypter(decrypter) else "internal MP4/CENC/CBCS"
    _report_decrypt_event(event_callback, f"engine: {label}")
    try:
        internal_output = _decrypt_internal_mp4_file(
            input_path,
            output,
            keys,
            expected_kids,
            progress_callback,
            decrypter=decrypter,
        )
        if internal_output is not None:
            return internal_output
        message = "unsupported MP4 CENC/CBCS layout"
        _report_decrypt_event(event_callback, f"failed: {label}: {message}")
        raise RuntimeError(message)
    except RuntimeError as exc:
        try:
            if output.exists():
                output.unlink()
        except OSError:
            pass
        if str(exc) != "unsupported MP4 CENC/CBCS layout":
            _report_decrypt_event(event_callback, f"failed: {label}: {_compact_error(exc)}")
        raise RuntimeError(f"{label} decryption failed: {_compact_error(exc)}") from exc


def _decrypt_internal_mp4_file(
    input_path: Path,
    output: Path,
    keys: list[RawKey],
    expected_kids: Iterable[str | None] | None = None,
    progress_callback: CencProgressCallback | None = None,
    decrypter: str = "internal",
) -> Path | None:
    cenc_kwargs = {"decrypter": decrypter} if use_rust_decrypter(decrypter) else {}
    decrypted = decrypt_cenc_fragment(
        input_path,
        keys,
        output,
        expected_kids,
        init_path=input_path,
        data_callback=_patch_encrypted_sample_entries,
        progress_callback=progress_callback,
        **cenc_kwargs,
    )
    if decrypted is None:
        return None
    _validate_decryption_output(output)
    _validate_decryption_size(input_path, output)
    return output


def decrypt_sections(
    section_paths: list[str | Path],
    keys: list[RawKey],
    decrypter: str = "internal",
    stream_type: str = "video",
    output_path: str | Path | None = None,
    expected_kids: Iterable[str | None] | None = None,
    restamp_timestamps: bool = False,
    section_durations: list[float] | None = None,
    section_fragment_durations: list[list[float]] | None = None,
    normalize_large_composition_offsets: bool = False,
    event_callback: DecryptEventCallback | None = None,
    section_expected_kids: list[list[str]] | None = None,
    preserve_subtitles: bool = False,
    keep_temp: bool = False,
    audio_period_durations: list[float] | None = None,
) -> Path:
    if not section_paths:
        raise ValueError("No sections to decrypt.")
    sections = [Path(path) for path in section_paths]
    if section_expected_kids is not None and len(section_expected_kids) != len(sections):
        raise ValueError("Section KID inventory does not match initialization section count.")
    output = Path(output_path) if output_path else _decrypted_output_path(sections[0])
    output.parent.mkdir(parents=True, exist_ok=True)
    work_context = nullcontext(None) if keep_temp else tempfile.TemporaryDirectory(
        prefix=".unidl-sections-", dir=output.parent,
    )
    with work_context as work:
        decrypted_sections: list[Path] = []
        for index, section in enumerate(sections):
            section_kids = section_expected_kids[index] if section_expected_kids is not None else None
            section_output = bounded_path(
                section.with_name(f"{section.stem}.dec{section.suffix}") if work is None
                else Path(work) / f"{index:04d}{section.suffix}",
                max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
            )
            decrypted = decrypt_file(
                section, keys=keys, decrypter=decrypter, stream_type=stream_type,
                output_path=section_output, expected_kids=section_kids or expected_kids,
                event_callback=event_callback,
            )
            if restamp_timestamps and stream_type == "video":
                _mp4_normalize_large_sample_durations(decrypted)
            decrypted_sections.append(decrypted)
        if restamp_timestamps:
            decrypted_sections = restamp_fragmented_mp4_sequence(
                decrypted_sections, start_decode_time=0,
                section_durations=section_durations,
                section_fragment_durations=section_fragment_durations,
                normalize_large_composition_offsets=normalize_large_composition_offsets,
                in_place=not keep_temp,
                **({"preserve_subtitles": True} if preserve_subtitles else {}),
            )
        if len(decrypted_sections) == 1:
            if decrypted_sections[0] != output:
                if keep_temp:
                    shutil.copyfile(decrypted_sections[0], output)
                else:
                    # Work and output share a filesystem. Move, don't copy a
                    # complete track just to publish one successful section.
                    decrypted_sections[0].replace(output)
            return output
        return concat_media_files(
            decrypted_sections, output,
            **({"preserve_subtitles": True} if preserve_subtitles else {}),
            **({"audio_period_durations": audio_period_durations} if audio_period_durations else {}),
        )


def restamp_fragmented_mp4_sequence(
    section_paths: list[str | Path],
    start_decode_time: int | None = None,
    section_durations: list[float] | None = None,
    section_fragment_durations: list[list[float]] | None = None,
    normalize_large_composition_offsets: bool = False,
    preserve_subtitles: bool = False,
    in_place: bool = False,
    output_dir: Path | None = None,
) -> list[Path]:
    restamped_sections: list[Path] = []
    next_decode_time = start_decode_time
    local_section_timestamps = section_fragment_durations is not None
    for index, section_path in enumerate(section_paths):
        section = Path(section_path)
        output = bounded_path(
            section if in_place else (
                Path(output_dir) / f"{index:04d}.time{section.suffix}" if output_dir is not None
                else section.with_name(f"{section.stem}.time{section.suffix}")
            ),
            max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
        )
        fallback_duration = (
            section_durations[index]
            if section_durations and index < len(section_durations)
            else None
        )
        fragment_durations = (
            section_fragment_durations[index]
            if section_fragment_durations and index < len(section_fragment_durations)
            else None
        )
        if preserve_subtitles:
            from .captions import restamp_caption_carrier

            restamped, next_decode_time = restamp_caption_carrier(
                section, output,
                start_decode_time if local_section_timestamps else next_decode_time,
                fallback_duration,
                normalize_composition_offsets=normalize_large_composition_offsets,
            )
            restamped_sections.append(restamped)
            continue
        # An HLS ``EXTINF`` duration describes one playlist segment, but a
        # CMAF segment may contain several moof/tfdt fragments. Applying the
        # playlist durations positionally in that case stretches the section
        # and makes A/V drift grow. Keep source deltas and use the section
        # duration as the boundary instead.
        if fragment_durations is not None:
            try:
                fragment_count = _read_mp4_metadata(section, lambda data: len(_mp4_find_tfdt_positions(data)))
            except OSError:
                fragment_count = 0
            if fragment_count != len(fragment_durations):
                fragment_durations = None
        restamped, next_decode_time = restamp_fragmented_mp4_timestamps(
            section,
            next_decode_time=start_decode_time if local_section_timestamps else next_decode_time,
            output_path=output,
            fallback_duration_seconds=fallback_duration,
            fragment_durations_seconds=fragment_durations,
            preserve_source_deltas=fallback_duration is not None,
            normalize_large_composition_offsets=normalize_large_composition_offsets,
        )
        restamped_sections.append(restamped)
    return restamped_sections


def decrypt_fragmented_mp4_parts(
    part_paths: list[str | Path],
    segments,
    keys: list[RawKey],
    stream_type: str = "video",
    output_path: str | Path | None = None,
    expected_kids: Iterable[str | None] | None = None,
    temp_dir: str | Path | None = None,
    event_callback: DecryptEventCallback | None = None,
    restamp_timestamps: bool = False,
    decrypter: str = "internal",
) -> Path:
    if not keys:
        raise ValueError("Encrypted stream needs at least one --key KID:KEY or --key KEY.")
    _ensure_matching_keys(keys, expected_kids)
    parts = [Path(path) for path in part_paths]
    if not parts:
        raise ValueError("No downloaded parts available for fragmented MP4 decryption.")
    if len(parts) != len(segments):
        raise ValueError("Downloaded part count does not match stream segment count.")
    output = Path(output_path) if output_path else _decrypted_output_path(parts[0])
    output.parent.mkdir(parents=True, exist_ok=True)
    _ensure_output_free_space(_paths_total_size(parts), output, "decryption output")
    work_parent = safe_temp_root(
        Path(temp_dir).expanduser() if temp_dir else output.parent,
        max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
    )
    work_parent.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="unidl_fragments_", dir=str(work_parent)))
    current_init: Path | None = None
    current_timescale: int | None = None
    reported_internal = False
    tmp_output = bounded_path(
        output.with_name(f"{output.name}.tmp"),
        max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
    )
    init_metadata_cache: dict[tuple[Path, tuple[str, ...]], CencInitMetadata] = {}
    completed = False
    next_decode_time = 0 if restamp_timestamps else None
    restamp_durations = _fragment_restamp_duration_hints(parts, segments) if restamp_timestamps else {}
    try:
        with tmp_output.open("wb") as target:
            for index, (part, segment) in enumerate(zip(parts, segments, strict=False)):
                if segment.index == -1:
                    current_init = part
                    try:
                        current_timescale = _mp4_fragment_timescale(part.read_bytes())
                    except OSError:
                        current_timescale = None
                    clear_init = work_dir / f"{index:08d}.init.dec.mp4"
                    _report_decrypt_event(event_callback, "engine: internal fMP4 init metadata")
                    normalize_decrypted_mp4_init(part, clear_init)
                    _copy_file_to_output(clear_init, target)
                    clear_init.unlink(missing_ok=True)
                    continue
                if current_init is None:
                    raise RuntimeError("fragmented MP4 media segment appeared before init segment.")
                clear_fragment = work_dir / f"{index:08d}.frag.dec.mp4"
                fragment_init = _init_with_segment_kid(current_init, segment, work_dir, index)
                segment_kid = getattr(segment, "key_id", None)
                fragment_expected_kids = [segment_kid] if segment_kid else expected_kids
                metadata_key = (fragment_init, tuple(sorted(_normalized_kids(fragment_expected_kids))))
                init_metadata = init_metadata_cache.get(metadata_key)
                if init_metadata is None:
                    init_metadata = load_cenc_init_metadata(fragment_init, fragment_expected_kids)
                    init_metadata_cache[metadata_key] = init_metadata
                if not reported_internal:
                    frag_label = (
                        "internal fMP4 CENC fragments (Rust)"
                        if use_rust_decrypter(decrypter)
                        else "internal fMP4 CENC fragments"
                    )
                    _report_decrypt_event(event_callback, f"engine: {frag_label}")
                    reported_internal = True
                internal_error: Exception | None = None
                cenc_kwargs = {"decrypter": decrypter} if use_rust_decrypter(decrypter) else {}
                use_memory_fast_path = (
                    not restamp_timestamps
                    and decrypt_cenc_fragment is _DEFAULT_DECRYPT_CENC_FRAGMENT
                    and part.stat().st_size < MMAP_DECRYPT_THRESHOLD
                )
                if use_memory_fast_path:
                    try:
                        clear_bytes = decrypt_cenc_fragment_bytes(
                            part,
                            keys,
                            fragment_expected_kids,
                            init_path=fragment_init,
                            default_constant_iv=getattr(segment, "key_iv", None),
                            init_metadata=init_metadata,
                            data_callback=_patch_encrypted_sample_entries,
                            **cenc_kwargs,
                        )
                    except Exception as exc:
                        internal_error = exc
                        clear_bytes = None
                        _report_decrypt_event(event_callback, f"failed: internal fMP4 CENC fragment: {_compact_error(exc)}")
                    if clear_bytes is None:
                        if internal_error is None:
                            _report_decrypt_event(event_callback, "failed: internal fMP4 CENC fragment: unsupported fragment layout")
                            raise RuntimeError("internal fragmented MP4 decryption could not handle this fragment.")
                        raise RuntimeError(f"internal fragmented MP4 decryption failed: {_compact_error(internal_error)}") from internal_error
                    target.write(clear_bytes)
                    continue
                try:
                    custom_clear = decrypt_cenc_fragment(
                        part,
                        keys,
                        clear_fragment,
                        fragment_expected_kids,
                        init_path=fragment_init,
                        default_constant_iv=getattr(segment, "key_iv", None),
                        init_metadata=init_metadata,
                        data_callback=_patch_encrypted_sample_entries,
                        **cenc_kwargs,
                    )
                except Exception as exc:
                    internal_error = exc
                    custom_clear = None
                    _report_decrypt_event(event_callback, f"failed: internal fMP4 CENC fragment: {_compact_error(exc)}")
                if custom_clear is None:
                    if internal_error is None:
                        _report_decrypt_event(event_callback, "failed: internal fMP4 CENC fragment: unsupported fragment layout")
                        raise RuntimeError("internal fragmented MP4 decryption could not handle this fragment.")
                    raise RuntimeError(f"internal fragmented MP4 decryption failed: {_compact_error(internal_error)}") from internal_error
                if restamp_timestamps:
                    restamped_fragment = work_dir / f"{index:08d}.frag.time.mp4"
                    custom_clear, next_decode_time = restamp_fragmented_mp4_timestamps(
                        custom_clear,
                        next_decode_time=next_decode_time,
                        output_path=restamped_fragment,
                        fallback_duration_seconds=getattr(segment, "duration", None),
                        fallback_duration_ticks=restamp_durations.get(index),
                        preserve_source_deltas=True,
                        timescale_hint=current_timescale,
                    )
                _copy_file_to_output(custom_clear, target)
                if custom_clear != clear_fragment:
                    clear_fragment.unlink(missing_ok=True)
                custom_clear.unlink(missing_ok=True)
        try:
            _validate_decryption_output(tmp_output)
        except RuntimeError as exc:
            label = "internal fMP4 CENC fragments"
            _report_decrypt_event(event_callback, f"failed: {label}: {_compact_error(exc)}")
            raise
        tmp_output.replace(output)
        completed = True
        return output
    finally:
        if not completed:
            try:
                tmp_output.unlink(missing_ok=True)
            except OSError:
                pass
        shutil.rmtree(work_dir, ignore_errors=True)


def _fragment_restamp_duration_hints(parts: list[Path], segments) -> dict[int, int]:
    hints: dict[int, int] = {}
    media: list[tuple[int, int]] = []
    for index, (part, segment) in enumerate(zip(parts, segments, strict=False)):
        if getattr(segment, "index", None) == -1:
            continue
        try:
            tfdt = _mp4_first_tfdt_time(part.read_bytes())
        except OSError:
            tfdt = None
        if tfdt is not None:
            media.append((index, int(tfdt)))
    previous_delta: int | None = None
    for position, (index, tfdt) in enumerate(media):
        delta = None
        if position + 1 < len(media):
            next_tfdt = media[position + 1][1]
            if next_tfdt > tfdt:
                delta = next_tfdt - tfdt
        if delta is None:
            delta = previous_delta
        if delta is not None and delta > 0:
            hints[index] = int(delta)
            previous_delta = int(delta)
    return hints


def _copy_file_to_output(path: Path, output) -> None:
    with path.open("rb") as source:
        shutil.copyfileobj(source, output, length=1024 * 1024)


def _report_decrypt_event(callback: DecryptEventCallback | None, message: str) -> None:
    if callback:
        callback(message)


def _compact_error(error: Exception) -> str:
    text = str(error).strip().replace("\n", " | ")
    return text if len(text) <= 240 else text[:237] + "..."


def _init_with_segment_kid(current_init: Path, segment, work_dir: Path, index: int) -> Path:
    kid = _normalize_single_kid(getattr(segment, "key_id", None))
    if not kid:
        return current_init
    current_kids = mp4_tenc_default_kids(current_init)
    if not current_kids or kid in current_kids:
        return current_init
    return patch_mp4_tenc_default_kid(current_init, kid, work_dir / f"{index:08d}.{kid}.init.mp4")


def decrypt_fragmented_mp4_part(
    part_path: str | Path,
    init_path: str | Path,
    keys: list[RawKey],
    stream_type: str = "video",
    output_path: str | Path | None = None,
    expected_kids: Iterable[str | None] | None = None,
    decrypter: str = "internal",
    event_callback: DecryptEventCallback | None = None,
    default_constant_iv: bytes | None = None,
) -> Path:
    if not keys:
        raise ValueError("Encrypted stream needs at least one --key KID:KEY or --key KEY.")
    _ensure_matching_keys(keys, expected_kids)
    part = Path(part_path)
    init = Path(init_path)
    output = Path(output_path) if output_path else bounded_path(
        part.with_name(f"{part.stem}.dec{part.suffix}"),
        max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    frag_label = (
        "internal fMP4 CENC fragment (Rust)"
        if use_rust_decrypter(decrypter)
        else "internal fMP4 CENC fragment"
    )
    _report_decrypt_event(event_callback, f"engine: {frag_label}")
    internal_error: Exception | None = None
    cenc_kwargs = {"decrypter": decrypter} if use_rust_decrypter(decrypter) else {}
    try:
        custom_clear = decrypt_cenc_fragment(
            part,
            keys,
            output,
            expected_kids,
            init_path=init,
            default_constant_iv=default_constant_iv,
            data_callback=_patch_encrypted_sample_entries,
            **cenc_kwargs,
        )
    except Exception as exc:
        internal_error = exc
        custom_clear = None
        _report_decrypt_event(event_callback, f"failed: internal fMP4 CENC fragment: {_compact_error(exc)}")
    if custom_clear is not None:
        try:
            _validate_decryption_output(output)
            return output
        except RuntimeError as exc:
            internal_error = exc
            custom_clear = None
            _report_decrypt_event(event_callback, f"failed: internal fMP4 CENC fragment: {_compact_error(exc)}")
            try:
                output.unlink(missing_ok=True)
            except OSError:
                pass
    if internal_error is None:
        _report_decrypt_event(event_callback, "failed: internal fMP4 CENC fragment: unsupported fragment layout")
        raise RuntimeError("internal fragmented MP4 decryption could not handle this fragment.")
    raise RuntimeError(f"internal fragmented MP4 decryption failed: {_compact_error(internal_error)}") from internal_error


def normalize_decrypted_mp4_init(input_path: str | Path, output_path: str | Path | None = None) -> Path:
    input_path = Path(input_path)
    output = Path(output_path) if output_path else bounded_path(
        input_path.with_name(f"{input_path.stem}.dec{input_path.suffix}"),
        max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
    )
    data = bytearray(input_path.read_bytes())
    _patch_encrypted_sample_entries(data)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(data)
    _validate_decryption_output(output)
    return output


def normalize_decrypted_mp4_bytes(data: bytes) -> bytes:
    """Restore clear sample entries after an external payload decrypter."""

    output = bytearray(data)
    _patch_encrypted_sample_entries(output)
    return bytes(output)


def patch_mp4_tenc_default_kid(input_path: str | Path, kid: str, output_path: str | Path | None = None) -> Path:
    input_path = Path(input_path)
    normalized = _normalize_single_kid(kid)
    if normalized is None:
        raise ValueError(f"Invalid KID for init patch: {kid}")
    data = bytearray(input_path.read_bytes())
    positions = _tenc_default_kid_positions(data)
    if not positions:
        raise RuntimeError(f"init segment has no tenc default_KID to patch: {input_path}")
    kid_bytes = bytes.fromhex(normalized)
    changed = False
    for position in positions:
        if data[position : position + 16] != kid_bytes:
            data[position : position + 16] = kid_bytes
            changed = True
    output = Path(output_path) if output_path else bounded_path(
        input_path.with_name(f"{input_path.stem}.{normalized}.init{input_path.suffix}"),
        max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
    )
    if not changed and output == input_path:
        return input_path
    output.write_bytes(data)
    return output


def mp4_tenc_default_kids(input_path: str | Path) -> list[str]:
    try:
        return _read_mp4_metadata(input_path, mp4_tenc_default_kids_from_bytes)
    except OSError:
        return []


def mp4_tenc_default_kids_from_bytes(data: bytes | bytearray) -> list[str]:
    kids = [data[position : position + 16].hex() for position in _tenc_default_kid_positions(data)]
    return list(dict.fromkeys(kids))


def mp4_protected_tenc_default_kids_from_bytes(data: bytes | bytearray) -> list[str]:
    """Return only KIDs whose ``tenc`` box says samples are protected.

    A few providers put a default KID in an otherwise clear MP4 track for
    bookkeeping.  ``mp4_tenc_default_kids_from_bytes`` intentionally exposes
    every KID because callers such as init-KID patching need the raw metadata,
    but using those KIDs to infer encryption would mislabel clear tracks.  The
    downloader's encryption probe should use this protected-only variant.
    """
    kids: list[str] = []
    for position, size in _scan_box_ranges(data, b"tenc"):
        parsed = _parse_tenc_info(data[position : position + size])
        if not parsed or not parsed[0]:
            continue
        _is_protected, kid, _relative = parsed
        # A null default KID is a placeholder; playlist/sample-group KIDs apply.
        if kid != "0" * 32 and kid not in kids:
            kids.append(kid)
    return kids


def restamp_fragmented_mp4_timestamps(
    input_path: str | Path,
    next_decode_time: int | None = None,
    output_path: str | Path | None = None,
    min_duration_seconds: float | None = None,
    fallback_duration_seconds: float | None = None,
    fallback_duration_ticks: int | None = None,
    fragment_durations_seconds: list[float] | None = None,
    preserve_source_deltas: bool = False,
    normalize_large_composition_offsets: bool = False,
    timescale_hint: int | None = None,
) -> tuple[Path, int | None]:
    input_path = Path(input_path)
    output = Path(output_path) if output_path else input_path
    next_time = _rewrite_mp4_metadata(
        input_path, output,
        lambda data: _restamp_mp4_metadata(
            data, next_decode_time, min_duration_seconds, fallback_duration_seconds,
            fallback_duration_ticks, fragment_durations_seconds, preserve_source_deltas,
            normalize_large_composition_offsets, timescale_hint,
        ),
    )
    return output, next_time


def _restamp_mp4_metadata(
    data, next_decode_time, min_duration_seconds, fallback_duration_seconds,
    fallback_duration_ticks, fragment_durations_seconds, preserve_source_deltas,
    normalize_large_composition_offsets, timescale_hint,
):
    normalize_empty_c608_samples(data)
    tfdt_positions = _mp4_find_tfdt_positions(data)
    if not tfdt_positions:
        return next_decode_time

    current = next_decode_time if next_decode_time is not None else _mp4_first_tfdt_time(data)
    if fragment_durations_seconds is not None:
        timescale = timescale_hint or _mp4_fragment_timescale(data)
        if current is not None and timescale:
            durations = [int(round(max(0.0, duration) * timescale)) for duration in fragment_durations_seconds]
            if durations:
                patched_times: list[int] = []
                cursor = current
                last_duration = durations[-1]
                for index, position in enumerate(tfdt_positions):
                    patched_times.append(cursor)
                    _mp4_patch_tfdt(data, position, cursor)
                    cursor += durations[index] if index < len(durations) else last_duration
                _mp4_patch_top_level_sidx_values(data, patched_times)
                if normalize_large_composition_offsets:
                    _mp4_normalize_large_composition_offsets(data)
                next_time = current + sum(durations)
                if len(tfdt_positions) > len(durations):
                    next_time = cursor
                return next_time

    if preserve_source_deltas and fallback_duration_seconds is not None:
        timescale = timescale_hint or _mp4_fragment_timescale(data)
        source_times = _mp4_tfdt_times(data)
        if current is not None and timescale and source_times:
            first_source = source_times[0]
            patched_times = [current + max(0, source_time - first_source) for source_time in source_times]
            _mp4_patch_top_level_sidx_values(data, patched_times)
            for position, target_time in zip(tfdt_positions, patched_times, strict=False):
                _mp4_patch_tfdt(data, position, target_time)
            if normalize_large_composition_offsets:
                _mp4_normalize_large_composition_offsets(data)
            return current + int(round(max(0.0, fallback_duration_seconds) * timescale))

    if preserve_source_deltas and fallback_duration_ticks is not None:
        source_times = _mp4_tfdt_times(data)
        if current is not None and source_times:
            first_source = source_times[0]
            patched_times = [current + max(0, source_time - first_source) for source_time in source_times]
            _mp4_patch_top_level_sidx_values(data, patched_times)
            for position, target_time in zip(tfdt_positions, patched_times, strict=False):
                _mp4_patch_tfdt(data, position, target_time)
            if normalize_large_composition_offsets:
                _mp4_normalize_large_composition_offsets(data)
            return current + int(max(0, fallback_duration_ticks))

    durations = _mp4_sidx_durations(data) or _mp4_trun_durations(data)
    if current is None or not durations:
        if normalize_large_composition_offsets:
            _mp4_normalize_large_composition_offsets(data)
        return next_decode_time
    if len(durations) < len(tfdt_positions):
        durations.extend([durations[-1]] * (len(tfdt_positions) - len(durations)))
    if min_duration_seconds is not None:
        timescale = _mp4_sidx_timescale(data) or timescale_hint
        if timescale:
            minimum_duration = int(round(max(0.0, min_duration_seconds) * timescale))
            actual_duration = sum(durations)
            if minimum_duration > actual_duration:
                extra_duration = minimum_duration - actual_duration
                _mp4_extend_last_sidx_reference(data, extra_duration)
                if _mp4_stretch_trun_timing(data, minimum_duration):
                    durations[-1] = minimum_duration

    _mp4_patch_top_level_sidx(data, current)
    for index, position in enumerate(tfdt_positions):
        _mp4_patch_tfdt(data, position, current)
        current += durations[index]
    if normalize_large_composition_offsets:
        _mp4_normalize_large_composition_offsets(data)

    return current


def fragmented_mp4_decode_time(input_path: str | Path) -> int | None:
    try:
        return _read_mp4_metadata(input_path, _mp4_first_tfdt_time)
    except OSError:
        return None


def fragmented_mp4_timing(input_path: str | Path) -> tuple[int | None, int | None, int | None]:
    def read(data):
        durations = _mp4_sidx_durations(data) or _mp4_trun_durations(data)
        return _mp4_first_tfdt_time(data), _mp4_fragment_timescale(data), sum(durations) if durations else None

    try:
        return _read_mp4_metadata(input_path, read)
    except OSError:
        return None, None, None


def split_fragmented_mp4_init_media(
    input_path: str | Path,
    init_output_path: str | Path,
    media_output_path: str | Path,
) -> tuple[Path | None, Path]:
    input_path = Path(input_path)
    init_output = Path(init_output_path)
    media_output = Path(media_output_path)
    data = input_path.read_bytes()
    media_start = _mp4_media_start(data)
    if media_start is None or media_start <= 0:
        shutil.copyfile(input_path, media_output)
        return None, media_output

    init_data = data[:media_start]
    media_data = data[media_start:]
    init_path: Path | None = None
    if _has_box_type(init_data, b"moov"):
        init_output.write_bytes(init_data)
        init_path = init_output
    media_output.write_bytes(media_data)
    return init_path, media_output


@mux_step("prepare", "prepare mux inputs and command")
def mux_files(
    inputs: list[str | Path | MuxInput],
    output_path: str | Path,
    muxer: str = "auto",
    imports: list[MuxInput] | None = None,
    chapters_file: str | Path | None = None,
    *,
    force_vvc_mp4: bool = True,
    default_audio: str | None = None,
    default_subtitle: str | None = None,
) -> Path:
    primary = [_coerce_mux_input(item) for item in inputs]
    imported = imports or []
    all_inputs = [*primary, *imported]
    if not all_inputs:
        raise ValueError("No input files to mux.")
    output = Path(output_path)
    stereo_inputs = [item.path for item in all_inputs if stereo_configurations(item.path)]
    if stereo_inputs or any(item.is_3d for item in all_inputs):
        muxer = "mp4box"
    if muxer == "mp4box":
        require_mp4box()
        output = output.with_suffix(".mp4")
    if chapters_file and output.suffix.casefold() in {".ts", ".m2ts"}:
        raise ValueError(
            "Chapters cannot be embedded in an MPEG-TS output; choose MKV/MP4 or use --no-mux."
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    prepared_inputs, temp_dir = _prepare_mux_inputs(all_inputs, output, muxer=muxer)
    chapter_temp_dir: Path | None = None
    try:
        if any(item.is_3d for item in prepared_inputs) and not any(stereo_configurations(item.path) for item in prepared_inputs):
            raise RuntimeError("Selected 3D video has no stereo configuration; discard the old 2D track checkpoint and retry.")
        if muxer != "mp4box":
            _ensure_mux_free_space([item.path for item in prepared_inputs], output)
        selected = _select_muxer(muxer, output)
        vvc_video = _mux_inputs_include_vvc(prepared_inputs)
        vvc_mp4 = vvc_video and force_vvc_mp4
        if vvc_mp4 and output.suffix.lower() in {".mkv", ".mka", ".mks"}:
            # A VVC track written by mkvmerge is identified as V_QUICKTIME.
            # Keep the path's suffix truthful as well as selecting FFmpeg.
            output = output.with_suffix(".mp4")
        if vvc_mp4 and selected == "mkvmerge":
            if not shutil.which("ffmpeg"):
                raise RuntimeError(
                    "VVC muxing requires ffmpeg; mkvmerge cannot write a usable VVC track."
                )
            selected = "ffmpeg"
        elif selected == "mkvmerge" and muxer == "auto":
            executable = shutil.which("mkvmerge")
            if executable and shutil.which("ffmpeg") and (
                vvc_mp4 or not _mkvmerge_recognizes_inputs(executable, prepared_inputs)
            ):
                selected = "ffmpeg"
        chapter_path: Path | None = None
        if chapters_file:
            from .chapters import (
                load_chapters_file,
                write_ffmetadata,
                write_ogm_chapters,
            )

            chapters = load_chapters_file(chapters_file)
            if chapters:
                chapter_root = safe_temp_root(output.parent, max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT)
                chapter_root.mkdir(parents=True, exist_ok=True)
                chapter_temp_dir = Path(tempfile.mkdtemp(prefix="unidl_chapters_", dir=str(chapter_root)))
                if selected in {"mkvmerge", "mp4box"}:
                    chapter_path = write_ogm_chapters(
                        chapters, chapter_temp_dir / "chapters.txt"
                    )
                else:
                    chapter_path = write_ffmetadata(
                        chapters, chapter_temp_dir / "chapters.ffmeta"
                    )
        if selected == "mp4box":
            return _mux_mp4box(prepared_inputs, output, chapter_path, default_audio, default_subtitle)
        if selected == "mkvmerge":
            executable = shutil.which("mkvmerge")
            if not executable:
                raise RuntimeError("mkvmerge not found.")
            args = [executable, *mkvmerge_ui_language_args(executable), "--output", str(output)]
            if chapter_path is not None:
                args.extend(["--chapters", str(chapter_path)])
            audio_layout, chosen_audio, _mapped = (
                _mux_audio_layout(prepared_inputs, selected, executable, default_audio)
                if default_audio is not None else ([], None, [])
            )
            subtitle_layout, chosen_subtitle = (
                _mux_subtitle_layout(prepared_inputs, selected, executable, default_subtitle)
                if default_subtitle is not None else ([], None)
            )
            subtitle_sources = {source_index for source_index, _track_id, _stream in subtitle_layout}
            for input_index, item in enumerate(prepared_inputs):
                flags = []
                for source_index, track_id, stream in audio_layout:
                    if source_index == input_index:
                        flags.extend(["--default-track-flag", f"{track_id}:{'yes' if stream is chosen_audio else 'no'}"])
                        if item.language:
                            flags.extend(["--language", f"{track_id}:{normalize_mux_language(item.language)}"])
                        if item.name:
                            flags.extend(["--track-name", f"{track_id}:{item.name}"])
                for source_index, track_id, stream in subtitle_layout:
                    if source_index == input_index:
                        flags.extend(["--default-track-flag", f"{track_id}:{'yes' if stream is chosen_subtitle else 'no'}"])
                        flags.extend(["--forced-track", f"{track_id}:{'yes' if stream.extra.get('forced') else 'no'}"])
                        if item.language:
                            flags.extend(["--language", f"{track_id}:{normalize_mux_language(item.language)}"])
                        if item.name:
                            flags.extend(["--track-name", f"{track_id}:{item.name}"])
                metadata_item = (
                    replace(item, default=None, forced=None, language=None, name=None)
                    if (
                        (default_audio is not None and item.media_type == "audio")
                        or (default_subtitle is not None and input_index in subtitle_sources)
                    )
                    else item
                )
                imported_args = _mkvmerge_import_args(metadata_item)
                args.extend([*imported_args[:-1], *flags, imported_args[-1]])
        elif selected == "ffmpeg":
            executable = shutil.which("ffmpeg")
            if not executable:
                raise RuntimeError("ffmpeg not found.")
            args = [executable, "-hide_banner", "-y"]
            for item in prepared_inputs:
                if vvc_mp4:
                    # Tencent VVC transport can carry presentation-ordered
                    # timestamps. Regenerate them per input before FFmpeg
                    # writes the strictly ordered MP4 sample timeline.
                    args.extend(["-fflags", "+genpts"])
                if item.delay_ms:
                    args.extend(["-itsoffset", _ffmpeg_delay_value(item.delay_ms)])
                args.extend(["-i", str(item.path)])
            chapter_input = None
            if chapter_path is not None:
                chapter_input = len(prepared_inputs)
                args.extend(["-f", "ffmetadata", "-i", str(chapter_path)])
            for index, item in enumerate(prepared_inputs):
                if item.exclude_subtitles and not item.track_type_filter:
                    args.extend(["-map", f"{index}:v?", "-map", f"{index}:a?"])
                else:
                    args.extend(["-map", _ffmpeg_mux_map_spec(index, item)])
            subtitle_layout, chosen_subtitle = (
                _mux_subtitle_layout(prepared_inputs, selected, executable, default_subtitle)
                if default_subtitle is not None else ([], None)
            )
            subtitle_sources = {source_index for source_index, _track_id, _stream in subtitle_layout}
            if (default_audio is not None or default_subtitle is not None) and output.suffix.lower() not in {".ts", ".m2ts"}:
                # Probe every input to build the same output-stream map used
                # by the audio path.  A one-entry-per-input fallback is wrong
                # for a container carrying several streams (and shifts the
                # subtitle disposition indexes).
                audio_layout, chosen_audio, mapped = _mux_audio_layout(
                    prepared_inputs,
                    selected,
                    executable,
                    default_audio if default_audio is not None else "auto",
                )
                for output_index, (input_index, media_type) in enumerate(mapped):
                    item = prepared_inputs[input_index]
                    if item.media_type in {None, media_type, "subtitles", "text"}:
                        metadata_item = (
                            replace(item, default=None, forced=None, language=None, name=None)
                            if input_index in subtitle_sources
                            else item
                        )
                        args.extend(_ffmpeg_import_metadata_args(output_index, metadata_item))
                if default_audio is not None:
                    args.extend(_ffmpeg_default_audio_args(audio_layout, chosen_audio))
                if default_subtitle is not None:
                    args.extend(_ffmpeg_default_subtitle_args(subtitle_layout, chosen_subtitle))
            else:
                for index, item in enumerate(prepared_inputs):
                    args.extend(_ffmpeg_import_metadata_args(index, item))
            args.extend(["-c", "copy"])
            if output.suffix.lower() in {".mp4", ".mov", ".m4v"}:
                # MP4 cannot copy ASS/WebVTT/SubRip. mov_text is compatible,
                # but does not retain the complete ASS/WebVTT layout.
                args.extend(["-c:s", "mov_text"])
            if chapter_input is not None:
                args.extend(["-map_chapters", str(chapter_input)])
            if vvc_video:
                args.extend(["-tag:v", "vvc1"])
            if vvc_mp4:
                args.extend(["-avoid_negative_ts", "make_zero"])
            args.extend(mp4_copy_options(output))
            args.append(str(output))
        else:
            raise ValueError(f"Unsupported muxer: {muxer}")
        if selected == "mkvmerge":
            _run_mkvmerge_mux(args)
        else:
            _run_external(args, "muxing")
        return output
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if chapter_temp_dir is not None:
            shutil.rmtree(chapter_temp_dir, ignore_errors=True)


def _mux_mp4box(inputs, output, chapters, default_audio, default_subtitle) -> Path:
    executable = require_mp4box()
    input_paths = [item.path for item in inputs]
    stereo = any(item.is_3d for item in inputs) or any(stereo_configurations(path) for path in input_paths)
    # GPAC's default interleaving needs a full-sized temporary import file.
    _ensure_mux_free_space(input_paths, output, working_copies=1 if stereo else 2)
    catalog = [_probe_mux_tracks(item, "mp4box", executable) for item in inputs]
    catalog = [
        [
            track for track in tracks
            if (not item.track_type_filter or track.get("type") == item.track_type_filter)
            and not (item.exclude_subtitles and track.get("type") in {"subtitle", "subtitles", "text"})
        ]
        for item, tracks in zip(inputs, catalog, strict=True)
    ]
    audio, chosen_audio, _ = _mux_audio_layout(
        inputs, "mp4box", executable, default_audio or "auto", catalog=catalog,
    )
    subtitles, chosen_subtitle = _mux_subtitle_layout(
        inputs, "mp4box", executable, default_subtitle or "auto", catalog=catalog,
    )
    audio_flags = {(i, t): s is chosen_audio for i, t, s in audio}
    subtitle_flags = {(i, t): (s is chosen_subtitle, bool(s.extra.get("forced"))) for i, t, s in subtitles}
    # Stay on the output filesystem: publishing the finished MP4 must be a
    # rename, not another whole-file cross-volume copy. GPAC uses relative
    # short names below so long release names never enter its import syntax.
    root = output.parent
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="unidl_mp4box_", dir=root) as work:
        work = Path(work)
        target = work / "output.mp4"
        # Ordinary output uses GPAC's default interleaving, with moov first
        # and compatible brands derived from the imported track timing.
        # Keep the existing flat ISO import for MV-HEVC; -newfs can drop boxes.
        args = [executable, "-p", "0", "-noprog", "-new", *(["-flat"] if stereo else []), "-tmp", "."]
        metadata = []
        output_id = 0
        for index, item in enumerate(inputs):
            alias = work / f"input-{index:04d}{item.path.suffix}"
            reference = alias.name
            try:
                os.link(item.path, alias)
            except OSError:
                try:
                    alias.symlink_to(item.path.resolve())
                except OSError as exc:
                    # FAT/network volumes may support neither. Ordinary paths
                    # can be imported directly without copying the media.
                    original = str(item.path.resolve())
                    if any(char in original for char in "+#@\r\n") or ":" in original[2:]:
                        raise RuntimeError("MP4Box cannot safely import this special-character path without link support; move the input to a local filesystem.") from exc
                    reference = original
            source_tracks = catalog[index]
            for track in source_tracks:
                kind, track_id = track.get("type"), int(track["id"])
                if kind not in {"video", "audio", "subtitle", "subtitles", "text"}:
                    continue
                if item.exclude_subtitles and kind in {"subtitle", "subtitles", "text"}:
                    continue
                if item.track_type_filter and kind != item.track_type_filter:
                    continue
                output_id += 1
                identifier = track.get("mp4box_id")
                if identifier is not None:
                    identifier = int(str(identifier), 0)
                    selector = f"#trackID={identifier}"
                else:
                    # A raw audio/text import has no MP4 track ID. Never use
                    # an FFprobe zero-based stream index as an MP4 track ID.
                    if sum(t.get("type") == kind for t in source_tracks) != 1:
                        raise RuntimeError("MP4Box input has ambiguous track IDs; remux the source first.")
                    selector = "#" + kind if kind in {"audio", "video"} else ""
                options = f":ID={output_id}"
                if item.trim_start_ms:
                    options += f":start={item.trim_start_ms / 1000:.6f}"
                if item.delay_ms:
                    options += f":delay={item.delay_ms}"
                properties = track.get("properties") or {}
                language = item.language or properties.get("language")
                name = item.name or properties.get("track_name")
                if language:
                    options += f":lang={normalize_mux_language(language)}"
                default = item.default
                if kind == "audio":
                    if default_audio is not None:
                        default = audio_flags.get((index, track_id), False)
                    options += ":group=1"
                elif kind in {"subtitle", "subtitles", "text"}:
                    chosen, forced = subtitle_flags.get((index, track_id), (False, bool(item.forced)))
                    if default_subtitle is not None:
                        default = chosen
                    options += ":group=2"
                    if forced and item.path.suffix.lower() in {".srt", ".sub", ".ttxt"}:
                        options += ":txtflags=0xC0000000"
                    if forced:
                        metadata += ["-kind", f"{output_id}=urn:mpeg:dash:role:2011=forced-subtitle"]
                if default is not None:
                    options += ":disable=no" if default else ":disable"
                args += ["-add", reference + selector + options]
                if name:
                    metadata += ["-name", f"{output_id}={name}"]
        if not output_id:
            raise RuntimeError("No supported video, audio or subtitle tracks for MP4Box.")
        args += metadata
        if chapters is not None:
            shutil.copyfile(chapters, work / "chapters.txt")
            args += ["-chap", "chapters.txt"]
        args += [target.name]
        _run_external(args, "MP4Box muxing", cwd=work)
        if not target.is_file() or not target.stat().st_size:
            raise RuntimeError("MP4Box produced an empty output.")
        validate_stereo(input_paths, target)
        with mux_step("commit", "move MP4Box output to staging", tool="mp4box"):
            target.replace(output)
    return output


def _run_mkvmerge_mux(args: list[str]) -> None:
    # A syntactically valid tag can still be rejected by this mkvmerge
    # version's IANA registry (e.g. an unknown variant/script). The common
    # runner also accepts mkvmerge's status-1 warning when muxing actually
    # completed and produced a non-empty output; genuine errors reach this
    # retry loop.
    command = list(args)
    output = _mkvmerge_output_path(command)
    quiet = _mkvmerge_is_quiet(command)
    for _attempt in range(command.count("--language") + 2):
        policy = (
            _MkvmergeWarningPolicy(output, _snapshot_file_signature(output), quiet=quiet)
            if output is not None
            else None
        )
        policy_token = _MKVMERGE_WARNING_POLICY.set(policy)
        try:
            _run_external(command, "muxing")
            return
        except RuntimeError as exc:
            error_text = str(exc)
            if is_mkvmerge_ui_language_error(error_text, command):
                stripped = strip_mkvmerge_ui_language_args(command)
                if stripped != command:
                    if command:
                        _cache_disable_mkvmerge_ui_language(command[0])
                    command = stripped
                    continue
            match = re.search(
                r"is not a valid IETF BCP 47/RFC 5646 language tag in '--language ([0-9]+):([^']+)'",
                error_text,
            )
            if not match or match[2] == "und":
                raise
            changed = False
            for index, option in enumerate(command[:-1]):
                if option != "--language":
                    continue
                track, separator, tag = command[index + 1].partition(":")
                if separator and tag == match[2]:
                    command[index + 1] = f"{track}:und"
                    changed = True
            if not changed:
                raise
        finally:
            _MKVMERGE_WARNING_POLICY.reset(policy_token)


def _is_mkvmerge_executable(executable: str) -> bool:
    return PureWindowsPath(str(executable)).name.lower().removesuffix(".exe") == "mkvmerge"


def _mkvmerge_ui_language_value(args: Iterable[str] | None) -> str | None:
    if not args:
        return None
    items = list(args)
    for index, option in enumerate(items):
        if option == "--ui-language" and index + 1 < len(items):
            return items[index + 1] or None
        if option.startswith("--ui-language="):
            return option.split("=", 1)[1] or None
    return None


def is_mkvmerge_ui_language_error(text: str, args: Iterable[str] | None = None) -> bool:
    lowered = str(text or "").casefold()
    if any(marker in lowered for marker in _MKVMERGE_UI_LANGUAGE_ERROR_MARKERS):
        return True
    requested = _mkvmerge_ui_language_value(args)
    if requested and re.search(
        rf"(?<![a-z0-9_]){re.escape(requested.casefold())}(?![a-z0-9_])",
        lowered,
    ):
        return True
    return False


def strip_mkvmerge_ui_language_args(args: list[str]) -> list[str]:
    cleaned: list[str] = []
    index = 0
    while index < len(args):
        option = args[index]
        if option == "--ui-language":
            index += 2
            continue
        if option.startswith("--ui-language="):
            index += 1
            continue
        cleaned.append(option)
        index += 1
    return cleaned


def _mkvmerge_ui_language_cache_key(executable: str) -> tuple[str, tuple[int, int] | None]:
    resolved = str(executable or "")
    sig = _snapshot_file_signature(Path(resolved)) if resolved else None
    return (resolved, sig)


def _cache_disable_mkvmerge_ui_language(executable: str) -> None:
    if executable:
        _MKVMERGE_UI_LANGUAGE_CACHE[_mkvmerge_ui_language_cache_key(executable)] = ()


def mkvmerge_ui_language_args(executable: str) -> list[str]:
    """Return a verified English ``--ui-language`` flag for this mkvmerge binary, or ``[]``.

    POSIX builds of MKVToolNix typically accept ``en_US`` while Windows builds
    may accept ``en`` and portable builds without ``locale/`` reject both with
    exit status 2. Probing ``--ui-language <code> --version`` verifies the exact
    flag at runtime instead of relying on ``--ui-language list`` formatting.
    """
    if not executable or not _is_mkvmerge_executable(executable):
        return []
    key = _mkvmerge_ui_language_cache_key(executable)
    cached = _MKVMERGE_UI_LANGUAGE_CACHE.get(key)
    if cached is not None:
        return list(cached)
    chosen: tuple[str, ...] = ()
    for preferred in ("en_US", "en"):
        try:
            result = managed_run(
                [executable, "--ui-language", preferred, "--version"],
                capture_output=True,
                timeout=5,
            )
        except Exception:
            chosen = ()
            break
        if result.returncode == 0:
            chosen = ("--ui-language", preferred)
            break
    _MKVMERGE_UI_LANGUAGE_CACHE[key] = chosen
    return list(chosen)


def _mkvmerge_output_path(args: list[str]) -> Path | None:
    for index, option in enumerate(args):
        if option in {"--output", "-o"} and index + 1 < len(args):
            value = args[index + 1]
            if value:
                return Path(value)
        elif option.startswith("--output="):
            value = option.split("=", 1)[1]
            if value:
                return Path(value)
        elif option.startswith("-o="):
            value = option.split("=", 1)[1]
            if value:
                return Path(value)
    return None


def _mkvmerge_is_quiet(args: list[str]) -> bool:
    return any(option in {"-q", "--quiet"} for option in args)


def _snapshot_file_signature(path: Path | None) -> tuple[int, int] | None:
    if path is None:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _combine_process_output(stdout: bytes | str | None, stderr: bytes | str | None) -> str:
    parts: list[str] = []
    for stream in (stderr, stdout):
        if not stream:
            continue
        decoded = (
            stream.decode("utf-8", errors="replace")
            if isinstance(stream, (bytes, bytearray))
            else str(stream)
        )
        if decoded.strip():
            parts.append(decoded)
    return "\n".join(parts)


def _is_ebml_header(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(4) == _EBML_HEADER_MAGIC
    except OSError:
        return False


def _sanitize_mkvmerge_warning(line: str) -> str:
    return re.sub(r"'[^']*'", "'<path>'", line).strip()[:220]


def _record_mkvmerge_warnings(warning_lines: list[str]) -> None:
    from ..core.diagnostics import current_recorder

    recorder = current_recorder()
    if recorder is None or not warning_lines:
        return
    sanitized = [_sanitize_mkvmerge_warning(line) for line in warning_lines[:5]]
    summary = " | ".join(sanitized)
    recorder.record_event(
        "mux.warning",
        tool="mkvmerge",
        warning_count=len(warning_lines),
        warnings=sanitized,
        mirror_text=f"mkvmerge completed with {len(warning_lines)} warning(s): {summary}",
    )


def _mkvmerge_warning_lines_if_safe(text: str, *, quiet: bool = False) -> list[str] | None:
    """Return non-fatal mkvmerge warning lines when a status-1 run completed cleanly.

    Check line prefixes rather than arbitrary substrings so movie/file names
    like ``Trial and Error`` or ``Mission Failed`` cannot cause false failures,
    and require mkvmerge's completion line (unless ``-q``/``--quiet`` was used)
    so a process killed mid-mux with exit status 1 is never treated as success.
    """
    lines = [
        line.strip()
        for line in re.split(r"[\r\n]+", text or "")
        if line.strip()
    ]
    if not lines:
        return None
    warning_lines: list[str] = []
    completed = quiet
    for line in lines:
        lowered = line.casefold()
        if lowered.startswith(_MKVMERGE_ERROR_PREFIXES):
            return None
        if lowered.startswith(_MKVMERGE_WARNING_PREFIXES):
            warning_lines.append(line)
        if not completed and lowered.startswith(_MKVMERGE_COMPLETION_PREFIXES):
            completed = True
    if not warning_lines or not completed:
        return None
    for line in warning_lines:
        _, _, body = line.partition(":")
        # Strip single-quoted filenames/track names before inspecting warning text.
        scrubbed = re.sub(r"'[^']*'", " ", body).casefold()
        if any(marker in scrubbed for marker in _MKVMERGE_FATAL_WARNING_MARKERS):
            return None
    return warning_lines


def _mkvmerge_warning_is_nonfatal(text: str, *, quiet: bool = False) -> bool:
    return _mkvmerge_warning_lines_if_safe(text, quiet=quiet) is not None


def mkvmerge_warning_exit_is_safe(
    args: list[str],
    returncode: int,
    text: str,
    *,
    output: Path | None = None,
    previous_signature: tuple[int, int] | None = None,
    quiet: bool | None = None,
) -> bool:
    """Return whether a mkvmerge exit-1 result represents a completed, safe mux."""
    if returncode != 1 or not args or not _is_mkvmerge_executable(args[0]):
        return False
    target = output if output is not None else _mkvmerge_output_path(args)
    if target is None:
        return False
    is_quiet = _mkvmerge_is_quiet(args) if quiet is None else quiet
    warnings = _mkvmerge_warning_lines_if_safe(text, quiet=is_quiet)
    if not warnings:
        return False
    signature = _snapshot_file_signature(target)
    if signature is None or signature[1] <= 0:
        return False
    if previous_signature is not None and signature == previous_signature:
        return False
    if is_quiet and not _is_ebml_header(target):
        return False
    _record_mkvmerge_warnings(warnings)
    return True


def _probe_mux_tracks(item: MuxInput, muxer: str, executable: str) -> list[dict]:
    """Read local container headers so embedded/sidecar audio is counted too."""
    if item.path.suffix.lower() in {".srt", ".vtt", ".ass", ".ssa"}:
        return [{"id": 0, "type": "subtitle"}]
    if muxer == "mkvmerge":
        command = [executable, "--identification-format", "json", "--identify", str(item.path)]
    elif probe := shutil.which("ffprobe"):
        command = [
            probe, "-v", "error", "-show_entries",
            "stream=index,id,codec_type,codec_name,channels,bit_rate:stream_tags=language,title:stream_disposition=default,forced",
            "-of", "json", str(item.path),
        ]
    else:
        if muxer == "mp4box":
            raise RuntimeError("ffprobe not found; install FFmpeg/ffprobe to identify MP4Box input tracks.")
        # ffprobe normally accompanies ffmpeg, but it is not a new requirement.
        with mux_tool_step(executable, "identify mux input using FFmpeg"):
            result = managed_run([executable, "-hide_banner", "-i", str(item.path)], capture_output=True, timeout=15)
        text = result.stderr.decode("utf-8", errors="replace")
        tracks = []
        for match in re.finditer(r"Stream #0:(\d+)(?:\[[^\]]*\])?(?:\(([^)]*)\))?[^\n]*?: (Audio|Video|Subtitle): ([^\n]+)", text):
            tracks.append({
                "id": int(match[1]), "type": match[3].casefold(), "codec": match[4].split(",", 1)[0],
                "properties": {"language": match[2], "default_track": "(default)" in match[0]},
            })
        if not tracks:
            raise RuntimeError("Could not identify mux input tracks to set the default audio.")
        return tracks
    with mux_tool_step(command[0], "identify mux input tracks"):
        result = managed_run(command, capture_output=True, timeout=15)
        if result.returncode > (1 if muxer == "mkvmerge" else 0):
            raise RuntimeError("Could not identify mux input tracks to set the default audio.")
        document = json.loads(result.stdout)
    if muxer == "mkvmerge":
        return document.get("tracks") or []
    return [
        {
            "id": track["index"], "type": track.get("codec_type"), "codec": track.get("codec_name"),
            "mp4box_id": track.get("id"),
            "properties": {
                "language": (track.get("tags") or {}).get("language"),
                "track_name": (track.get("tags") or {}).get("title"),
                "default_track": (track.get("disposition") or {}).get("default"),
                "forced_track": (track.get("disposition") or {}).get("forced"),
                "audio_channels": track.get("channels"), "bit_rate": track.get("bit_rate"),
            },
        }
        for track in document.get("streams") or []
    ]


def _mux_audio_layout(inputs: list[MuxInput], muxer: str, executable: str, preference: str, *, catalog=None):
    """Resolve one actual output audio, including audio embedded in video inputs."""
    from .models import StreamInfo
    from .mux_audio import resolve_default_audio

    layout = []
    preferred = []
    mapped = []
    for input_index, item in enumerate(inputs):
        for track in catalog[input_index] if catalog is not None else _probe_mux_tracks(item, muxer, executable):
            media_type = track.get("type")
            if item.exclude_subtitles and media_type in {"subtitle", "subtitles"}:
                continue
            if item.track_type_filter and media_type != item.track_type_filter:
                continue
            mapped.append((input_index, media_type))
            if media_type != "audio":
                continue
            properties = track.get("properties") or {}
            logical_audio = item.media_type == "audio"
            stream = StreamInfo(
                manifest_type="file", media_type="audio",
                language=item.language or properties.get("language"),
                name=item.name or properties.get("track_name"),
                codecs=item.codecs or track.get("codec"),
                channels=str(properties.get("audio_channels") or "") or None,
                bandwidth=int(properties.get("bit_rate") or 0),
                extra={"default": item.default if logical_audio else properties.get("default_track")},
            )
            layout.append((input_index, int(track["id"]), stream))
            if logical_audio and item.default is True:
                preferred.append(stream)
    candidates = preferred or [stream for _, _, stream in layout]
    # The picker already resolved its typed audio. Keep that identity even when
    # an unrelated embedded/sidecar audio has a default flag in its own file.
    choice = resolve_default_audio(candidates, "auto" if preferred else preference)
    return layout, choice.stream, mapped


def _mux_subtitle_layout(inputs: list[MuxInput], muxer: str, executable: str, preference: str, *, catalog=None):
    """Resolve one default subtitle from the subtitle tracks in mux inputs."""
    from .models import StreamInfo
    from .mux_subtitle import resolve_default_subtitle

    layout = []
    for input_index, item in enumerate(inputs):
        if item.exclude_subtitles:
            continue
        for track in catalog[input_index] if catalog is not None else _probe_mux_tracks(item, muxer, executable):
            media_type = track.get("type")
            if media_type not in {"subtitle", "subtitles", "text"}:
                continue
            properties = track.get("properties") or {}
            stream = StreamInfo(
                manifest_type="file",
                media_type="subtitle",
                language=item.language or properties.get("language"),
                name=item.name or properties.get("track_name"),
                codecs=item.codecs or track.get("codec"),
                role=item.kind,
                group_id=item.kind,
                extra={
                    "default": item.default if item.default is not None else properties.get("default_track"),
                    "forced": item.forced if item.forced is not None else properties.get("forced_track"),
                    "subtitle_kind": item.kind or "normal",
                    "subtitle_original": item.original,
                },
            )
            layout.append((input_index, int(track["id"]), stream))
    choice = resolve_default_subtitle(
        [stream for _, _, stream in layout],
        preference,
    )
    return layout, choice.stream


def _ffmpeg_default_audio_args(layout, chosen) -> list[str]:
    args = []
    for audio_index, (_, _, stream) in enumerate(layout):
        args.extend([
            f"-disposition:a:{audio_index}", "+default" if stream is chosen else "-default",
        ])
        if stream.language:
            args.extend([f"-metadata:s:a:{audio_index}", f"language={normalize_mux_language(stream.language)}"])
        if stream.name:
            args.extend([f"-metadata:s:a:{audio_index}", f"title={stream.name}"])
    return args


def _ffmpeg_default_subtitle_args(layout, chosen) -> list[str]:
    args = []
    for subtitle_index, (_, _, stream) in enumerate(layout):
        dispositions = []
        if stream is chosen:
            dispositions.append("default")
        if stream.extra.get("forced"):
            dispositions.append("forced")
        args.extend([
            f"-disposition:s:{subtitle_index}", "+".join(dispositions) if dispositions else "0",
        ])
        if stream.language:
            args.extend([f"-metadata:s:s:{subtitle_index}", f"language={normalize_mux_language(stream.language)}"])
        if stream.name:
            args.extend([f"-metadata:s:s:{subtitle_index}", f"title={stream.name}"])
    return args


def _coerce_mux_input(item: str | Path | MuxInput) -> MuxInput:
    if isinstance(item, MuxInput):
        return item
    return MuxInput(path=Path(item))


def _prepare_mux_inputs(inputs: list[MuxInput], output: Path, *, muxer="auto") -> tuple[list[MuxInput], Path | None]:
    # External service subtitles bypass the downloaded-track conversion stage.
    # FFmpeg/mkvmerge cannot read standalone TTML/EBU-TT XML as mux inputs.
    xml_subtitles = {".xml", ".ttml", ".dfxp"}
    if muxer == "mp4box":
        # Use broadly playable tx3g, rather than WVTT which some demuxers
        # expose as data. MP4Box cannot import standalone ASS/SSA either.
        xml_subtitles |= {".ass", ".ssa", ".vtt"}
    # Older completed-track checkpoints may contain a compressed MP4 init
    # followed by ordinary media bytes. Repair only a verified init member,
    # never ask a muxer to skip the bytes and guess the elementary stream.
    compressed_inits = {
        index: prefix
        for index, item in enumerate(inputs, start=1)
        if item.path.suffix.lower() in MEDIA_SUFFIXES and item.path.is_file()
        if (prefix := _gzip_mp4_init_prefix(item.path)) is not None
    }
    if not any(
        (muxer != "mp4box" and item.trim_start_ms and item.trim_start_ms > 0)
        or item.path.suffix.lower() in xml_subtitles
        for item in inputs
    ) and not compressed_inits:
        return inputs, None
    # Avoid duplicating the release name in Windows temporary paths.
    temp_root = safe_temp_root(output.parent, max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT)
    temp_root.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="unidl_mux_", dir=str(temp_root)))
    prepared: list[MuxInput] = []
    try:
        for index, item in enumerate(inputs, start=1):
            if index in compressed_inits:
                normalized = temp_dir / f"{index:02d}.init.mp4"
                with normalized.open("wb") as target:
                    _copy_gzip_mp4_init(item.path, target, compressed_inits[index])
                item = replace(item, path=normalized)
            if item.path.suffix.lower() in xml_subtitles:
                subtitle_format = "ass" if output.suffix.lower() in {".mkv", ".mka", ".mks"} else "srt"
                converted = temp_dir / f"{index:02d}.{subtitle_format}"
                try:
                    convert_subtitle_file(item.path, output_format=subtitle_format, output_path=converted, auto_fix=False)
                    if not converted.is_file() or not converted.stat().st_size:
                        raise SubtitleConversionError("no subtitle cues were produced")
                except (SubtitleConversionError, OSError) as exc:
                    raise SubtitleConversionError(
                        f"Could not prepare subtitle {item.path.name} for muxing: {exc}"
                    ) from exc
                item = replace(item, path=converted, media_type="subtitles", codecs=subtitle_format)
            if muxer != "mp4box" and item.trim_start_ms and item.trim_start_ms > 0:
                suffix = item.path.suffix or ".mp4"
                trimmed = temp_dir / f"{index:02d}.trim{suffix}"
                _trim_mux_input(item.path, trimmed, item.trim_start_ms)
                item = replace(item, path=trimmed, trim_start_ms=None)
            prepared.append(item)
    except BaseException:
        # Preparation happens before mux_files' try/finally owns this directory.
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return prepared, temp_dir


def copy_gzip_mp4_init(input_path: Path, output) -> bool:
    """Copy a verified gzip MP4 init followed by unchanged media, if present.

    Some origins gzip the init resource independently, even without a matching
    HTTP Content-Encoding. Keep wire parts intact for byte-count/resume checks;
    decompress only during assembly. This also handles an old joined checkpoint.
    """
    prefix = _gzip_mp4_init_prefix(input_path)
    if prefix is None:
        return False
    _copy_gzip_mp4_init(input_path, output, prefix)
    return True


def _gzip_mp4_init_prefix(path: Path) -> tuple[bytes, int] | None:
    # Bound both the network-sized prefix and decoded header. Do not read a
    # multi-gigabyte track into memory or expand an unbounded gzip member.
    max_wire = 1024 * 1024
    max_decoded = 16 * 1024 * 1024
    with path.open("rb") as source:
        if source.read(3) != b"\x1f\x8b\x08":
            return None
        source.seek(0)
        decoder = zlib.decompressobj(31)
        decoded = bytearray()
        read = 0
        try:
            while not decoder.eof:
                chunk = source.read(min(65536, max_wire - read))
                if not chunk:
                    raise RuntimeError("Truncated or oversized gzip MP4 initialization data")
                read += len(chunk)
                decoded.extend(decoder.decompress(chunk, max_decoded - len(decoded) + 1))
                if len(decoded) > max_decoded:
                    raise RuntimeError("Oversized gzip MP4 initialization data")
        except zlib.error as exc:
            raise RuntimeError("Invalid gzip MP4 initialization data") from exc
    boxes = list(_mp4_boxes(decoded))
    types = {box_type for _position, _size, box_type, _header in boxes}
    if (
        not boxes or boxes[0][2] != b"ftyp" or b"moov" not in types
        or types & {b"mdat", b"moof"}
        or sum(size for _position, size, _type, _header in boxes) != len(decoded)
    ):
        return None
    return bytes(decoded), read - len(decoder.unused_data)


def _copy_gzip_mp4_init(path: Path, output, prefix: tuple[bytes, int]) -> None:
    decoded, compressed_size = prefix
    output.write(decoded)
    with path.open("rb") as source:
        source.seek(compressed_size)
        shutil.copyfileobj(source, output, length=1024 * 1024)


def _trim_mux_input(input_path: Path, output_path: Path, trim_start_ms: int) -> None:
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("ffmpeg not found; mux input trimming needs ffmpeg.")
    _run_external(
        [
            executable,
            "-hide_banner",
            "-y",
            "-i",
            str(input_path),
            "-ss",
            _ffmpeg_delay_value(trim_start_ms),
            "-map",
            "0",
            "-c",
            "copy",
            "-avoid_negative_ts",
            "make_zero",
            *mp4_copy_options(output_path),
            str(output_path),
        ],
        "mux input trimming",
    )


def repackage_ffmpeg(input_path: str | Path, output_path: str | Path | None = None, *, preserve_subtitles: bool = False) -> Path:
    if stereo_configurations(Path(input_path)):
        output = Path(output_path) if output_path else Path(input_path).with_suffix(".repack.mp4")
        return mux_files([MuxInput(Path(input_path), is_3d=True)], output, muxer="mp4box")
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("ffmpeg not found.")
    input_path = Path(input_path)
    output = Path(output_path) if output_path else bounded_path(
        input_path.with_name(f"{input_path.stem}.repack{input_path.suffix}"),
        max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
    )
    maps = ["-map", "0:v?", "-map", "0:a?", "-map", "0:s?"] if preserve_subtitles else []
    options = mp4_copy_options(output, subtitle_source=input_path if preserve_subtitles else None)
    _run_external(
        [executable, "-hide_banner", "-y", "-i", str(input_path), "-c", "copy", *maps, *options, str(output)],
        "repackaging",
    )
    if preserve_subtitles and "mov" in options and input_path != output:
        preserve_section_dovi([input_path], output)
    return output


def concat_media_files(
    inputs: list[str | Path], output_path: str | Path, *,
    preserve_subtitles: bool = False,
    audio_period_durations: list[float] | None = None,
) -> Path:
    if audio_period_durations is not None and (
        len(inputs) != len(audio_period_durations)
        or not all(math.isfinite(duration) and duration > 0 for duration in audio_period_durations)
    ):
        raise ValueError("Audio period windows do not match the section files.")
    if any(stereo_configurations(Path(path)) for path in inputs):
        output = Path(output_path)
        _ensure_output_free_space(_paths_total_size([Path(path) for path in inputs]), output, "3D section concat output")
        return join_stereo_sections([Path(path) for path in inputs], output)
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("ffmpeg not found.")
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    input_bytes = _paths_total_size([Path(path) for path in inputs])
    _ensure_output_free_space(input_bytes * (2 if audio_period_durations is not None else 1), output, "section concat output")
    fd, temporary_name = tempfile.mkstemp(prefix=".unidl-concat-", suffix=output.suffix, dir=output.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    list_path = None
    audio_work = None
    try:
        if audio_period_durations is not None:
            # MP4 edit lists can expose negative AAC preroll. The concat
            # demuxer preserves those packets even with an inpoint of zero,
            # which can make DTS run backward at the next Period. Stream-copy
            # each audible window first, retaining the input edit list's clock.
            audio_work = tempfile.TemporaryDirectory(prefix=".unidl-audio-periods-", dir=output.parent)
            inputs = _trim_aac_periods(executable, inputs, audio_period_durations, Path(audio_work.name))
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as list_file:
            list_path = Path(list_file.name)
            for index, item in enumerate(inputs):
                list_file.write(f"file '{_ffmpeg_concat_path(Path(item))}'\n")
                if audio_period_durations is not None:
                    duration = audio_period_durations[index]
                    # AAC sections start at zero. Drop packets starting beyond
                    # this DASH window and do not use padding to start the next.
                    list_file.write(f"inpoint 0\noutpoint {duration:.6f}\nduration {duration:.6f}\n")
        _run_external(
            [
                executable,
                "-hide_banner",
                "-y",
                "-xerror",
                "-fflags",
                "+genpts",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_path),
                *(["-map", "0:v?", "-map", "0:a?", "-map", "0:s?"] if preserve_subtitles else []),
                *(["-f", "mp4"] if not preserve_subtitles and output.suffix.lower() == ".m4a" else []),
                *(["-map", "0:a:0"] if audio_period_durations is not None else []),
                "-c",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
                *mp4_copy_options(output, subtitle_source=Path(inputs[0]) if preserve_subtitles and inputs else None),
                str(temporary),
            ],
            "section concat",
            reject_demux_errors=True,
        )
        if not temporary.stat().st_size:
            raise RuntimeError("section concat produced an empty output")
        if audio_period_durations is None:
            preserve_section_dovi([Path(item) for item in inputs], temporary)
        temporary.replace(output)
    finally:
        if audio_work is not None:
            audio_work.cleanup()
        for path in (temporary, list_path):
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
    return output


def _trim_aac_periods(
    executable: str, inputs: list[str | Path], durations: list[float], work: Path,
) -> list[Path]:
    outputs = []
    for index, (source, duration) in enumerate(zip(inputs, durations, strict=True)):
        output = work / f"{index:04d}.m4a"
        _run_external(
            [
                executable, "-hide_banner", "-y", "-xerror", "-i", str(source), "-map", "0:a:0",
                "-ss", "0", "-t", f"{duration:.6f}", "-c:a", "copy", "-avoid_negative_ts", "disabled",
                str(output),
            ],
            "DASH audio period trim",
            reject_demux_errors=True,
        )
        outputs.append(output)
    return outputs


def _decrypted_output_path(input_path: Path) -> Path:
    suffix = input_path.suffix.lower()
    if suffix in MEDIA_SUFFIXES:
        return bounded_path(
            input_path.with_name(f"{input_path.stem}.dec{input_path.suffix}"),
            max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
        )
    return bounded_path(
        input_path.with_name(input_path.name + ".dec.mp4"),
        max_length=WINDOWS_INTERMEDIATE_PATH_LIMIT,
    )


def _split_mux_import(value: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    quote: str | None = None
    for index, char in enumerate(value):
        if char in {"'", '"'}:
            quote = None if quote == char else (char if quote is None else quote)
            current.append(char)
            continue
        if quote is None and char in {":", ","} and _looks_like_mux_separator(value, index, char):
            part = "".join(current).strip()
            if part:
                parts.append(part)
            current = []
            continue
        current.append(char)
    part = "".join(current).strip()
    if part:
        parts.append(part)
    return parts or [value]


def _looks_like_mux_separator(value: str, current_length: int, separator: str) -> bool:
    position = current_length
    if position >= len(value) or value[position] != separator:
        return False
    rest = value[position + 1 :].lstrip()
    return bool(re.match(r"(path|file|input|lang|language|name|title|default|forced|kind|subtitle_kind|original)=", rest, flags=re.IGNORECASE))


def _bool_option(value: str | None) -> bool | None:
    if value is None or value == "":
        return None
    if value.lower() in {"1", "true", "yes", "y", "on"}:
        return True
    if value.lower() in {"0", "false", "no", "n", "off"}:
        return False
    return None


def _mkvmerge_import_args(item: MuxInput) -> list[str]:
    args: list[str] = []
    if item.exclude_subtitles and not item.track_type_filter:
        args.append("--no-subtitles")
    if item.track_type_filter == "video":
        args.extend(["--no-audio", "--no-subtitles", "--no-buttons"])
    elif item.track_type_filter == "audio":
        args.extend(["--no-video", "--no-subtitles", "--no-buttons"])
    if item.language:
        args.extend(["--language", f"0:{normalize_mux_language(item.language)}"])
    if item.name:
        args.extend(["--track-name", f"0:{item.name}"])
    if item.default is not None:
        args.extend(["--default-track", f"0:{'yes' if item.default else 'no'}"])
    if item.forced is not None:
        args.extend(["--forced-track", f"0:{'yes' if item.forced else 'no'}"])
    if item.delay_ms:
        args.extend(["--sync", f"0:{item.delay_ms}"])
    args.append(str(item.path))
    return args


def _ffmpeg_mux_map_spec(input_index: int, item: MuxInput) -> str:
    if item.track_type_filter == "video":
        return f"{input_index}:v"
    if item.track_type_filter == "audio":
        return f"{input_index}:a"
    return str(input_index)


def _ffmpeg_delay_value(delay_ms: int) -> str:
    seconds = delay_ms / 1000
    return f"{seconds:.3f}".rstrip("0").rstrip(".")


def _ffmpeg_import_metadata_args(output_index: int, item: MuxInput) -> list[str]:
    args: list[str] = []
    if item.language:
        args.extend([f"-metadata:s:{output_index}", f"language={normalize_mux_language(item.language)}"])
    if item.name:
        args.extend([f"-metadata:s:{output_index}", f"title={item.name}"])
    if item.default is not None or item.forced is not None:
        disposition = []
        if item.default:
            disposition.append("default")
        if item.forced:
            disposition.append("forced")
        args.extend([f"-disposition:{output_index}", "+".join(disposition) if disposition else "0"])
    return args


def _patch_encrypted_sample_entries(data: bytearray) -> bool:
    changed = False
    for position, size in _scan_box_ranges(data, b"encv") + _scan_box_ranges(data, b"enca"):
        box_end = position + size
        original_format = _sample_entry_original_format(data, position, box_end)
        if original_format:
            data[position + 4 : position + 8] = original_format
            changed = True
        if _patch_tenc_clear_state(data, position, box_end):
            changed = True
        if _neutralize_sample_entry_protection(data, position, box_end):
            changed = True
    return changed


def _sample_entry_original_format(data: bytes | bytearray, start: int, end: int) -> bytes | None:
    for position, _size in _scan_box_ranges(data[start:end], b"frma"):
        absolute = start + position
        if absolute + 12 <= end:
            return bytes(data[absolute + 8 : absolute + 12])
    return None


def _patch_tenc_clear_state(data: bytearray, start: int, end: int) -> bool:
    changed = False
    for position, size in _scan_box_ranges(data[start:end], b"tenc"):
        absolute = start + position
        if absolute + size > end:
            continue
        selected: tuple[int, int] | None = None
        for protected_offset, iv_size_offset in ((14, 15), (13, 14)):
            if absolute + iv_size_offset >= len(data):
                continue
            protected = data[absolute + protected_offset]
            iv_size = data[absolute + iv_size_offset]
            if protected != 0 and iv_size in {0, 8, 16}:
                selected = (protected_offset, iv_size_offset)
                break
        if selected is None:
            continue
        protected_offset, iv_size_offset = selected
        is_protected_position = absolute + protected_offset
        iv_size_position = absolute + iv_size_offset
        if data[is_protected_position] != 0:
            data[is_protected_position] = 0
            changed = True
        if data[iv_size_position] != 0:
            data[iv_size_position] = 0
            changed = True
    return changed


def _neutralize_sample_entry_protection(data: bytearray, start: int, end: int) -> bool:
    changed = False
    for position, size in _scan_box_ranges(data[start:end], b"sinf"):
        absolute = start + position
        if absolute + size > end:
            continue
        data[absolute + 4 : absolute + 8] = b"free"
        changed = True
    return changed


_MP4_CONTAINER_BOXES = {
    b"moov",
    b"trak",
    b"mdia",
    b"minf",
    b"stbl",
    b"edts",
    b"moof",
    b"traf",
    b"mvex",
    b"meta",
    b"sinf",
    b"schi",
}


_MP4_MEDIA_BOXES = {
    b"styp",
    b"sidx",
    b"moof",
    b"mdat",
    b"emsg",
    b"prft",
}


def _mp4_boxes(data: bytes | bytearray, start: int = 0, end: int | None = None):
    end = len(data) if end is None else end
    position = start
    while position + 8 <= end:
        size = int.from_bytes(data[position : position + 4], "big")
        box_type = bytes(data[position + 4 : position + 8])
        header_size = 8
        if size == 1:
            if position + 16 > end:
                break
            size = int.from_bytes(data[position + 8 : position + 16], "big")
            header_size = 16
        elif size == 0:
            size = end - position
        if size < header_size or position + size > end:
            break
        yield position, size, box_type, header_size
        position += size


def _mp4_find_tfdt_positions(data: bytes | bytearray) -> list[int]:
    positions: list[int] = []

    def walk(start: int, end: int) -> None:
        for position, size, box_type, header_size in _mp4_boxes(data, start, end):
            if box_type == b"tfdt":
                positions.append(position)
            if box_type in _MP4_CONTAINER_BOXES:
                child_start = position + header_size + (4 if box_type == b"meta" else 0)
                walk(child_start, position + size)

    walk(0, len(data))
    return positions


def _mp4_media_start(data: bytes | bytearray) -> int | None:
    for position, _size, box_type, _header_size in _mp4_boxes(data):
        if box_type in _MP4_MEDIA_BOXES:
            return position
    return None


def _mp4_first_tfdt_time(data: bytes | bytearray) -> int | None:
    positions = _mp4_find_tfdt_positions(data)
    if not positions:
        return None
    return _mp4_tfdt_time_at(data, positions[0])


def _mp4_tfdt_times(data: bytes | bytearray) -> list[int]:
    times: list[int] = []
    for position in _mp4_find_tfdt_positions(data):
        value = _mp4_tfdt_time_at(data, position)
        if value is not None:
            times.append(value)
    return times


def _mp4_tfdt_time_at(data: bytes | bytearray, position: int) -> int | None:
    payload = position + 8
    if payload + 8 > len(data):
        return None
    version = data[payload]
    if version == 1:
        if payload + 12 > len(data):
            return None
        return int.from_bytes(data[payload + 4 : payload + 12], "big")
    return int.from_bytes(data[payload + 4 : payload + 8], "big")


def _mp4_patch_tfdt(data: bytearray, position: int, value: int) -> None:
    payload = position + 8
    version = data[payload]
    if version == 1:
        data[payload + 4 : payload + 12] = int(value).to_bytes(8, "big")
    else:
        data[payload + 4 : payload + 8] = int(value).to_bytes(4, "big")


def _mp4_patch_top_level_sidx(data: bytearray, value: int) -> None:
    _mp4_patch_top_level_sidx_values(data, [value])


def _mp4_patch_top_level_sidx_values(data: bytearray, values: list[int]) -> None:
    value_index = 0
    for position, _size, box_type, header_size in _mp4_boxes(data):
        if box_type != b"sidx":
            continue
        if value_index >= len(values):
            return
        value = values[value_index]
        value_index += 1
        payload = position + header_size
        version = data[payload]
        earliest_offset = payload + 4 + 4 + 4
        if version == 1:
            data[earliest_offset : earliest_offset + 8] = int(value).to_bytes(8, "big")
        else:
            data[earliest_offset : earliest_offset + 4] = int(value).to_bytes(4, "big")


def _mp4_fragment_timescale(data: bytes | bytearray) -> int | None:
    return _mp4_sidx_timescale(data) or _mp4_mdhd_timescale(data)


def _mp4_sidx_timescale(data: bytes | bytearray) -> int | None:
    for position, _size, box_type, header_size in _mp4_boxes(data):
        if box_type != b"sidx":
            continue
        payload = position + header_size
        if payload + 12 <= len(data):
            return int.from_bytes(data[payload + 8 : payload + 12], "big")
    return None


def _mp4_mdhd_timescale(data: bytes | bytearray) -> int | None:
    def walk(start: int, end: int) -> int | None:
        for position, size, box_type, header_size in _mp4_boxes(data, start, end):
            if box_type == b"mdhd":
                payload = position + header_size
                if payload + 4 > len(data):
                    return None
                version = data[payload]
                timescale_offset = payload + 20 if version == 1 else payload + 12
                if timescale_offset + 4 <= position + size:
                    timescale = int.from_bytes(data[timescale_offset : timescale_offset + 4], "big")
                    return timescale or None
                return None
            if box_type in _MP4_CONTAINER_BOXES:
                child_start = position + header_size + (4 if box_type == b"meta" else 0)
                found = walk(child_start, position + size)
                if found:
                    return found
        return None

    return walk(0, len(data))


def _mp4_extend_last_sidx_reference(data: bytearray, extra_duration: int) -> bool:
    target: tuple[int, int] | None = None
    for position, size, box_type, header_size in _mp4_boxes(data):
        if box_type != b"sidx":
            continue
        payload = position + header_size
        version = data[payload]
        cursor = payload + 4 + 4 + 4
        cursor += 8 if version == 1 else 4
        cursor += 8 if version == 1 else 4
        cursor += 2
        if cursor + 2 > position + size:
            continue
        reference_count = int.from_bytes(data[cursor : cursor + 2], "big")
        cursor += 2
        for _ in range(reference_count):
            if cursor + 12 > position + size:
                break
            target = (cursor + 4, int.from_bytes(data[cursor + 4 : cursor + 8], "big"))
            cursor += 12
    if target is None:
        return False
    offset, value = target
    data[offset : offset + 4] = int(value + extra_duration).to_bytes(4, "big")
    return True


def _mp4_sidx_durations(data: bytes | bytearray) -> list[int]:
    durations: list[int] = []
    for position, size, box_type, header_size in _mp4_boxes(data):
        if box_type != b"sidx":
            continue
        payload = position + header_size
        version = data[payload]
        cursor = payload + 4 + 4 + 4
        cursor += 8 if version == 1 else 4
        cursor += 8 if version == 1 else 4
        cursor += 2
        if cursor + 2 > position + size:
            continue
        reference_count = int.from_bytes(data[cursor : cursor + 2], "big")
        cursor += 2
        for _ in range(reference_count):
            if cursor + 12 > position + size:
                break
            durations.append(int.from_bytes(data[cursor + 4 : cursor + 8], "big"))
            cursor += 12
    return durations


def _mp4_trun_durations(data: bytes | bytearray) -> list[int]:
    durations: list[int] = []

    def walk(start: int, end: int) -> None:
        for position, size, box_type, header_size in _mp4_boxes(data, start, end):
            if box_type == b"trun":
                total = _mp4_trun_duration(data, position, size, header_size)
                if total:
                    durations.append(total)
            if box_type in _MP4_CONTAINER_BOXES:
                child_start = position + header_size + (4 if box_type == b"meta" else 0)
                walk(child_start, position + size)

    walk(0, len(data))
    return durations


def _mp4_stretch_trun_timing(data: bytearray, target_duration: int) -> bool:
    samples: list[tuple[int, int, int | None, int | None, bool]] = []

    def walk(start: int, end: int) -> None:
        for position, size, box_type, header_size in _mp4_boxes(data, start, end):
            if box_type == b"trun":
                samples.extend(_mp4_trun_sample_timing_positions(data, position, size, header_size))
            if box_type in _MP4_CONTAINER_BOXES:
                child_start = position + header_size + (4 if box_type == b"meta" else 0)
                walk(child_start, position + size)

    walk(0, len(data))
    if not samples:
        return False
    actual_duration = sum(value for _offset, value, _cto_offset, _cto, _signed in samples)
    if actual_duration <= 0:
        return False
    scale = target_duration / actual_duration
    scaled_durations = [max(1, int(round(value * scale))) for _offset, value, _cto_offset, _cto, _signed in samples]
    difference = int(target_duration) - sum(scaled_durations)
    step = 1 if difference >= 0 else -1
    for index in range(abs(difference)):
        position = len(scaled_durations) - 1 - (index % len(scaled_durations))
        if step < 0 and scaled_durations[position] <= 1:
            continue
        scaled_durations[position] += step
    for index, (offset, _value, cto_offset, cto_value, cto_signed) in enumerate(samples):
        data[offset : offset + 4] = int(scaled_durations[index]).to_bytes(4, "big")
        if cto_offset is not None and cto_value is not None:
            scaled_cto = int(round(cto_value * scale))
            data[cto_offset : cto_offset + 4] = int(scaled_cto).to_bytes(4, "big", signed=cto_signed)
    return True


def _mp4_normalize_large_composition_offsets(data: bytearray) -> bool:
    timescale = _mp4_fragment_timescale(data)
    if not timescale:
        return False
    threshold = max(1, int(round(timescale)))
    changed = False

    def walk(start: int, end: int) -> None:
        nonlocal changed
        for position, size, box_type, header_size in _mp4_boxes(data, start, end):
            if box_type == b"trun":
                samples = _mp4_trun_composition_offset_positions(data, position, size, header_size)
                offsets = [cto for _cto_offset, cto, _signed in samples]
                if offsets:
                    baseline = min(offsets)
                    if baseline > threshold:
                        for cto_offset, cto, cto_signed in samples:
                            normalized = cto - baseline
                            data[cto_offset : cto_offset + 4] = int(normalized).to_bytes(4, "big", signed=cto_signed)
                            changed = True
            if box_type in _MP4_CONTAINER_BOXES:
                child_start = position + header_size + (4 if box_type == b"meta" else 0)
                walk(child_start, position + size)

    walk(0, len(data))
    return changed


def _mp4_normalize_large_sample_durations(input_path: str | Path) -> bool:
    path = Path(input_path)
    if _mp4_file_is_fragmented(path):
        return False
    return _rewrite_mp4_metadata(path, path, _mp4_normalize_large_stts_durations, ignore_input_errors=True)


def _mp4_file_is_fragmented(path: Path) -> bool:
    try:
        size = path.stat().st_size
        with path.open("rb") as file:
            position = 0
            while position + 8 <= size:
                file.seek(position)
                header = file.read(8)
                if len(header) < 8:
                    return False
                box_size = int.from_bytes(header[:4], "big")
                box_type = header[4:8]
                header_size = 8
                if box_size == 1:
                    extended = file.read(8)
                    if len(extended) < 8:
                        return False
                    box_size = int.from_bytes(extended, "big")
                    header_size = 16
                elif box_size == 0:
                    box_size = size - position
                if box_size < header_size or position + box_size > size:
                    return False
                if box_type == b"moof":
                    return True
                if box_type == b"mdat":
                    return False
                position += box_size
    except OSError:
        return False
    return False


def _mp4_normalize_large_stts_durations(data: bytearray) -> bool:
    changed = False
    duration_rewrites: list[tuple[int, int]] = []
    media_timescale = _mp4_first_mdhd_timescale(data)

    def walk(start: int, end: int) -> None:
        nonlocal changed
        for position, size, box_type, header_size in _mp4_boxes(data, start, end):
            if box_type == b"stts":
                result = _mp4_normalize_stts_box(data, position, size, header_size, media_timescale)
                if result is not None:
                    old_duration, new_duration = result
                    duration_rewrites.append((old_duration, new_duration))
                    changed = True
            if box_type in _MP4_CONTAINER_BOXES:
                child_start = position + header_size + (4 if box_type == b"meta" else 0)
                walk(child_start, position + size)

    walk(0, len(data))
    if changed:
        _mp4_rewrite_matching_mdhd_durations(data, duration_rewrites)
    return changed


def _mp4_normalize_stts_box(data: bytearray, position: int, size: int, header_size: int, timescale: int | None) -> tuple[int, int] | None:
    payload = position + header_size
    cursor = payload + 4
    if cursor + 4 > position + size:
        return None
    entry_count = int.from_bytes(data[cursor : cursor + 4], "big")
    cursor += 4
    entries: list[tuple[int, int, int]] = []
    weights: dict[int, int] = {}
    old_duration = 0
    for _ in range(entry_count):
        if cursor + 8 > position + size:
            return None
        count = int.from_bytes(data[cursor : cursor + 4], "big")
        delta_offset = cursor + 4
        delta = int.from_bytes(data[delta_offset : delta_offset + 4], "big")
        cursor += 8
        if count > 0 and delta > 0:
            weights[delta] = weights.get(delta, 0) + count
            old_duration += count * delta
        entries.append((count, delta, delta_offset))
    if not weights:
        return None
    nominal = max(weights.items(), key=lambda item: (item[1], -item[0]))[0]
    threshold = max(nominal * 4, nominal + (timescale or 0))
    new_duration = 0
    changed = False
    for count, delta, delta_offset in entries:
        replacement = nominal if delta > threshold else delta
        if replacement != delta:
            data[delta_offset : delta_offset + 4] = int(replacement).to_bytes(4, "big")
            changed = True
        new_duration += count * replacement
    if not changed or new_duration <= 0 or new_duration >= old_duration:
        return None
    return old_duration, new_duration


def _mp4_first_mdhd_timescale(data: bytes | bytearray) -> int | None:
    for position, size, box_type, header_size in _mp4_boxes(data):
        if box_type in _MP4_CONTAINER_BOXES:
            value = _mp4_first_mdhd_timescale_in(data, position + header_size + (4 if box_type == b"meta" else 0), position + size)
            if value:
                return value
    return None


def _mp4_first_mdhd_timescale_in(data: bytes | bytearray, start: int, end: int) -> int | None:
    for position, size, box_type, header_size in _mp4_boxes(data, start, end):
        if box_type == b"mdhd":
            payload = position + header_size
            version = data[payload]
            cursor = payload + 4
            if version == 1:
                timescale_offset = cursor + 16
            else:
                timescale_offset = cursor + 8
            if timescale_offset + 4 <= position + size:
                return int.from_bytes(data[timescale_offset : timescale_offset + 4], "big")
        if box_type in _MP4_CONTAINER_BOXES:
            value = _mp4_first_mdhd_timescale_in(data, position + header_size + (4 if box_type == b"meta" else 0), position + size)
            if value:
                return value
    return None


def _mp4_rewrite_matching_mdhd_durations(data: bytearray, rewrites: list[tuple[int, int]]) -> None:
    rewrite_map = {old: new for old, new in rewrites if old > 0 and new > 0}
    if not rewrite_map:
        return

    def walk(start: int, end: int) -> None:
        for position, size, box_type, header_size in _mp4_boxes(data, start, end):
            if box_type == b"mdhd":
                payload = position + header_size
                version = data[payload]
                cursor = payload + 4
                if version == 1:
                    duration_offset = cursor + 20
                    duration_size = 8
                else:
                    duration_offset = cursor + 12
                    duration_size = 4
                if duration_offset + duration_size <= position + size:
                    old_duration = int.from_bytes(data[duration_offset : duration_offset + duration_size], "big")
                    new_duration = rewrite_map.get(old_duration)
                    if new_duration is not None:
                        data[duration_offset : duration_offset + duration_size] = int(new_duration).to_bytes(duration_size, "big")
            if box_type in _MP4_CONTAINER_BOXES:
                child_start = position + header_size + (4 if box_type == b"meta" else 0)
                walk(child_start, position + size)

    walk(0, len(data))


def _mp4_trun_composition_offset_positions(data: bytes | bytearray, position: int, size: int, header_size: int) -> list[tuple[int, int, bool]]:
    payload = position + header_size
    version = data[payload]
    flags = int.from_bytes(data[payload + 1 : payload + 4], "big")
    if not flags & 0x800:
        return []
    cursor = payload + 4
    if cursor + 4 > position + size:
        return []
    sample_count = int.from_bytes(data[cursor : cursor + 4], "big")
    cursor += 4
    if flags & 0x001:
        cursor += 4
    if flags & 0x004:
        cursor += 4
    samples: list[tuple[int, int, bool]] = []
    cto_signed = version == 1
    for _ in range(sample_count):
        if flags & 0x100:
            cursor += 4
        if flags & 0x200:
            cursor += 4
        if flags & 0x400:
            cursor += 4
        if flags & 0x800:
            if cursor + 4 > position + size:
                return samples
            cto_offset = cursor
            cto_value = int.from_bytes(data[cursor : cursor + 4], "big", signed=cto_signed)
            cursor += 4
            samples.append((cto_offset, cto_value, cto_signed))
    return samples


def _mp4_trun_sample_timing_positions(data: bytes | bytearray, position: int, size: int, header_size: int) -> list[tuple[int, int, int | None, int | None, bool]]:
    payload = position + header_size
    version = data[payload]
    flags = int.from_bytes(data[payload + 1 : payload + 4], "big")
    if not flags & 0x100:
        return []
    cursor = payload + 4
    if cursor + 4 > position + size:
        return []
    sample_count = int.from_bytes(data[cursor : cursor + 4], "big")
    cursor += 4
    if flags & 0x001:
        cursor += 4
    if flags & 0x004:
        cursor += 4
    samples: list[tuple[int, int, int | None, int | None, bool]] = []
    for _ in range(sample_count):
        duration_offset: int | None = None
        duration_value: int | None = None
        cto_offset: int | None = None
        cto_value: int | None = None
        cto_signed = version == 1
        if flags & 0x100:
            if cursor + 4 > position + size:
                return samples
            duration_offset = cursor
            duration_value = int.from_bytes(data[cursor : cursor + 4], "big")
            cursor += 4
        if flags & 0x200:
            cursor += 4
        if flags & 0x400:
            cursor += 4
        if flags & 0x800:
            if cursor + 4 > position + size:
                return samples
            cto_offset = cursor
            cto_value = int.from_bytes(data[cursor : cursor + 4], "big", signed=cto_signed)
            cursor += 4
        if duration_offset is not None and duration_value is not None:
            samples.append((duration_offset, duration_value, cto_offset, cto_value, cto_signed))
    return samples


def _mp4_trun_duration(data: bytes | bytearray, position: int, size: int, header_size: int) -> int:
    payload = position + header_size
    flags = int.from_bytes(data[payload + 1 : payload + 4], "big")
    cursor = payload + 4
    if cursor + 4 > position + size:
        return 0
    sample_count = int.from_bytes(data[cursor : cursor + 4], "big")
    cursor += 4
    if flags & 0x001:
        cursor += 4
    if flags & 0x004:
        cursor += 4
    total = 0
    for _ in range(sample_count):
        if flags & 0x100:
            if cursor + 4 > position + size:
                return total
            total += int.from_bytes(data[cursor : cursor + 4], "big")
            cursor += 4
        if flags & 0x200:
            cursor += 4
        if flags & 0x400:
            cursor += 4
        if flags & 0x800:
            cursor += 4
    return total


def _ensure_matching_keys(keys: list[RawKey], expected_kids: Iterable[str | None] | None) -> None:
    expected = _normalized_kids(expected_kids)
    if not expected:
        return
    if any(key.kid is None for key in keys):
        return
    provided = _normalized_kids(key.kid for key in keys)
    provided_with_aliases = set(provided)
    for kid in provided:
        alias = uuid.UUID(hex=kid).bytes_le.hex()
        if alias != kid:
            provided_with_aliases.add(alias)
    if expected.intersection(provided_with_aliases):
        return
    expected_text = ", ".join(sorted(expected))
    provided_text = ", ".join(sorted(provided)) if provided else "none"
    raise ValueError(f"no matching decryption key for selected stream KID(s): {expected_text}; provided KID(s): {provided_text}")


def _normalized_kids(values: Iterable[str | None] | None) -> set[str]:
    result: set[str] = set()
    for value in values or []:
        cleaned = _normalize_single_kid(value)
        if cleaned:
            result.add(cleaned)
    return result


def _normalize_single_kid(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = str(value).strip().lower().replace("-", "")
    if len(cleaned) != 32 or any(char not in "0123456789abcdef" for char in cleaned):
        return None
    return cleaned


def _validate_decryption_output(output: Path) -> None:
    try:
        size = output.stat().st_size
    except OSError as exc:
        raise RuntimeError(f"decryption output was not created: {output}") from exc
    if size <= 0:
        raise RuntimeError(f"decryption output is empty: {output}")
    if _has_encrypted_sample_entry(output):
        raise RuntimeError(
            "decryption finished but output still contains encrypted sample entries; "
            "the stream may need section-by-section decryption or a track-id key"
        )


def _validate_decryption_size(input_path: Path, output: Path) -> None:
    try:
        input_size = input_path.stat().st_size
        output_size = output.stat().st_size
    except OSError:
        return
    if input_size < 1024 * 1024:
        return
    if output_size >= input_size * 0.2:
        return
    raise RuntimeError(
        "decryption output is unexpectedly small; "
        "the stream likely needs fragment-by-fragment decryption"
    )


def _ensure_decryption_free_space(input_path: Path, output: Path) -> None:
    try:
        input_size = input_path.stat().st_size
    except OSError:
        return
    if input_size <= 0:
        return
    output.parent.mkdir(parents=True, exist_ok=True)
    _ensure_output_free_space(input_size, output, "decryption output")


def _ensure_output_free_space(input_size: int, output: Path, label: str) -> None:
    if input_size <= 0:
        return
    output.parent.mkdir(parents=True, exist_ok=True)
    required = input_size + _disk_space_reserve(input_size)
    free = _free_bytes(output.parent)
    if free is None or free >= required:
        return
    raise RuntimeError(
        f"not enough disk space for {label}: "
        f"need about {_format_disk_bytes(required)}, free {_format_disk_bytes(free)} at {output.parent}"
    )


def _ensure_mux_free_space(input_paths: Iterable[Path], output: Path, *, working_copies: int = 1) -> None:
    total = 0
    for path in input_paths:
        try:
            total += Path(path).stat().st_size
        except OSError:
            continue
    if total <= 0:
        return
    output.parent.mkdir(parents=True, exist_ok=True)
    total *= working_copies
    required = total + _disk_space_reserve(total)
    free = _free_bytes(output.parent)
    if free is None or free >= required:
        return
    label = "mux output and temporary file" if working_copies > 1 else "mux output"
    raise RuntimeError(
        f"not enough disk space for {label}: "
        f"need about {_format_disk_bytes(required)}, free {_format_disk_bytes(free)} at {output.parent}"
    )


def _paths_total_size(paths: Iterable[Path]) -> int:
    total = 0
    for path in paths:
        try:
            total += Path(path).stat().st_size
        except OSError:
            continue
    return total


def _disk_space_reserve(size: int) -> int:
    return max(64 * 1024 * 1024, min(1024 * 1024 * 1024, int(size * 0.02)))


def _free_bytes(path: Path) -> int | None:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def _format_disk_bytes(size: int) -> str:
    value = float(max(0, int(size)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)}B"
            return f"{value:.2f}{unit}"
        value /= 1024


def _has_encrypted_sample_entry(path: Path) -> bool:
    try:
        size = path.stat().st_size
    except OSError:
        return False
    try:
        with path.open("rb") as file:
            position = 0
            while position + 8 <= size:
                file.seek(position)
                header = file.read(8)
                if len(header) < 8:
                    return False
                box_size = int.from_bytes(header[:4], "big")
                box_type = header[4:8]
                header_size = 8
                if box_size == 1:
                    extended = file.read(8)
                    if len(extended) < 8:
                        return False
                    box_size = int.from_bytes(extended, "big")
                    header += extended
                    header_size = 16
                elif box_size == 0:
                    box_size = size - position
                if box_size < header_size or position + box_size > size:
                    return False
                if box_type in {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd"}:
                    payload = file.read(box_size - header_size)
                    if _box_tree_has_type(header + payload, {b"encv", b"enca"}):
                        return True
                position += box_size
    except OSError:
        return False
    return False


def _box_tree_has_type(data: bytes | bytearray, targets: set[bytes]) -> bool:
    def walk(start: int, end: int) -> bool:
        for position, size, box_type, header_size in _mp4_boxes(data, start, end):
            if box_type in targets:
                return True
            if box_type in _MP4_CONTAINER_BOXES or box_type == b"stsd":
                child_start = position + header_size
                if box_type == b"meta":
                    child_start += 4
                elif box_type == b"stsd":
                    child_start += 8
                if child_start < position + size and walk(child_start, position + size):
                    return True
        return False

    return walk(0, len(data))


def _parse_tenc_info(box: bytes | bytearray) -> tuple[bool, str, int] | None:
    for kid_offset, protected_offset, iv_size_offset in ((16, 14, 15), (15, 13, 14)):
        if len(box) < kid_offset + 16:
            continue
        is_protected = box[protected_offset] != 0
        iv_size = box[iv_size_offset]
        if is_protected and iv_size not in {0, 8, 16}:
            continue
        kid = bytes(box[kid_offset : kid_offset + 16]).hex()
        return is_protected, kid, kid_offset
    return None


def _tenc_default_kid_positions(data: bytes | bytearray) -> list[int]:
    positions: list[int] = []
    for position, size in _scan_box_ranges(data, b"tenc"):
        parsed = _parse_tenc_info(data[position : position + size])
        if parsed:
            _is_protected, _kid, relative = parsed
            positions.append(position + relative)
    return positions


def _scan_box_ranges(data: bytes | bytearray, box_type: bytes) -> list[tuple[int, int]]:
    return box_ranges(data, box_type)


def _scan_boxes(data: bytes, box_type: bytes) -> list[bytes]:
    return [bytes(data[position : position + size]) for position, size in _scan_box_ranges(data, box_type)]


def _has_box_type(data: bytes, box_type: bytes) -> bool:
    return bool(_scan_boxes(data, box_type))


def _ffmpeg_concat_path(path: Path) -> str:
    return str(path).replace("'", "'\\''")


def _select_muxer(muxer: str, output: Path) -> str:
    if muxer != "auto":
        return muxer
    if output.suffix.lower() in {".mkv", ".mka", ".mks"} and shutil.which("mkvmerge"):
        return "mkvmerge"
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    if shutil.which("mkvmerge"):
        return "mkvmerge"
    raise RuntimeError("No muxer found. Install ffmpeg or mkvmerge.")


def _mux_inputs_include_vvc(inputs: list[MuxInput]) -> bool:
    for item in inputs:
        if item.media_type not in {None, "video"} or item.path.suffix.lower() in {
            ".srt", ".vtt", ".ass", ".ssa", ".ttml", ".dfxp",
        }:
            continue
        if looks_like_h266(item.codecs, str(item.path), item.name):
            return True
        if _probe_input_is_vvc(item.path):
            return True
    return False


def _probe_input_is_vvc(path: Path) -> bool:
    executable = shutil.which("ffprobe")
    if not executable:
        return False
    try:
        with mux_tool_step(executable, "probe mux input codec"):
            completed = managed_run(
                [
                    executable,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=codec_name",
                    "-of",
                    "csv=p=0",
                    str(path),
                ],
                capture_output=True,
                timeout=15,
            )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0 and "vvc" in completed.stdout.decode("utf-8", errors="replace").lower()


def _mkvmerge_recognizes_inputs(executable: str, inputs: list[MuxInput]) -> bool:
    for item in inputs:
        try:
            with mux_tool_step(executable, "check whether mkvmerge accepts input"):
                completed = managed_run(
                    [executable, "--identification-format", "json", "--identify", str(item.path)],
                    capture_output=True,
                    timeout=30,
                )
            if completed.returncode > 1:
                return False
            identified = json.loads(completed.stdout.decode("utf-8", errors="replace"))
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            return False
        tracks = identified.get("tracks")
        if not tracks:
            return False
        expected_type = _mkvmerge_track_type(item.track_type_filter or item.media_type)
        if expected_type and not any(
            _mkvmerge_track_type(track.get("type")) == expected_type
            for track in tracks
            if isinstance(track, dict)
        ):
            return False
    return True


def _mkvmerge_track_type(media_type: object) -> str | None:
    normalized = str(media_type or "").strip().lower()
    if normalized == "subtitle":
        return "subtitles"
    if normalized in {"video", "audio", "subtitles"}:
        return normalized
    return None


def _positive_number(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _run_ffmpeg_progress(
    args: list[str],
    action: str,
    duration_seconds: float | None,
    callback: Callable[[FFmpegProgress], None],
) -> None:
    """Stream machine-readable progress without buffering FFmpeg's diagnostics.

    Keep the normal command, decoder and encoder options intact. The runtime
    still owns cancellation; a temporary stderr file avoids pipe deadlocks
    and bounds the amount of diagnostic text retained in memory.
    """
    command = [args[0], "-nostats", "-progress", "pipe:1", *args[1:]]
    runtime = current_download_runtime()
    duration = _positive_number(duration_seconds)
    update = FFmpegProgress(duration_seconds=duration)
    callback(update)
    with tempfile.TemporaryFile() as diagnostics:
        process = managed_popen(
            command, stdout=subprocess.PIPE, stderr=diagnostics,
            text=True, encoding="utf-8", errors="replace",
        )
        try:
            fields: dict[str, str] = {}
            assert process.stdout is not None
            for line in process.stdout:
                if runtime is not None:
                    runtime.checkpoint()
                name, separator, value = line.strip().partition("=")
                if not separator:
                    continue
                # Ignore unrecognised fields instead of accumulating arbitrary
                # stdout from a misconfigured binary.
                if name in {"out_time_us", "out_time_ms", "out_time", "speed"}:
                    fields[name] = value
                if name != "progress":
                    continue
                microseconds = _positive_number(fields.get("out_time_us") or fields.get("out_time_ms"))
                seconds = microseconds / 1_000_000 if microseconds is not None else 0.0
                if not seconds and fields.get("out_time"):
                    try:
                        hours, minutes, secs = fields["out_time"].split(":")
                        seconds = float(hours) * 3600 + float(minutes) * 60 + float(secs)
                    except (ValueError, OverflowError):
                        seconds = 0.0
                if not math.isfinite(seconds):
                    seconds = 0.0
                update = FFmpegProgress(
                    processed_seconds=max(update.processed_seconds, seconds),
                    duration_seconds=duration,
                    speed=_positive_number(fields.get("speed", "").removesuffix("x")),
                    finalizing=value == "end",
                )
                callback(update)
                fields.clear()
            returncode = process.wait()
            if runtime is not None:
                runtime.checkpoint()
            if returncode:
                diagnostics.seek(0, os.SEEK_END)
                diagnostics.seek(max(0, diagnostics.tell() - 64 * 1024))
                details = _command_details(diagnostics.read().decode("utf-8", errors="replace"))
                suffix = f": {details}" if details else ""
                raise RuntimeError(f"{action} command failed with status {returncode}{suffix}")
            callback(replace(update, finished=True))
        finally:
            if process.poll() is None:
                DownloadRuntime._terminate_process(process, runtime is not None and os.name == "posix")
                process.wait()
            if process.stdout is not None:
                process.stdout.close()
            if runtime is not None:
                runtime.unregister_process(process)


def _run_external(args: list[str], action: str, *, reject_demux_errors: bool = False, cwd=None) -> None:
    with mux_tool_step(args[0], action):
        result = managed_run(args, capture_output=True, **({"cwd": cwd} if cwd is not None else {}))
        text = _combine_process_output(result.stdout, result.stderr)
        fatal_demux = reject_demux_errors and "error during demuxing" in text.casefold()
        if result.returncode == 0 and not fatal_demux:
            return
        warning_policy = _MKVMERGE_WARNING_POLICY.get()
        if warning_policy is not None and mkvmerge_warning_exit_is_safe(
            args,
            result.returncode,
            text,
            output=warning_policy.output,
            previous_signature=warning_policy.previous_signature,
            quiet=warning_policy.quiet,
        ):
            return
        details = _command_details(text)
        suffix = f": {details}" if details else ""
        if result.returncode == 0:
            raise RuntimeError(f"{action} command reported a demuxing error despite status 0{suffix}")
        raise RuntimeError(f"{action} command failed with status {result.returncode}{suffix}")


def _command_details(text: str | None) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    important = [
        line
        for line in lines
        if any(
            token in line.lower()
            for token in ("error", "failed", "failure", "cannot", "could not", "invalid", "warning", "skipping")
        )
    ]
    selected = important[-2:] or lines[-2:]
    return " | ".join(line[:220] for line in selected)


def _parse_key_value(raw: str, label: str) -> RawKey | None:
    original = raw
    raw = raw.strip().strip('"').strip("'").replace("-", "")
    if not raw:
        return None
    try:
        if ":" in raw:
            kid, key = raw.split(":", 1)
            return RawKey(kid=_clean_hex(kid, f"{label} KID"), key=_clean_hex(key, f"{label} KEY"))
        return RawKey(key=_clean_hex(raw, f"{label} KEY"))
    except ValueError as exc:
        raise ValueError(f"{exc}. Offending value: {original!r}") from exc


def _clean_hex(value: str, label: str = "hex value") -> str:
    value = value.strip().lower().replace("0x", "")
    if not value:
        raise ValueError(f"Empty {label}; expected 32 hex characters")
    if any(char not in "0123456789abcdef" for char in value):
        raise ValueError(f"Invalid {label}: {value}; expected only 0-9/a-f hex characters")
    if len(value) != 32:
        raise ValueError(f"Invalid {label} length: {len(value)}; expected 32 hex characters")
    return value
