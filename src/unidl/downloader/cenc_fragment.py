from __future__ import annotations

import mmap
import os
import shutil
import struct
import tempfile
import threading
import uuid
from bisect import bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from operator import itemgetter
from pathlib import Path
from time import monotonic

from .crypto_backend import require_rust_kernel, use_rust_decrypter
from .mp4_metadata import box_ranges, walk_boxes

CTR_SCHEMES = {b"cenc", b"cens"}
CBC_SCHEMES = {b"cbcs", b"cbc1"}
PIFF_SAMPLE_ENCRYPTION_UUID = bytes.fromhex("a2394f525a9b4f14a2446c427c648df4")
_AES_ECB_THREAD_LOCAL = threading.local()
_MDAT_RANGE_START = itemgetter(0)
_STRUCT_U16 = struct.Struct(">H")
_STRUCT_U32 = struct.Struct(">I")
_STRUCT_I32 = struct.Struct(">i")
_STRUCT_U64 = struct.Struct(">Q")
_STRUCT_SUBSAMPLE = struct.Struct(">HI")

# A whole-file CENC pass should never create a second resident copy of the
# media.  Keep the original bytearray path for small fragments (it is faster for
# the tiny files used by unit tests), and stream standard moof+mdat files in a
# single pass for larger inputs (falling back to a disk-backed writable mapping
# for unusual box layouts).
MMAP_DECRYPT_THRESHOLD = 256 * 1024 * 1024
STREAM_FRAGMENT_MAX_BYTES = 128 * 1024 * 1024
_STREAM_COPY_CHUNK = 4 * 1024 * 1024
CencProgressCallback = Callable[[int, int], None]


class _FallbackToMmap(Exception):
    """Raised internally when a file layout requires whole-file mmap fallback."""


@dataclass(frozen=True, slots=True)
class _SeigGroup:
    kid: str
    iv_size: int
    scheme: bytes = b"cenc"
    constant_iv: bytes | None = None
    crypt_byte_block: int = 0
    skip_byte_block: int = 0
    is_protected: bool = True


@dataclass(frozen=True, slots=True)
class _TencDefault:
    kid: str
    iv_size: int
    scheme: bytes
    constant_iv: bytes | None = None
    crypt_byte_block: int = 0
    skip_byte_block: int = 0


@dataclass(frozen=True, slots=True)
class _SampleEncryption:
    iv: bytes
    subsamples: tuple[tuple[int, int], ...]


@dataclass(frozen=True, slots=True)
class _TrunInfo:
    sample_sizes: tuple[int, ...]
    data_offset: int | None


@dataclass(frozen=True, slots=True)
class CencInitMetadata:
    schemes: frozenset[bytes]
    default_groups_by_track: dict[int, _SeigGroup]
    sample_entry_encrypted_by_track: dict[int, tuple[bool, ...]] = field(default_factory=dict)
    hvcc_by_track: dict[int, bytes] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _TfhdInfo:
    track_id: int
    track_id_position: int
    sample_description_index: int
    default_sample_size: int | None
    base_data_offset: int | None
    default_base_is_moof: bool


@dataclass(frozen=True, slots=True)
class _FragmentDecryptResult:
    changed: bool = False
    handled_clear: bool = False
    data_ranges: tuple[tuple[int, int], ...] = ()

    @property
    def complete(self) -> bool:
        return self.changed or self.handled_clear

    @property
    def data_end(self) -> int | None:
        return self.data_ranges[-1][1] if self.data_ranges else None


class CencFragmentKeyError(RuntimeError):
    def __init__(self, kid: str) -> None:
        self.kid = kid
        super().__init__(f"no matching decryption key for fragment KID {kid}")


def fragment_cenc_key_ids(input_path: str | Path) -> list[str]:
    try:
        data = Path(input_path).read_bytes()
    except OSError:
        return []
    return fragment_cenc_key_ids_from_bytes(data)


def fragment_cenc_key_ids_from_bytes(data: bytes | bytearray) -> list[str]:
    kids: list[str] = []
    for moof_position, moof_size, box_type, moof_header in _mp4_boxes(data):
        if box_type != b"moof":
            continue
        moof_end = moof_position + moof_size
        for traf_position, traf_size, traf_type, traf_header in _mp4_boxes(data, moof_position + moof_header, moof_end):
            if traf_type != b"traf":
                continue
            traf_end = traf_position + traf_size
            for position, size, child_type, header_size in _mp4_boxes(data, traf_position + traf_header, traf_end):
                if child_type != b"sgpd":
                    continue
                for group in _parse_sgpd_seig(data, position, size, header_size):
                    if group.is_protected and group.kid and group.kid not in kids:
                        kids.append(group.kid)
    return kids


def decrypt_cenc_fragment(
    input_path: str | Path,
    keys: Iterable[object],
    output_path: str | Path,
    expected_kids: Iterable[str | None] | None = None,
    init_path: str | Path | None = None,
    default_constant_iv: bytes | None = None,
    data_callback: Callable[[bytearray], None] | None = None,
    init_metadata: CencInitMetadata | None = None,
    progress_callback: CencProgressCallback | None = None,
    decrypter: str = "python",
) -> Path | None:
    """Decrypt a fragmented MP4 media fragment that carries CENC info in sgpd/senc.

    Some live DASH/CMAF services keep the init segment's tenc default_KID as all
    zeros and put the actual KID in each fragment's seig sample group. This
    helper returns None when the fragment layout is outside the internal
    decrypter's supported CENC/CBCS surface.
    """

    source = Path(input_path)
    output = Path(output_path)
    if use_rust_decrypter(decrypter):
        require_rust_kernel()
    try:
        source_size = source.stat().st_size
    except OSError:
        source_size = 0
    if source_size >= MMAP_DECRYPT_THRESHOLD:
        if _can_stream_cenc_fragment(data_callback):
            # The fallback reprocesses the original source, including its keys.
            keys = tuple(keys)
            if expected_kids is not None:
                expected_kids = tuple(expected_kids)
            try:
                return _decrypt_cenc_fragment_stream(
                    source,
                    source_size,
                    output,
                    keys,
                    expected_kids,
                    init_path,
                    default_constant_iv,
                    data_callback,
                    init_metadata,
                    progress_callback,
                    decrypter=decrypter,
                )
            except _FallbackToMmap:
                pass
        return _decrypt_cenc_fragment_mmap(
            source,
            output,
            keys,
            expected_kids,
            init_path,
            default_constant_iv,
            data_callback,
            init_metadata,
            progress_callback,
            decrypter=decrypter,
        )
    data = bytearray(source.read_bytes())
    return _decrypt_cenc_fragment_buffer(
        data,
        source,
        output,
        keys,
        expected_kids,
        init_path,
        default_constant_iv,
        data_callback,
        init_metadata,
        progress_callback=progress_callback,
        decrypter=decrypter,
    )


def decrypt_cenc_fragment_bytes(
    input_path: str | Path,
    keys: Iterable[object],
    expected_kids: Iterable[str | None] | None = None,
    init_path: str | Path | None = None,
    default_constant_iv: bytes | None = None,
    data_callback: Callable[[bytearray], None] | None = None,
    init_metadata: CencInitMetadata | None = None,
    progress_callback: CencProgressCallback | None = None,
    decrypter: str = "python",
) -> bytearray | None:
    """Decrypt a small fragmented MP4 into an in-memory buffer without disk temp I/O."""
    if use_rust_decrypter(decrypter):
        require_rust_kernel()
    source = Path(input_path)
    data = bytearray(source.read_bytes())
    result = _decrypt_cenc_fragment_buffer(
        data,
        source,
        source,
        keys,
        expected_kids,
        init_path,
        default_constant_iv,
        data_callback,
        init_metadata,
        write_output=False,
        progress_callback=progress_callback,
        decrypter=decrypter,
    )
    return data if result is not None else None


def _can_stream_cenc_fragment(data_callback: Callable[[bytearray], None] | None) -> bool:
    if _decrypt_cenc_fragment_buffer is not _DEFAULT_DECRYPT_CENC_FRAGMENT_BUFFER:
        return False
    return data_callback is None or getattr(data_callback, "__name__", "") == "_patch_encrypted_sample_entries"


def _scan_top_level_boxes_stream(handle, total_size: int) -> list[tuple[int, int, bytes, int]]:
    boxes: list[tuple[int, int, bytes, int]] = []
    position = 0
    while position + 8 <= total_size:
        handle.seek(position)
        header = handle.read(8)
        if len(header) < 8:
            break
        size = _STRUCT_U32.unpack_from(header, 0)[0]
        box_type = header[4:8]
        header_size = 8
        if size == 1:
            if position + 16 > total_size:
                break
            ext = handle.read(8)
            if len(ext) < 8:
                break
            size = _STRUCT_U64.unpack_from(ext, 0)[0]
            header_size = 16
        elif size == 0:
            size = total_size - position
        if size < header_size or position + size > total_size:
            break
        boxes.append((position, size, box_type, header_size))
        position += size
    if position != total_size:
        raise _FallbackToMmap()
    return boxes


def _stream_copy_exact(source_handle, target_handle, size: int) -> None:
    remaining = size
    while remaining > 0:
        chunk = source_handle.read(min(_STREAM_COPY_CHUNK, remaining))
        if not chunk:
            raise OSError("unexpected end of file while streaming MP4 box")
        target_handle.write(chunk)
        remaining -= len(chunk)


def _read_exact_bytearray(source_handle, size: int) -> bytearray:
    buf = bytearray(size)
    view = memoryview(buf)
    offset = 0
    while offset < size:
        n = source_handle.readinto(view[offset:])
        if not n:
            view.release()
            raise OSError("unexpected end of file while reading MP4 fragment")
        offset += n
    view.release()
    return buf


def _decrypt_cenc_fragment_stream(
    source: Path,
    source_size: int,
    output: Path,
    keys: Iterable[object],
    expected_kids: Iterable[str | None] | None,
    init_path: str | Path | None,
    default_constant_iv: bytes | None,
    data_callback: Callable[[bytearray], None] | None,
    init_metadata: CencInitMetadata | None,
    progress_callback: CencProgressCallback | None = None,
    decrypter: str = "python",
) -> Path | None:
    """Single-pass streaming CENC/CBCS decryptor for large fragmented MP4 files.

    Avoids the 2x disk copy and page-flush storms of copying the entire file
    before mmap decryption.  Reads only top-level headers first (<2 ms), then
    streams each ``moof + mdat`` fragment sequentially from source to target.
    """
    with source.open("rb") as source_handle:
        boxes = _scan_top_level_boxes_stream(source_handle, source_size)
        if not boxes:
            raise _FallbackToMmap()

        # Partition top-level boxes into standalone boxes and contiguous (moof + mdat) chunks.
        plan: list[tuple] = []
        moov_boxes: list[tuple[int, int, bytes, int]] = []
        total_moofs = 0
        has_mdat = False
        idx = 0
        count = len(boxes)
        while idx < count:
            box = boxes[idx]
            pos, size, btype, hdr = box
            if btype == b"moov":
                if size > STREAM_FRAGMENT_MAX_BYTES:
                    raise _FallbackToMmap()
                moov_boxes.append(box)
                plan.append(("box", box))
                idx += 1
            elif btype == b"moof":
                if idx + 1 >= count or boxes[idx + 1][2] != b"mdat":
                    raise _FallbackToMmap()
                mdat_box = boxes[idx + 1]
                frag_end = mdat_box[0] + mdat_box[1]
                if frag_end - pos > STREAM_FRAGMENT_MAX_BYTES:
                    raise _FallbackToMmap()
                plan.append(("frag", pos, frag_end, box, mdat_box))
                total_moofs += 1
                has_mdat = True
                idx += 2
            else:
                if btype == b"mdat":
                    has_mdat = True
                plan.append(("box", box))
                idx += 1

        if total_moofs == 0 or not has_mdat:
            raise _FallbackToMmap()

        moov_blob = b""
        if moov_boxes:
            parts: list[bytes] = []
            for pos, size, _btype, _hdr in moov_boxes:
                source_handle.seek(pos)
                parts.append(source_handle.read(size))
            moov_blob = b"".join(parts)

        default_groups_by_track: dict[int, _SeigGroup] = {}
        if init_metadata is None and init_path is not None:
            init = Path(init_path)
            init_data = moov_blob if _same_file(init, source) else init.read_bytes()
            init_metadata = parse_cenc_init_metadata(init_data, expected_kids)
        sample_entry_encrypted_by_track: dict[int, tuple[bool, ...]] = {}
        hvcc_by_track: dict[int, bytes] = {}
        if init_metadata is not None:
            schemes = init_metadata.schemes
            if schemes and not any(scheme in CTR_SCHEMES or scheme in CBC_SCHEMES for scheme in schemes):
                return None
            default_groups_by_track = dict(init_metadata.default_groups_by_track)
            sample_entry_encrypted_by_track = dict(init_metadata.sample_entry_encrypted_by_track)
            hvcc_by_track = dict(init_metadata.hvcc_by_track)
        if default_constant_iv:
            default_groups_by_track = _with_default_constant_iv(default_groups_by_track, default_constant_iv)
        has_constant_iv_defaults = any(group.constant_iv for group in default_groups_by_track.values())
        key_map, fallback_key = _fragment_key_map(keys, expected_kids)

        output.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        temporary_fd = -1
        try:
            temporary_fd, temporary_name = tempfile.mkstemp(
                prefix=f".{output.name}.",
                suffix=".tmp",
                dir=output.parent,
            )
            temporary = Path(temporary_name)
            os.close(temporary_fd)
            temporary_fd = -1

            changed = False
            handled_clear = False
            all_trafs_handled = True
            saw_fragment_markers = False
            saw_encryption_group = False
            moof_index = 0
            last_progress = 0.0
            if progress_callback:
                progress_callback(0, total_moofs)
                last_progress = monotonic()

            source_handle.seek(0)
            with temporary.open("wb", buffering=_STREAM_COPY_CHUNK) as target_handle:
                for item in plan:
                    if item[0] == "box":
                        pos, size, btype, _hdr = item[1]
                        if btype == b"moov" and data_callback is not None:
                            moov_buf = _read_exact_bytearray(source_handle, size)
                            data_callback(moov_buf)
                            target_handle.write(moov_buf)
                        else:
                            _stream_copy_exact(source_handle, target_handle, size)
                        continue

                    _kind, frag_start, frag_end, moof_box, mdat_box = item
                    frag_size = frag_end - frag_start
                    buf = _read_exact_bytearray(source_handle, frag_size)
                    moof_size = moof_box[1]
                    moof_header = moof_box[3]
                    mdat_rel_start = (mdat_box[0] - frag_start) + mdat_box[3]
                    mdat_ranges = [(mdat_rel_start, frag_size)]

                    frag_has_markers = False
                    frag_changed = False
                    frag_clear = False
                    frag_complete = True
                    implicit_base = 0
                    fragment_ranges: list[tuple[int, int]] = []
                    with memoryview(buf) as view:
                        for traf_pos, traf_size, box_type, traf_header in _mp4_boxes(buf, moof_header, moof_size):
                            if box_type != b"traf":
                                continue
                            traf_start = traf_pos + traf_header
                            traf_end = traf_pos + traf_size
                            has_saiz = False
                            has_saio = False
                            for cpos, csize, ctype, chdr in _mp4_boxes(buf, traf_start, traf_end):
                                if ctype == b"senc" or (
                                    ctype == b"uuid"
                                    and _is_piff_sample_encryption_box(buf, cpos, csize, chdr)
                                ):
                                    frag_has_markers = True
                                elif ctype == b"saiz":
                                    has_saiz = True
                                elif ctype == b"saio":
                                    has_saio = True
                                elif ctype in {b"sgpd", b"sbgp"}:
                                    payload = cpos + chdr
                                    if payload + 8 <= cpos + csize and bytes(view[payload + 4 : payload + 8]) == b"seig":
                                        saw_encryption_group = True
                            if has_saiz and has_saio:
                                frag_has_markers = True
                            res = _decrypt_traf(
                                buf,
                                0,
                                traf_start,
                                traf_end,
                                mdat_ranges,
                                key_map,
                                fallback_key,
                                default_groups_by_track,
                                sample_entry_encrypted_by_track,
                                view=view,
                                decrypter=decrypter,
                                file_offset=frag_start,
                                implicit_base=implicit_base,
                                hvcc_by_track=hvcc_by_track,
                            )
                            if res.data_end is not None:
                                implicit_base = res.data_end
                            fragment_ranges.extend(res.data_ranges)
                            frag_complete &= res.complete
                            if res.changed:
                                frag_changed = True
                                changed = True
                            if res.handled_clear:
                                frag_clear = True
                                handled_clear = True
                            if not res.changed and not res.handled_clear:
                                all_trafs_handled = False

                    saw_fragment_markers |= frag_has_markers
                    frag_complete &= _disjoint_sample_ranges(fragment_ranges)
                    if not frag_complete and (frag_has_markers or frag_changed or frag_clear):
                        # Discard the temporary copy and retry original bytes with
                        # all mdats in view, never commit a partial fragment.
                        raise _FallbackToMmap()

                    if frag_changed or frag_clear:
                        _mark_fragment_encryption_boxes_clear_in_range(buf, moof_header, moof_size)

                    target_handle.write(buf)
                    moof_index += 1
                    if progress_callback:
                        now = monotonic()
                        if moof_index == total_moofs or now - last_progress >= 0.5:
                            progress_callback(moof_index, total_moofs)
                            last_progress = now

                has_mixed_entries = any(
                    not state for states in sample_entry_encrypted_by_track.values() for state in states
                )
                if not saw_fragment_markers and not has_constant_iv_defaults:
                    explicitly_clear = (
                        init_metadata is not None
                        and not init_metadata.schemes
                        and not init_metadata.default_groups_by_track
                        and not saw_encryption_group
                        and not _has_box_type(moov_blob, b"tenc")
                        and not _has_box_type(moov_blob, b"sinf")
                        and not _has_encryption_group_boxes(moov_blob)
                        and bool(sample_entry_encrypted_by_track)
                        and all(entries and not any(entries) for entries in sample_entry_encrypted_by_track.values())
                    )
                    mixed_all_clear = has_mixed_entries and handled_clear and all_trafs_handled
                    if not explicitly_clear and not mixed_all_clear:
                        return None
                elif not all_trafs_handled:
                    raise _FallbackToMmap()
                elif not changed and not handled_clear:
                    return None
                target_handle.flush()

            # Close source before atomic replace so in-place decryption
            # (source == output) succeeds on Windows without PermissionError.
            source_handle.close()
            temporary.replace(output)
            return output
        finally:
            if temporary_fd >= 0:
                try:
                    os.close(temporary_fd)
                except OSError:
                    pass
            try:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _decrypt_cenc_fragment_mmap(
    source: Path,
    output: Path,
    keys: Iterable[object],
    expected_kids: Iterable[str | None] | None,
    init_path: str | Path | None,
    default_constant_iv: bytes | None,
    data_callback: Callable[[bytearray], None] | None,
    init_metadata: CencInitMetadata | None,
    progress_callback: CencProgressCallback | None = None,
    decrypter: str = "python",
) -> Path | None:
    """Decrypt a large fragmented MP4 without materialising it in RAM.

    The source is copied in bounded chunks to a temporary output, then that
    output is memory-mapped writable.  MP4 box parsing and sample writes operate
    against the mapping, so resident memory is bounded by the OS page cache and
    the largest individual sample rather than the multi-gigabyte file size.
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    temporary_fd = -1
    try:
        temporary_fd, temporary_name = tempfile.mkstemp(
            prefix=f".{output.name}.",
            suffix=".tmp",
            dir=output.parent,
        )
        temporary = Path(temporary_name)
        os.close(temporary_fd)
        temporary_fd = -1
        with source.open("rb") as source_handle, temporary.open("wb") as target_handle:
            shutil.copyfileobj(source_handle, target_handle, length=8 * 1024 * 1024)
            target_handle.flush()
        with temporary.open("r+b") as handle:
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_WRITE) as mapped:
                last_released = 0

                def release_pages_through(end: int) -> None:
                    nonlocal last_released
                    if end <= last_released:
                        return
                    page_size = getattr(mmap, "PAGESIZE", 4096)
                    start = (last_released // page_size) * page_size
                    aligned_end = min(len(mapped), ((end + page_size - 1) // page_size) * page_size)
                    if aligned_end <= start:
                        return
                    length = aligned_end - start
                    try:
                        mapped.flush(start, length)
                    except (OSError, ValueError):
                        return
                    try:
                        mapped.madvise(mmap.MADV_DONTNEED, start, length)
                    except (AttributeError, OSError, ValueError):
                        pass
                    last_released = end

                result = _decrypt_cenc_fragment_buffer(
                    mapped,
                    source,
                    output,
                    keys,
                    expected_kids,
                    init_path,
                    default_constant_iv,
                    data_callback,
                    init_metadata,
                    write_output=False,
                    release_callback=release_pages_through,
                    progress_callback=progress_callback,
                    decrypter=decrypter,
                )
                if result is None:
                    return None
                mapped.flush()
        temporary.replace(output)
        return output
    finally:
        if temporary_fd >= 0:
            try:
                os.close(temporary_fd)
            except OSError:
                pass
        try:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _decrypt_cenc_fragment_buffer(
    data,
    source: Path,
    output: Path,
    keys: Iterable[object],
    expected_kids: Iterable[str | None] | None,
    init_path: str | Path | None,
    default_constant_iv: bytes | None,
    data_callback: Callable[[bytearray], None] | None,
    init_metadata: CencInitMetadata | None,
    *,
    write_output: bool = True,
    release_callback: Callable[[int], None] | None = None,
    progress_callback: CencProgressCallback | None = None,
    decrypter: str = "python",
) -> Path | None:
    has_fragment_markers = _has_fragment_cenc_markers(data)
    default_groups_by_track: dict[int, _SeigGroup] = {}
    if init_metadata is None and init_path is not None:
        init = Path(init_path)
        init_data = data if _same_file(init, source) else init.read_bytes()
        init_metadata = parse_cenc_init_metadata(init_data, expected_kids)
    sample_entry_encrypted_by_track: dict[int, tuple[bool, ...]] = {}
    hvcc_by_track: dict[int, bytes] = {}
    if init_metadata is not None:
        schemes = init_metadata.schemes
        if schemes and not any(scheme in CTR_SCHEMES or scheme in CBC_SCHEMES for scheme in schemes):
            return None
        default_groups_by_track = dict(init_metadata.default_groups_by_track)
        sample_entry_encrypted_by_track = dict(init_metadata.sample_entry_encrypted_by_track)
        hvcc_by_track = dict(init_metadata.hvcc_by_track)
    if default_constant_iv:
        default_groups_by_track = _with_default_constant_iv(default_groups_by_track, default_constant_iv)
    has_constant_iv_defaults = any(group.constant_iv for group in default_groups_by_track.values())
    has_mixed_sample_entries = bool(
        init_metadata is not None
        and init_metadata.schemes.intersection(CTR_SCHEMES | CBC_SCHEMES)
        and any(not state for states in sample_entry_encrypted_by_track.values() for state in states)
        and _has_box_type(data, b"moof")
        and _has_box_type(data, b"mdat")
    )
    if (
        not has_fragment_markers
        and not (has_constant_iv_defaults and _has_box_type(data, b"moof") and _has_box_type(data, b"mdat"))
        and not has_mixed_sample_entries
    ):
        # Some DASH providers mark an audio AdaptationSet as encrypted in the
        # MPD while serving a clear fMP4 track.  It has ordinary clear sample
        # entries and no fragment encryption boxes, so there is nothing to
        # decrypt.  Treat that explicit clear layout as handled instead of
        # reporting a misleading unsupported CENC/CBCS error.
        if _is_explicitly_clear_fragmented_mp4(data, init_metadata):
            if data_callback:
                data_callback(data)
            if write_output:
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(data)
                return output
            return _FragmentDecryptResult(handled_clear=True)
        return None

    key_map, fallback_key = _fragment_key_map(keys, expected_kids)
    result = _decrypt_fragment_data(
        data,
        key_map,
        fallback_key,
        default_groups_by_track,
        sample_entry_encrypted_by_track,
        release_callback,
        progress_callback,
        decrypter=decrypter,
        hvcc_by_track=hvcc_by_track,
    )
    if not result.changed and not result.handled_clear:
        return None
    if result.changed or result.handled_clear:
        _mark_fragment_encryption_boxes_clear(data)
    if data_callback:
        data_callback(data)
    output.parent.mkdir(parents=True, exist_ok=True)
    if write_output:
        output.write_bytes(data)
    return output


_DEFAULT_DECRYPT_CENC_FRAGMENT_BUFFER = _decrypt_cenc_fragment_buffer


def parse_cenc_init_metadata(data: bytes | bytearray, expected_kids: Iterable[str | None] | None = None) -> CencInitMetadata:
    return CencInitMetadata(
        schemes=frozenset(_mp4_schemes(data)),
        default_groups_by_track=_default_groups_from_init(data, expected_kids),
        sample_entry_encrypted_by_track=_sample_entry_encryption_states_from_init(data),
        hvcc_by_track=_hvcc_from_init(data),
    )


def load_cenc_init_metadata(init_path: str | Path, expected_kids: Iterable[str | None] | None = None) -> CencInitMetadata:
    return parse_cenc_init_metadata(Path(init_path).read_bytes(), expected_kids)


def mp4_audio_is_explicitly_clear(input_path: str | Path) -> bool:
    """Confirm a complete, single-audio-track fMP4 before correcting a DRM hint.

    An absent KID alone proves nothing. Require a complete moov, ordinary clear
    sample entries, audio handler and no sample/track encryption metadata.
    Mapping the file avoids another resident copy or any network request.
    """
    try:
        with Path(input_path).open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            top = list(_mp4_boxes(data))
            if not top or top[-1][0] + top[-1][1] != len(data):
                return False
            moovs = [box for box in top if box[2] == b"moov"]
            if len(moovs) != 1:
                return False
            position, size, _kind, header = moovs[0]
            # Unknown UUID extensions inside the init may carry DRM metadata.
            if any(kind == b"uuid" for _pos, _size, kind, _header in walk_boxes(data, position, position + size)):
                return False
            tracks = [box for box in _mp4_boxes(data, position + header, position + size) if box[2] == b"trak"]
            if len(tracks) != 1:
                return False
            position, size, _kind, header = tracks[0]
            handlers = list(_find_boxes(data, position + header, position + size, b"hdlr", {b"mdia"}))
            if len(handlers) != 1:
                return False
            offset, length, _kind, header = handlers[0]
            if header + 12 > length or data[offset + header + 8:offset + header + 12] != b"soun":
                return False
            metadata = parse_cenc_init_metadata(data)
            return _is_explicitly_clear_fragmented_mp4(data, metadata) and not _has_fragment_cenc_markers(data)
    except (OSError, ValueError):
        return False


def _decrypt_fragment_data(
    data: bytearray,
    key_map: dict[str, bytes],
    fallback_key: bytes | None,
    default_groups_by_track: dict[int, _SeigGroup] | None = None,
    sample_entry_encrypted_by_track: dict[int, tuple[bool, ...]] | None = None,
    release_callback: Callable[[int], None] | None = None,
    progress_callback: CencProgressCallback | None = None,
    decrypter: str = "python",
    hvcc_by_track: dict[int, bytes] | None = None,
) -> _FragmentDecryptResult:
    mdat_ranges = _top_level_mdat_payload_ranges(data)
    if not mdat_ranges:
        return _FragmentDecryptResult()
    changed = False
    handled_clear = False
    moofs = [box for box in _mp4_boxes(data) if box[2] == b"moof"]
    last_progress = 0.0
    if progress_callback and moofs:
        progress_callback(0, len(moofs))
        last_progress = monotonic()
    for moof_index, (moof_position, moof_size, _box_type, moof_header) in enumerate(moofs):
        moof_start = moof_position
        moof_end = moof_position + moof_size
        implicit_base = moof_start
        fragment_ranges: list[tuple[int, int]] = []
        with memoryview(data) as view:
            for traf_position, traf_size, box_type, traf_header in _mp4_boxes(data, moof_position + moof_header, moof_end):
                if box_type != b"traf":
                    continue
                result = _decrypt_traf(
                    data,
                    moof_start,
                    traf_position + traf_header,
                    traf_position + traf_size,
                    mdat_ranges,
                    key_map,
                    fallback_key,
                    default_groups_by_track or {},
                    sample_entry_encrypted_by_track or {},
                    view=view,
                    decrypter=decrypter,
                    implicit_base=implicit_base,
                    hvcc_by_track=hvcc_by_track,
                )
                if not result.complete:
                    return _FragmentDecryptResult()
                if result.data_end is not None:
                    implicit_base = result.data_end
                fragment_ranges.extend(result.data_ranges)
                if result.changed:
                    changed = True
                if result.handled_clear:
                    handled_clear = True
        if not _disjoint_sample_ranges(fragment_ranges):
            return _FragmentDecryptResult()
        if release_callback:
            next_moof = moofs[moof_index + 1][0] if moof_index + 1 < len(moofs) else len(data)
            release_callback(next_moof)
        if progress_callback:
            now = monotonic()
            if moof_index + 1 == len(moofs) or now - last_progress >= 0.5:
                progress_callback(moof_index + 1, len(moofs))
                last_progress = now
    return _FragmentDecryptResult(changed=changed, handled_clear=handled_clear)


def _decrypt_traf(
    data: bytearray,
    moof_start: int,
    traf_start: int,
    traf_end: int,
    mdat_ranges: list[tuple[int, int]],
    key_map: dict[str, bytes],
    fallback_key: bytes | None,
    default_groups_by_track: dict[int, _SeigGroup],
    sample_entry_encrypted_by_track: dict[int, tuple[bool, ...]],
    *,
    view: memoryview | None = None,
    decrypter: str = "python",
    file_offset: int = 0,
    implicit_base: int | None = None,
    hvcc_by_track: dict[int, bytes] | None = None,
) -> _FragmentDecryptResult:
    default_sample_size: int | None = None
    track_id: int | None = None
    track_id_position: int | None = None
    sample_description_index = 1
    base_data_offset: int | None = None
    default_base_is_moof = False
    groups: list[_SeigGroup] = []
    sbgp_entries: list[tuple[int, int]] = []
    senc_by_iv_size: dict[int, list[_SampleEncryption]] = {}
    aux_by_iv_size: dict[int, list[_SampleEncryption]] = {}
    truns: list[_TrunInfo] = []
    has_senc = False
    has_saiz = False
    has_saio = False

    for position, size, box_type, header_size in _mp4_boxes(data, traf_start, traf_end):
        if box_type == b"tfhd":
            tfhd = _parse_tfhd(data, position, size, header_size)
            if tfhd is None:
                return _FragmentDecryptResult()
            track_id = tfhd.track_id
            track_id_position = tfhd.track_id_position
            sample_description_index = tfhd.sample_description_index
            default_sample_size = tfhd.default_sample_size
            base_data_offset = tfhd.base_data_offset
            default_base_is_moof = tfhd.default_base_is_moof
        elif box_type == b"sgpd":
            parsed_groups = _parse_sgpd_seig(data, position, size, header_size)
            if parsed_groups:
                groups = parsed_groups
        elif box_type == b"sbgp":
            parsed_sbgp = _parse_sbgp_seig(data, position, size, header_size)
            if parsed_sbgp:
                sbgp_entries = parsed_sbgp
        elif box_type == b"trun":
            trun = _parse_trun(data, position, size, header_size, default_sample_size)
            if trun is None:
                return _FragmentDecryptResult()
            if trun.sample_sizes:
                truns.append(trun)
        elif box_type == b"senc" or (
            box_type == b"uuid" and _is_piff_sample_encryption_box(data, position, size, header_size)
        ):
            if _senc_has_entries(data, position, size, header_size, is_piff=(box_type == b"uuid")):
                has_senc = True
        elif box_type == b"saiz":
            has_saiz = True
        elif box_type == b"saio":
            has_saio = True

    metadata_track_id = _matching_init_track_id(track_id, default_groups_by_track, sample_entry_encrypted_by_track)
    if metadata_track_id is not None and track_id_position is not None and metadata_track_id != track_id:
        data[track_id_position : track_id_position + 4] = metadata_track_id.to_bytes(4, "big")

    default_track_group = default_groups_by_track.get(metadata_track_id) if metadata_track_id is not None else None
    if not groups and default_track_group is not None:
        groups = [default_track_group]
    elif groups and default_track_group is not None:
        groups = [
            _SeigGroup(
                kid=g.kid,
                iv_size=g.iv_size,
                scheme=default_track_group.scheme if (g.iv_size == 0 and g.constant_iv is not None) else g.scheme,
                constant_iv=g.constant_iv,
                crypt_byte_block=g.crypt_byte_block or default_track_group.crypt_byte_block,
                skip_byte_block=g.skip_byte_block or default_track_group.skip_byte_block,
                is_protected=g.is_protected,
            )
            if g.is_protected
            else g
            for g in groups
        ]

    if track_id is None or not truns:
        return _FragmentDecryptResult()

    base = moof_start if default_base_is_moof or implicit_base is None else implicit_base
    if base_data_offset is not None:
        base = base_data_offset - file_offset
    next_sample_start: int | None = None
    runs: list[tuple[int, _TrunInfo]] = []
    data_ranges: list[tuple[int, int]] = []
    for trun in truns:
        if trun.data_offset is not None:
            start = base + trun.data_offset
        elif next_sample_start is not None:
            start = next_sample_start
        elif base_data_offset is not None or base != moof_start:
            start = base
        else:
            # Keep support for single-track streams that omit trun.data_offset.
            # The candidate must follow this moof, not the first moof in the file.
            index = bisect_right(mdat_ranges, moof_start, key=_MDAT_RANGE_START)
            if index == len(mdat_ranges):
                return _FragmentDecryptResult()
            start = mdat_ranges[index][0]
        end = start + sum(trun.sample_sizes)
        if (next_sample_start is not None and start < next_sample_start) or not _range_inside_any(
            start, end, mdat_ranges
        ):
            return _FragmentDecryptResult()
        next_sample_start = end
        runs.append((start, trun))
        data_ranges.append((start, end))

    sample_entry_states = sample_entry_encrypted_by_track.get(metadata_track_id or -1)
    if sample_entry_states:
        if not 1 <= sample_description_index <= len(sample_entry_states):
            return _FragmentDecryptResult()
        if not sample_entry_states[sample_description_index - 1] and not (has_senc or has_saiz and has_saio):
            return _FragmentDecryptResult(handled_clear=True, data_ranges=tuple(data_ranges))
    if not groups:
        return _FragmentDecryptResult()

    sample_count = sum(len(trun.sample_sizes) for trun in truns)
    sample_groups = _expand_sample_groups(groups, sbgp_entries, sample_count)
    if not sample_groups:
        return _FragmentDecryptResult()

    # FairPlay / HLS HEVC CBCS tracks sometimes omit ``senc``/``saiz``/``saio``
    # entirely, keeping NAL length prefixes and HEVC slice headers clear while
    # encrypting slice data after the header with ``tenc.constant_iv``.
    hvcc_body = (hvcc_by_track or {}).get(metadata_track_id) if metadata_track_id is not None else None
    if (
        hvcc_body
        and not has_senc
        and not (has_saiz and has_saio)
        and any(
            g.is_protected and g.scheme == b"cbcs" and g.iv_size == 0 and g.constant_iv is not None
            for g in groups
        )
    ):
        no_senc_res = _try_decrypt_hevc_no_senc_traf(
            data,
            runs,
            sample_groups,
            hvcc_body,
            key_map,
            fallback_key,
            tuple(data_ranges),
        )
        if no_senc_res is not None:
            return no_senc_res

    rust_kernel = require_rust_kernel() if use_rust_decrypter(decrypter) else None
    rust_ops: list[tuple[list[tuple[int, int]], bytes, bytes, bool, int, int]] | None = (
        [] if rust_kernel is not None else None
    )

    for group in groups:
        if group.is_protected:
            senc_by_iv_size.setdefault(group.iv_size, _parse_senc(data, traf_start, traf_end, group.iv_size))

    changed = False
    handled_clear = False
    sample_index = 0
    for sample_start, trun in runs:
        for sample_size in trun.sample_sizes:
            group = sample_groups[sample_index]
            if not group.is_protected:
                handled_clear = True
                sample_start += sample_size
                sample_index += 1
                continue
            sample_encryptions = senc_by_iv_size.get(group.iv_size) or []
            if not sample_encryptions and has_saiz and has_saio:
                if group.iv_size not in aux_by_iv_size:
                    aux_by_iv_size[group.iv_size] = _parse_saiz_saio_encryption(
                        data, base, traf_start, traf_end, group.iv_size
                    )
                sample_encryptions = aux_by_iv_size[group.iv_size]
            if sample_encryptions:
                if sample_index >= len(sample_encryptions):
                    return _FragmentDecryptResult()
                enc = sample_encryptions[sample_index]
                if not enc.iv and group.constant_iv is not None:
                    enc = _SampleEncryption(group.constant_iv, enc.subsamples)
            elif group.constant_iv is not None and not (has_senc or has_saiz and has_saio):
                enc = _SampleEncryption(group.constant_iv, ())
            else:
                return _FragmentDecryptResult()
            subsamples = enc.subsamples
            clear_only = (
                bool(subsamples)
                and subsamples[0][1] == 0
                and all(encrypted_size == 0 for _clear_size, encrypted_size in subsamples)
                and sum(clear_size for clear_size, _encrypted_size in subsamples) == sample_size
            )
            if clear_only or sample_size == 0:
                # A CENC sample may be explicitly all-clear while its track still
                # uses an encrypted sample entry. It is handled media, not an
                # unsupported fragment and does not need a decryption key.
                handled_clear = True
                sample_start += sample_size
                sample_index += 1
                continue
            key = key_map.get(group.kid) or fallback_key
            if key is None:
                raise CencFragmentKeyError(group.kid)
            if rust_ops is not None:
                ranges = _collect_sample_cipher_ranges(sample_start, sample_size, enc, mdat_ranges)
                if ranges:
                    rust_ops.append(
                        (
                            ranges,
                            key,
                            enc.iv,
                            group.scheme in CBC_SCHEMES,
                            group.crypt_byte_block,
                            group.skip_byte_block,
                        )
                    )
                else:
                    return _FragmentDecryptResult()
            elif _decrypt_sample(data, sample_start, sample_size, enc, key, mdat_ranges, group, view=view):
                changed = True
            else:
                return _FragmentDecryptResult()
            sample_start += sample_size
            sample_index += 1
    if rust_ops:
        if rust_kernel.decrypt_cenc_traf_inplace(data, rust_ops):
            changed = True
    return _FragmentDecryptResult(changed=changed, handled_clear=handled_clear, data_ranges=tuple(data_ranges))


def _disjoint_sample_ranges(ranges: list[tuple[int, int]]) -> bool:
    if len(ranges) < 2:
        return True
    end = -1
    for start, stop in sorted(ranges):
        if start == stop:
            continue
        if start < end:
            return False
        end = stop
    return True


def _collect_sample_cipher_ranges(
    sample_start: int,
    sample_size: int,
    enc: _SampleEncryption,
    mdat_ranges: list[tuple[int, int]],
) -> list[tuple[int, int]] | None:
    if sample_size <= 0 or not _range_inside_any(sample_start, sample_start + sample_size, mdat_ranges):
        return None
    ranges: list[tuple[int, int]] = []
    if enc.subsamples:
        cursor = sample_start
        sample_end = sample_start + sample_size
        for clear_size, encrypted_size in enc.subsamples:
            cursor += clear_size
            encrypted_end = cursor + encrypted_size
            if encrypted_end > sample_end:
                return None
            if encrypted_size > 0:
                ranges.append((cursor, encrypted_end))
            cursor = encrypted_end
    else:
        ranges.append((sample_start, sample_start + sample_size))
    return ranges or None


def _decrypt_sample(
    data: bytearray,
    sample_start: int,
    sample_size: int,
    enc: _SampleEncryption,
    key: bytes,
    mdat_ranges: list[tuple[int, int]],
    group: _SeigGroup,
    *,
    view: memoryview | None = None,
) -> bool:
    ranges = _collect_sample_cipher_ranges(sample_start, sample_size, enc, mdat_ranges)
    if not ranges:
        return False
    own_view = view is None
    mv = memoryview(data) if own_view else view
    try:
        if group.scheme in CBC_SCHEMES:
            iv = enc.iv
            cb = group.crypt_byte_block
            sb = group.skip_byte_block
            for start, end in ranges:
                _aes_cbc_decrypt_pattern_inplace(mv, start, end, key, iv, cb, sb)
            return True
        if len(ranges) == 1:
            start, end = ranges[0]
            mv[start:end] = _aes_ctr_crypt(key, enc.iv, mv[start:end])
            return True
        encrypted = b"".join(mv[start:end] for start, end in ranges)
        clear = _aes_ctr_crypt(key, enc.iv, encrypted)
        clear_mv = memoryview(clear)
        try:
            cursor = 0
            for start, end in ranges:
                size = end - start
                mv[start:end] = clear_mv[cursor : cursor + size]
                cursor += size
        finally:
            clear_mv.release()
        return True
    finally:
        if own_view:
            mv.release()


def _parse_tfhd(data: bytes | bytearray, position: int, size: int, header_size: int) -> _TfhdInfo | None:
    payload = position + header_size
    if payload + 8 > position + size:
        return None
    flags = int.from_bytes(data[payload + 1 : payload + 4], "big")
    cursor = payload + 4
    if cursor + 4 > position + size:
        return None
    track_id_position = cursor
    track_id = int.from_bytes(data[cursor : cursor + 4], "big")
    cursor += 4
    sample_description_index = 1
    base_data_offset = None
    if flags & 0x000001:
        if cursor + 8 > position + size:
            return None
        base_data_offset = _STRUCT_U64.unpack_from(data, cursor)[0]
        cursor += 8
    if flags & 0x000002:
        if cursor + 4 > position + size:
            return None
        sample_description_index = _STRUCT_U32.unpack_from(data, cursor)[0]
        cursor += 4
    if flags & 0x000008:
        cursor += 4
    default_sample_size: int | None = None
    if flags & 0x000010:
        if cursor + 4 > position + size:
            return None
        default_sample_size = _STRUCT_U32.unpack_from(data, cursor)[0]
        cursor += 4
    if flags & 0x000020:
        cursor += 4
    if cursor > position + size:
        return None
    return _TfhdInfo(
        track_id=track_id,
        track_id_position=track_id_position,
        sample_description_index=sample_description_index,
        default_sample_size=default_sample_size,
        base_data_offset=base_data_offset,
        default_base_is_moof=bool(flags & 0x020000),
    )


def _matching_init_track_id(
    fragment_track_id: int | None,
    default_groups_by_track: dict[int, _SeigGroup],
    sample_entry_encrypted_by_track: dict[int, tuple[bool, ...]],
) -> int | None:
    if fragment_track_id is None:
        return None
    init_track_ids = set(default_groups_by_track) | set(sample_entry_encrypted_by_track)
    if fragment_track_id in init_track_ids or len(init_track_ids) != 1:
        return fragment_track_id
    return next(iter(init_track_ids))


def _sample_entry_encryption_states_from_init(data: bytes | bytearray) -> dict[int, tuple[bool, ...]]:
    states: dict[int, tuple[bool, ...]] = {}
    for moov_position, moov_size, moov_type, moov_header in _mp4_boxes(data):
        if moov_type != b"moov":
            continue
        moov_end = moov_position + moov_size
        for trak_position, trak_size, trak_type, trak_header in _mp4_boxes(data, moov_position + moov_header, moov_end):
            if trak_type != b"trak":
                continue
            trak_end = trak_position + trak_size
            track_id = _trak_track_id(data, trak_position + trak_header, trak_end)
            track_states = _trak_sample_entry_encryption_states(data, trak_position + trak_header, trak_end)
            if track_id is not None and track_states is not None:
                states[track_id] = track_states
    return states


def _trak_sample_entry_encryption_states(data: bytes | bytearray, start: int, end: int) -> tuple[bool, ...] | None:
    for position, size, _box_type, header_size in _find_boxes(data, start, end, b"stsd", {b"mdia", b"minf", b"stbl"}):
        payload = position + header_size
        if payload + 8 > position + size:
            return None
        cursor = payload + 4
        entry_count = int.from_bytes(data[cursor : cursor + 4], "big")
        cursor += 4
        if entry_count == 0:
            return None
        states: list[bool] = []
        for _ in range(entry_count):
            if cursor + 8 > position + size:
                return None
            entry_size = int.from_bytes(data[cursor : cursor + 4], "big")
            if entry_size < 8 or cursor + entry_size > position + size:
                return None
            entry = bytes(data[cursor : cursor + entry_size])
            states.append(_sample_entry_is_encrypted(entry))
            cursor += entry_size
        if cursor != position + size:
            return None
        return tuple(states)
    return None


def _sample_entry_is_encrypted(entry: bytes) -> bool:
    if len(entry) < 8:
        return False
    entry_type = bytes(entry[4:8]).lower()
    if entry_type.startswith(b"enc"):
        return True
    return _has_box_type(entry, b"sinf") or _has_box_type(entry, b"tenc")


def _find_boxes(
    data: bytes | bytearray,
    start: int,
    end: int,
    wanted: bytes,
    containers: set[bytes],
):
    for position, size, box_type, header_size in _mp4_boxes(data, start, end):
        if box_type == wanted:
            yield position, size, box_type, header_size
        elif box_type in containers:
            yield from _find_boxes(data, position + header_size, position + size, wanted, containers)


def _parse_trun(
    data: bytes | bytearray,
    position: int,
    size: int,
    header_size: int,
    default_sample_size: int | None,
) -> _TrunInfo | None:
    payload = position + header_size
    end = position + size
    if payload + 8 > end:
        return None
    flags = (data[payload + 1] << 16) | (data[payload + 2] << 8) | data[payload + 3]
    cursor = payload + 4
    sample_count = _STRUCT_U32.unpack_from(data, cursor)[0]
    cursor += 4
    data_offset: int | None = None
    if flags & 0x000001:
        if cursor + 4 > end:
            return None
        data_offset = _STRUCT_I32.unpack_from(data, cursor)[0]
        cursor += 4
    if flags & 0x000004:
        cursor += 4
    has_duration = bool(flags & 0x000100)
    has_size = bool(flags & 0x000200)
    has_flags = bool(flags & 0x000400)
    has_cts = bool(flags & 0x000800)
    if not has_size:
        if default_sample_size is None:
            return None if sample_count else _TrunInfo((), data_offset)
        return _TrunInfo((default_sample_size,) * sample_count, data_offset)
    stride = 4 * (has_duration + has_size + has_flags + has_cts)
    if cursor + sample_count * stride > end:
        return None
    size_cursor = cursor + (4 if has_duration else 0)
    unpack_u32 = _STRUCT_U32.unpack_from
    if stride == 4:
        sample_sizes = struct.unpack_from(f">{sample_count}I", data, size_cursor)
    else:
        sample_sizes = tuple(
            unpack_u32(data, size_cursor + i * stride)[0]
            for i in range(sample_count)
        )
    return _TrunInfo(sample_sizes, data_offset)


def _parse_sgpd_seig(data: bytes | bytearray, position: int, size: int, header_size: int) -> list[_SeigGroup]:
    payload = position + header_size
    if payload + 12 > position + size:
        return []
    version = data[payload]
    cursor = payload + 4
    if data[cursor : cursor + 4] != b"seig":
        return []
    cursor += 4
    default_length: int | None = None
    if version >= 1:
        if cursor + 4 > position + size:
            return []
        default_length = int.from_bytes(data[cursor : cursor + 4], "big")
        cursor += 4
    if version >= 2:
        if cursor + 4 > position + size:
            return []
        cursor += 4  # default_group_description_index
    if cursor + 4 > position + size:
        return []
    entry_count = int.from_bytes(data[cursor : cursor + 4], "big")
    cursor += 4
    groups: list[_SeigGroup] = []
    for index in range(entry_count):
        if version >= 1 and default_length == 0:
            if cursor + 4 > position + size:
                return groups
            entry_length = int.from_bytes(data[cursor : cursor + 4], "big")
            cursor += 4
        elif default_length is not None:
            entry_length = default_length
        else:
            remaining = position + size - cursor
            entry_length = remaining // max(1, entry_count - index)
        if entry_length < 20 or cursor + entry_length > position + size:
            return groups
        entry = bytes(data[cursor : cursor + entry_length])
        cursor += entry_length
        crypt_byte_block = (entry[1] >> 4) & 0x0F
        skip_byte_block = entry[1] & 0x0F
        is_protected = (entry[2] & 0x01) != 0
        iv_size = entry[3] & 0x7F
        kid = entry[4:20].hex()
        if not is_protected:
            # Preserve 1-based group_description_index alignment for clear entries.
            groups.append(_SeigGroup(kid="", iv_size=0, is_protected=False))
            continue
        constant_iv: bytes | None = None
        if iv_size == 0 and len(entry) > 20:
            const_len = entry[20]
            if const_len in {8, 16} and 21 + const_len <= len(entry):
                constant_iv = entry[21 : 21 + const_len]
        if iv_size in {8, 16} or constant_iv is not None:
            groups.append(
                _SeigGroup(
                    kid=kid,
                    iv_size=iv_size,
                    constant_iv=constant_iv,
                    crypt_byte_block=crypt_byte_block,
                    skip_byte_block=skip_byte_block,
                    is_protected=True,
                )
            )
        else:
            groups.append(_SeigGroup(kid="", iv_size=0, is_protected=False))
    return groups


def _parse_sbgp_seig(data: bytes | bytearray, position: int, size: int, header_size: int) -> list[tuple[int, int]]:
    payload = position + header_size
    if payload + 12 > position + size:
        return []
    version = data[payload]
    cursor = payload + 4
    if data[cursor : cursor + 4] != b"seig":
        return []
    cursor += 4
    if version == 1:
        cursor += 4
    if cursor + 4 > position + size:
        return []
    entry_count = int.from_bytes(data[cursor : cursor + 4], "big")
    cursor += 4
    entries: list[tuple[int, int]] = []
    for _ in range(entry_count):
        if cursor + 8 > position + size:
            return entries
        sample_count = int.from_bytes(data[cursor : cursor + 4], "big")
        group_description_index = int.from_bytes(data[cursor + 4 : cursor + 8], "big")
        entries.append((sample_count, group_description_index))
        cursor += 8
    return entries


def _expand_sample_groups(groups: list[_SeigGroup], sbgp_entries: list[tuple[int, int]], sample_count: int) -> list[_SeigGroup]:
    if sample_count <= 0:
        return []
    if not sbgp_entries:
        return [groups[0]] * sample_count
    expanded: list[_SeigGroup] = []
    for count, index in sbgp_entries:
        group_index = index & 0xFFFF
        if group_index <= 0 or group_index > len(groups):
            group = groups[0]
        else:
            group = groups[group_index - 1]
        expanded.extend([group] * count)
    if len(expanded) < sample_count:
        expanded.extend([groups[0]] * (sample_count - len(expanded)))
    return expanded[:sample_count]


def _senc_has_entries(
    data: bytes | bytearray,
    position: int,
    size: int,
    header_size: int,
    *,
    is_piff: bool,
) -> bool:
    """Return True when a ``senc`` or PIFF box carries non-zero sample entries.

    Some live CBCS packagers (such as AWS MediaLive) emit an empty 16-byte
    ``senc`` box with ``sample_count = 0`` alongside ``constant_iv`` in ``tenc``.
    """
    payload = position + header_size + (len(PIFF_SAMPLE_ENCRYPTION_UUID) if is_piff else 0)
    return payload + 8 <= position + size and _STRUCT_U32.unpack_from(data, payload + 4)[0] > 0


def _parse_senc(data: bytes | bytearray, traf_start: int, traf_end: int, iv_size: int) -> list[_SampleEncryption]:
    unpack_u16 = _STRUCT_U16.unpack_from
    unpack_sub = _STRUCT_SUBSAMPLE.unpack_from
    for position, size, box_type, header_size in _mp4_boxes(data, traf_start, traf_end):
        if box_type == b"uuid" and _is_piff_sample_encryption_box(data, position, size, header_size):
            payload = position + header_size + len(PIFF_SAMPLE_ENCRYPTION_UUID)
        elif box_type == b"senc":
            payload = position + header_size
        else:
            continue
        box_end = position + size
        if payload + 8 > box_end:
            return []
        flags = (data[payload + 1] << 16) | (data[payload + 2] << 8) | data[payload + 3]
        cursor = payload + 4
        sample_count = _STRUCT_U32.unpack_from(data, cursor)[0]
        cursor += 4
        has_subsamples = bool(flags & 0x000002)
        samples: list[_SampleEncryption] = []
        with memoryview(data) as view:
            for _ in range(sample_count):
                if cursor + iv_size > box_end:
                    return samples
                iv = bytes(view[cursor : cursor + iv_size])
                cursor += iv_size
                if has_subsamples:
                    if cursor + 2 > box_end:
                        return samples
                    subsample_count = unpack_u16(data, cursor)[0]
                    cursor += 2
                    if cursor + subsample_count * 6 > box_end:
                        subsamples: list[tuple[int, int]] = []
                        for _sub in range(subsample_count):
                            if cursor + 6 > box_end:
                                return samples
                            subsamples.append(unpack_sub(data, cursor))
                            cursor += 6
                        samples.append(_SampleEncryption(iv, tuple(subsamples)))
                    else:
                        subsamples_tuple = tuple(
                            unpack_sub(data, cursor + i * 6)
                            for i in range(subsample_count)
                        )
                        cursor += subsample_count * 6
                        samples.append(_SampleEncryption(iv, subsamples_tuple))
                else:
                    samples.append(_SampleEncryption(iv, ()))
        return samples
    return []


def _parse_saiz_saio_encryption(
    data: bytes | bytearray,
    base: int,
    traf_start: int,
    traf_end: int,
    iv_size: int,
) -> list[_SampleEncryption]:
    sizes = _parse_saiz(data, traf_start, traf_end)
    offsets = _parse_saio(data, traf_start, traf_end)
    if not sizes or len(offsets) != 1:
        return []
    samples: list[_SampleEncryption] = []
    size_index = 0
    for offset in offsets:
        cursor = base + offset
        while size_index < len(sizes):
            info_size = sizes[size_index]
            size_index += 1
            if info_size <= 0:
                return samples
            end = cursor + info_size
            if cursor < 0 or end > len(data) or info_size < iv_size:
                return samples
            iv = bytes(data[cursor : cursor + iv_size])
            cursor += iv_size
            subsamples: list[tuple[int, int]] = []
            remaining = info_size - iv_size
            if remaining:
                if remaining < 2:
                    return samples
                subsample_count = int.from_bytes(data[cursor : cursor + 2], "big")
                cursor += 2
                if remaining < 2 + subsample_count * 6:
                    return samples
                for _ in range(subsample_count):
                    clear_size = int.from_bytes(data[cursor : cursor + 2], "big")
                    encrypted_size = int.from_bytes(data[cursor + 2 : cursor + 6], "big")
                    subsamples.append((clear_size, encrypted_size))
                    cursor += 6
            samples.append(_SampleEncryption(iv, tuple(subsamples)))
            cursor = end
    return samples


def _parse_saiz(data: bytes | bytearray, traf_start: int, traf_end: int) -> list[int]:
    for position, size, box_type, header_size in _mp4_boxes(data, traf_start, traf_end):
        if box_type != b"saiz":
            continue
        payload = position + header_size
        if payload + 9 > position + size:
            return []
        flags = int.from_bytes(data[payload + 1 : payload + 4], "big")
        cursor = payload + 4
        if flags & 0x000001:
            cursor += 8
        if cursor + 5 > position + size:
            return []
        default_size = data[cursor]
        cursor += 1
        sample_count = int.from_bytes(data[cursor : cursor + 4], "big")
        cursor += 4
        if default_size:
            return [default_size] * sample_count
        if cursor + sample_count > position + size:
            return []
        return [int(value) for value in data[cursor : cursor + sample_count]]
    return []


def _parse_saio(data: bytes | bytearray, traf_start: int, traf_end: int) -> list[int]:
    for position, size, box_type, header_size in _mp4_boxes(data, traf_start, traf_end):
        if box_type != b"saio":
            continue
        payload = position + header_size
        if payload + 8 > position + size:
            return []
        version = data[payload]
        flags = int.from_bytes(data[payload + 1 : payload + 4], "big")
        cursor = payload + 4
        if flags & 0x000001:
            cursor += 8
        if cursor + 4 > position + size:
            return []
        entry_count = int.from_bytes(data[cursor : cursor + 4], "big")
        cursor += 4
        field_size = 8 if version == 1 else 4
        offsets: list[int] = []
        for _ in range(entry_count):
            if cursor + field_size > position + size:
                return []
            offsets.append(int.from_bytes(data[cursor : cursor + field_size], "big"))
            cursor += field_size
        return offsets
    return []


def _mark_fragment_encryption_boxes_clear(data: bytearray) -> None:
    for position, size, box_type, header_size in _mp4_boxes(data):
        if box_type != b"moof":
            continue
        _mark_fragment_encryption_boxes_clear_in_range(data, position + header_size, position + size)


def _mark_fragment_encryption_boxes_clear_in_range(data: bytearray, start: int, end: int) -> None:
    for position, size, box_type, header_size in _mp4_boxes(data, start, end):
        box_end = position + size
        if box_type in {b"traf", b"moof"}:
            _mark_fragment_encryption_boxes_clear_in_range(data, position + header_size, box_end)
        elif box_type in {b"senc", b"saiz", b"saio"} or (
            box_type in {b"sbgp", b"sgpd"}
            and position + header_size + 8 <= box_end
            and data[position + header_size + 4 : position + header_size + 8] == b"seig"
        ) or (
            box_type == b"uuid" and _is_piff_sample_encryption_box(data, position, size, header_size)
        ):
            _free_box(data, position)


def _free_box(data: bytearray, position: int) -> None:
    if position + 8 <= len(data):
        data[position + 4 : position + 8] = b"free"


def _has_fragment_cenc_markers(data: bytes | bytearray) -> bool:
    return (
        _has_box_type(data, b"senc")
        or _has_piff_sample_encryption_box(data)
        or (_has_box_type(data, b"saiz") and _has_box_type(data, b"saio"))
    ) and _has_box_type(data, b"mdat")


def _is_explicitly_clear_fragmented_mp4(
    data: bytes | bytearray,
    init_metadata: CencInitMetadata | None,
) -> bool:
    """Return true for a fragmented MP4 with proven clear sample entries.

    The manifest can conservatively label a track encrypted even when the
    downloaded media is clear.  Only accept that fallback when the init
    metadata contains sample-entry states, all are clear, and no CENC/CBCS
    defaults or scheme boxes were found; malformed or partially encrypted
    files must still use the normal unsupported-layout error.
    """
    if init_metadata is None or init_metadata.schemes or init_metadata.default_groups_by_track:
        return False
    # ``sgpd``/``sbgp`` are also used for ordinary media groups such as
    # ``roll`` (Apple's audio playlists commonly carry these).  Their
    # presence alone does not mean that samples are encrypted.  Only the
    # ``seig`` grouping type describes per-sample CENC/CBCS encryption.
    if _has_box_type(data, b"tenc") or _has_box_type(data, b"sinf") or _has_encryption_group_boxes(data):
        return False
    states = init_metadata.sample_entry_encrypted_by_track
    if not states or not any(box[2] == b"moof" for box in _mp4_boxes(data)):
        return False
    if not _has_box_type(data, b"mdat"):
        return False
    return all(entries and not any(entries) for entries in states.values())


def _has_encryption_group_boxes(data: bytes | bytearray) -> bool:
    """Return whether *data* contains an encryption ``seig`` group box.

    ISO-BMFF uses the same ``sgpd``/``sbgp`` boxes for many non-DRM sample
    groups.  Looking only at the box type makes clear Apple HLS audio
    fragments (which use ``roll`` groups) look unsupported.  The grouping
    type is the four bytes immediately following the full-box version/flags.
    """
    for box_type in (b"sgpd", b"sbgp"):
        for position, size in _scan_box_ranges(data, box_type):
            payload = position + 8
            if payload + 8 <= position + size and bytes(data[payload + 4 : payload + 8]) == b"seig":
                return True
    return False


def _has_piff_sample_encryption_box(data: bytes | bytearray) -> bool:
    for moof_position, moof_size, moof_type, moof_header in _mp4_boxes(data):
        if moof_type != b"moof":
            continue
        moof_end = moof_position + moof_size
        for traf_position, traf_size, traf_type, traf_header in _mp4_boxes(data, moof_position + moof_header, moof_end):
            if traf_type != b"traf":
                continue
            traf_end = traf_position + traf_size
            for position, size, box_type, header_size in _mp4_boxes(data, traf_position + traf_header, traf_end):
                if box_type == b"uuid" and _is_piff_sample_encryption_box(data, position, size, header_size):
                    return True
    return False


def _is_piff_sample_encryption_box(
    data: bytes | bytearray,
    position: int,
    size: int,
    header_size: int,
) -> bool:
    uuid_start = position + header_size
    uuid_end = uuid_start + len(PIFF_SAMPLE_ENCRYPTION_UUID)
    return uuid_end <= position + size and bytes(data[uuid_start:uuid_end]) == PIFF_SAMPLE_ENCRYPTION_UUID


def _hvcc_from_init(data: bytes | bytearray) -> dict[int, bytes]:
    """Extract raw ``hvcC`` box payloads per track ID for no-``senc`` HEVC CBCS."""
    hvcc_map: dict[int, bytes] = {}
    for moov_position, moov_size, moov_type, moov_header in _mp4_boxes(data):
        if moov_type != b"moov":
            continue
        moov_end = moov_position + moov_size
        for trak_position, trak_size, trak_type, trak_header in _mp4_boxes(data, moov_position + moov_header, moov_end):
            if trak_type != b"trak":
                continue
            trak_end = trak_position + trak_size
            track_id = _trak_track_id(data, trak_position + trak_header, trak_end)
            if track_id is None:
                continue
            for mdia_pos, mdia_size, mdia_type, mdia_hdr in _mp4_boxes(data, trak_position + trak_header, trak_end):
                if mdia_type != b"mdia":
                    continue
                for minf_pos, minf_size, minf_type, minf_hdr in _mp4_boxes(data, mdia_pos + mdia_hdr, mdia_pos + mdia_size):
                    if minf_type != b"minf":
                        continue
                    for stbl_pos, stbl_size, stbl_type, stbl_hdr in _mp4_boxes(data, minf_pos + minf_hdr, minf_pos + minf_size):
                        if stbl_type != b"stbl":
                            continue
                        for stsd_pos, stsd_size, stsd_type, stsd_hdr in _mp4_boxes(data, stbl_pos + stbl_hdr, stbl_pos + stbl_size):
                            if stsd_type != b"stsd":
                                continue
                            entries_start = stsd_pos + stsd_hdr + 8
                            stsd_end = stsd_pos + stsd_size
                            if entries_start >= stsd_end:
                                continue
                            for ent_pos, ent_size, ent_type, ent_hdr in _mp4_boxes(data, entries_start, stsd_end):
                                if ent_type not in {b"encv", b"hvc1", b"hev1"}:
                                    continue
                                child_start = ent_pos + ent_hdr + 78
                                ent_end = ent_pos + ent_size
                                if child_start >= ent_end:
                                    continue
                                for cpos, csize, ctype, chdr in _mp4_boxes(data, child_start, ent_end):
                                    if ctype == b"hvcC":
                                        hvcc_map[track_id] = bytes(data[cpos + chdr : cpos + csize])
                                        break
    return hvcc_map


def _try_decrypt_hevc_no_senc_traf(
    data: bytearray,
    runs: list[tuple[int, _TrunInfo]],
    sample_groups: list[_SeigGroup],
    hvcc_body: bytes,
    key_map: dict[str, bytes],
    fallback_key: bytes | None,
    data_ranges: tuple[tuple[int, int], ...],
) -> _FragmentDecryptResult | None:
    """Decrypt a no-``senc`` HEVC ``cbcs`` ``traf`` by parsing clear HEVC slice headers."""
    from .cbcs_media.crypto import expand_cbc_iv
    from .cbcs_media.hevc import (
        HevcBitstreamError,
        decrypt_hevc_no_senc_sample,
        looks_like_clear_length_prefixed_hevc,
        parse_hevc_param_sets,
    )

    try:
        params = parse_hevc_param_sets(hvcc_body)
    except HevcBitstreamError:
        return None

    probe_samples: list[bytes] = []
    for sample_start, trun in runs:
        pos = sample_start
        for sample_size in trun.sample_sizes:
            if sample_size > 0:
                probe_samples.append(bytes(data[pos : pos + sample_size]))
                if len(probe_samples) >= 3:
                    break
            pos += sample_size
        if len(probe_samples) >= 3:
            break
    if not probe_samples or not any(looks_like_clear_length_prefixed_hevc(s, params) for s in probe_samples):
        return None

    changed = False
    handled_clear = False
    sample_index = 0
    for sample_start, trun in runs:
        pos = sample_start
        for sample_size in trun.sample_sizes:
            group = sample_groups[sample_index]
            sample_index += 1
            if not group.is_protected or sample_size == 0:
                handled_clear = True
                pos += sample_size
                continue
            if group.constant_iv is None:
                return None
            key = key_map.get(group.kid) or fallback_key
            if key is None:
                raise CencFragmentKeyError(group.kid)
            raw_sample = bytes(data[pos : pos + sample_size])
            try:
                clear_sample = decrypt_hevc_no_senc_sample(
                    raw_sample,
                    key,
                    expand_cbc_iv(group.constant_iv),
                    params,
                    crypt_byte_block=group.crypt_byte_block,
                    skip_byte_block=group.skip_byte_block,
                )
            except HevcBitstreamError:
                return None
            if len(clear_sample) != sample_size:
                return None
            if clear_sample != raw_sample:
                data[pos : pos + sample_size] = clear_sample
                changed = True
            else:
                handled_clear = True
            pos += sample_size
    return _FragmentDecryptResult(changed=changed, handled_clear=handled_clear, data_ranges=data_ranges)


def _default_groups_from_init(data: bytes | bytearray, expected_kids: Iterable[str | None] | None) -> dict[int, _SeigGroup]:
    expected = [kid for kid in (_normalize_kid(value) for value in expected_kids or []) if kid]
    fallback_kid = expected[0] if len(expected) == 1 else None
    groups: dict[int, _SeigGroup] = {}
    for moov_position, moov_size, moov_type, moov_header in _mp4_boxes(data):
        if moov_type != b"moov":
            continue
        moov_end = moov_position + moov_size
        for trak_position, trak_size, trak_type, trak_header in _mp4_boxes(data, moov_position + moov_header, moov_end):
            if trak_type != b"trak":
                continue
            trak_end = trak_position + trak_size
            track_id = _trak_track_id(data, trak_position + trak_header, trak_end)
            default = _trak_tenc_default(data, trak_position + trak_header, trak_end, fallback_kid)
            if track_id is not None and default is not None:
                groups[track_id] = _group_from_tenc_default(default)
    if groups:
        return groups
    schemes = _mp4_schemes(data)
    fallback_scheme = next(iter(schemes), b"cenc")
    defaults = _all_tenc_defaults(data, fallback_kid, fallback_scheme)
    if len(defaults) == 1:
        return {1: _group_from_tenc_default(defaults[0])}
    return {}


def _with_default_constant_iv(groups: dict[int, _SeigGroup], constant_iv: bytes) -> dict[int, _SeigGroup]:
    if len(constant_iv) not in {8, 16}:
        return groups
    updated: dict[int, _SeigGroup] = {}
    for track_id, group in groups.items():
        if group.constant_iv is None and group.iv_size == 0 and group.scheme in CBC_SCHEMES:
            updated[track_id] = _SeigGroup(
                kid=group.kid,
                iv_size=group.iv_size,
                scheme=group.scheme,
                constant_iv=constant_iv if len(constant_iv) == 16 else constant_iv + b"\x00" * 8,
                crypt_byte_block=group.crypt_byte_block,
                skip_byte_block=group.skip_byte_block,
            )
        else:
            updated[track_id] = group
    return updated


def _trak_track_id(data: bytes | bytearray, start: int, end: int) -> int | None:
    for position, size, box_type, header_size in _mp4_boxes(data, start, end):
        if box_type == b"tkhd":
            payload = position + header_size
            if payload + 8 > position + size:
                return None
            version = data[payload]
            cursor = payload + 4
            cursor += 16 if version == 1 else 8
            if cursor + 4 <= position + size:
                return int.from_bytes(data[cursor : cursor + 4], "big")
            return None
    return None


def _trak_tenc_default(data: bytes | bytearray, start: int, end: int, fallback_kid: str | None) -> _TencDefault | None:
    trak_data = data[start:end]
    schemes = _mp4_schemes(trak_data)
    scheme = next(iter(schemes), b"cenc")
    defaults = _all_tenc_defaults(trak_data, fallback_kid, scheme)
    return defaults[0] if defaults else None


def _group_from_tenc_default(default: _TencDefault) -> _SeigGroup:
    return _SeigGroup(
        kid=default.kid,
        iv_size=default.iv_size,
        scheme=default.scheme,
        constant_iv=default.constant_iv,
        crypt_byte_block=default.crypt_byte_block,
        skip_byte_block=default.skip_byte_block,
    )


def _all_tenc_defaults(data: bytes | bytearray, fallback_kid: str | None, scheme: bytes = b"cenc") -> list[_TencDefault]:
    defaults: list[_TencDefault] = []
    for position, size in _scan_box_ranges(data, b"tenc"):
        parsed = _parse_tenc_default(data[position : position + size], fallback_kid, scheme)
        if parsed:
            defaults.append(parsed)
    return defaults


def _parse_tenc_default(box: bytes | bytearray, fallback_kid: str | None, scheme: bytes = b"cenc") -> _TencDefault | None:
    version = box[8] if len(box) > 8 else 0
    candidates = [(16, 14, 15, 13), (15, 13, 14, 12)] if version == 1 else [(15, 13, 14, None), (16, 14, 15, None)]
    for kid_offset, protected_offset, iv_size_offset, pattern_offset in candidates:
        if len(box) < kid_offset + 16:
            continue
        is_protected = box[protected_offset] != 0
        iv_size = box[iv_size_offset]
        if not is_protected:
            continue
        kid = bytes(box[kid_offset : kid_offset + 16]).hex()
        if kid == "0" * 32 and fallback_kid:
            kid = fallback_kid
        cursor = kid_offset + 16
        constant_iv: bytes | None = None
        if iv_size == 0:
            if cursor < len(box):
                constant_iv_size = box[cursor]
                cursor += 1
                if constant_iv_size not in {8, 16} or cursor + constant_iv_size > len(box):
                    continue
                constant_iv = bytes(box[cursor : cursor + constant_iv_size])
        elif iv_size not in {8, 16}:
            continue
        pattern = box[pattern_offset] if pattern_offset is not None and pattern_offset < len(box) else 0
        return _TencDefault(
            kid=kid,
            iv_size=iv_size,
            scheme=scheme,
            constant_iv=constant_iv,
            crypt_byte_block=(pattern >> 4) & 0x0F,
            skip_byte_block=pattern & 0x0F,
        )
    return None


def _mp4_schemes(data: bytes | bytearray) -> set[bytes]:
    schemes: set[bytes] = set()
    for position, size in _scan_box_ranges(data, b"schm"):
        payload = position + 8
        if payload + 12 <= position + size:
            schemes.add(bytes(data[payload + 4 : payload + 8]))
    return schemes


def _fragment_key_map(keys: Iterable[object], expected_kids: Iterable[str | None] | None = None) -> tuple[dict[str, bytes], bytes | None]:
    key_map: dict[str, bytes] = {}
    raw_fallback_key: bytes | None = None
    for raw_key in keys:
        key_text = str(getattr(raw_key, "key", "")).lower().replace("-", "")
        if len(key_text) != 32:
            continue
        key_bytes = bytes.fromhex(key_text)
        kid = _normalize_kid(getattr(raw_key, "kid", None))
        if kid:
            key_map[kid] = key_bytes
        elif raw_fallback_key is None:
            raw_fallback_key = key_bytes
    for kid, key_bytes in list(key_map.items()):
        alias = uuid.UUID(hex=kid).bytes_le.hex()
        if alias != kid:
            key_map.setdefault(alias, key_bytes)
    return key_map, raw_fallback_key


def _same_file(left: Path, right: Path) -> bool:
    """Return whether two paths address the same file without reading it."""
    if left == right:
        return True
    try:
        return left.samefile(right)
    except OSError:
        return False


def _normalize_kid(value: object | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower().replace("-", "")
    if len(text) == 32 and all(char in "0123456789abcdef" for char in text):
        return text
    return None


def _top_level_mdat_payload_ranges(data: bytes | bytearray) -> list[tuple[int, int]]:
    return [(position + header_size, position + size) for position, size, box_type, header_size in _mp4_boxes(data) if box_type == b"mdat"]


def _first_mdat_payload_start(ranges: list[tuple[int, int]]) -> int:
    return ranges[0][0]


def _range_inside_any(start: int, end: int, ranges: list[tuple[int, int]]) -> bool:
    # Top-level mdat payloads are ordered and disjoint, as emitted by
    # _mp4_boxes. Locate the only possible containing payload without scanning
    # every earlier fragment for every audio/video sample. Keep the end check:
    # a sample spanning two payloads or a box header must still be rejected.
    index = bisect_right(ranges, start, key=_MDAT_RANGE_START) - 1
    return index >= 0 and end <= ranges[index][1]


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


def _has_box_type(data: bytes | bytearray, box_type: bytes) -> bool:
    return bool(_scan_box_ranges(data, box_type))


def _scan_box_ranges(data: bytes | bytearray, box_type: bytes) -> list[tuple[int, int]]:
    return box_ranges(data, box_type)


_SBOX = [
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
]

_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]
_INV_SBOX: list[int] | None = None


def _aes_ctr_crypt(key: bytes, iv: bytes, data: bytes | memoryview) -> bytes:
    if not data:
        return b""
    if len(key) != 16:
        raise ValueError("AES-128 key must be 16 bytes.")
    if len(iv) == 16:
        counter_block = iv
    elif len(iv) == 8:
        counter_block = iv + b"\x00\x00\x00\x00\x00\x00\x00\x00"
    else:
        raise ValueError(f"Unsupported CENC IV size: {len(iv)}")
    cryptography_backend = _cryptography_cipher_backend()
    if cryptography_backend is not None:
        Cipher, _algorithms, modes = cryptography_backend
        decryptor = Cipher(_cryptography_aes_algorithm(key), modes.CTR(counter_block)).decryptor()
        return decryptor.update(data) + decryptor.finalize()
    crypto_aes = _crypto_aes_module()
    if crypto_aes is not None:
        AES = crypto_aes
        cipher = AES.new(key, AES.MODE_CTR, nonce=b"", initial_value=int.from_bytes(counter_block, "big"))
        return cipher.decrypt(bytes(data) if isinstance(data, memoryview) else data)
    raw = bytes(data) if isinstance(data, memoryview) else data
    counter = int.from_bytes(counter_block, "big")
    expanded = _aes128_expand_key(key)
    output = bytearray()
    for offset in range(0, len(raw), 16):
        block = raw[offset : offset + 16]
        keystream = _aes128_encrypt_block(counter.to_bytes(16, "big"), expanded)
        output.extend(bytes(value ^ keystream[index] for index, value in enumerate(block)))
        counter = (counter + 1) & ((1 << 128) - 1)
    return bytes(output)


def _aes_cbc_decrypt_pattern_inplace(
    view: memoryview,
    start: int,
    end: int,
    key: bytes,
    iv: bytes,
    crypt_byte_block: int = 0,
    skip_byte_block: int = 0,
) -> None:
    if len(key) != 16:
        raise ValueError("AES-128 key must be 16 bytes.")
    if len(iv) != 16:
        raise ValueError(f"Unsupported CBCS IV size: {len(iv)}")
    full_length = ((end - start) // 16) * 16
    if full_length <= 0:
        return
    stop = start + full_length
    if crypt_byte_block <= 0 or skip_byte_block <= 0:
        view[start:stop] = _aes_cbc_decrypt_full_blocks(key, iv, view[start:stop])
        return

    csize = crypt_byte_block * 16
    step = (crypt_byte_block + skip_byte_block) * 16
    # In CBCS pattern mode, CBC chaining carries across only the encrypted
    # stripes (ignoring skipped stripes). Gathering those stripes into one
    # contiguous buffer and decrypting with a single hardware AES-CBC call is
    # mathematically identical while avoiding copying the clear (typically 90%)
    # bytes at all.
    full_stop = start + (full_length // step) * step
    if full_stop < stop:
        enc_blob = b"".join(
            [
                *(view[o : o + csize] for o in range(start, full_stop, step)),
                view[full_stop : min(full_stop + csize, stop)],
            ]
        )
    else:
        enc_blob = b"".join(view[o : o + csize] for o in range(start, full_stop, step))
    if not enc_blob:
        return
    clear_blob = _aes_cbc_decrypt_full_blocks(key, iv, enc_blob)
    clear_mv = memoryview(clear_blob)
    try:
        src = 0
        for dst in range(start, full_stop, step):
            view[dst : dst + csize] = clear_mv[src : src + csize]
            src += csize
        if full_stop < stop:
            rem = min(csize, stop - full_stop)
            view[full_stop : full_stop + rem] = clear_mv[src : src + rem]
    finally:
        clear_mv.release()


def _aes_cbc_decrypt_pattern(
    key: bytes,
    iv: bytes,
    data: bytes,
    crypt_byte_block: int = 0,
    skip_byte_block: int = 0,
) -> bytes:
    if not data:
        return b""
    if len(key) != 16:
        raise ValueError("AES-128 key must be 16 bytes.")
    if len(iv) != 16:
        raise ValueError(f"Unsupported CBCS IV size: {len(iv)}")
    full_length = (len(data) // 16) * 16
    if full_length <= 0:
        return data
    if crypt_byte_block <= 0 or skip_byte_block <= 0:
        return _aes_cbc_decrypt_full_blocks(key, iv, data[:full_length]) + data[full_length:]
    output = bytearray(data)
    with memoryview(output) as view:
        _aes_cbc_decrypt_pattern_inplace(view, 0, len(output), key, iv, crypt_byte_block, skip_byte_block)
    return bytes(output)


def _aes_cbc_decrypt_full_blocks(key: bytes, iv: bytes, data: bytes | memoryview) -> bytes:
    if not data:
        return b""
    cryptography_backend = _cryptography_cipher_backend()
    if cryptography_backend is not None:
        Cipher, _algorithms, modes = cryptography_backend
        decryptor = Cipher(_cryptography_aes_algorithm(key), modes.CBC(iv)).decryptor()
        return decryptor.update(data) + decryptor.finalize()
    crypto_aes = _crypto_aes_module()
    if crypto_aes is not None:
        AES = crypto_aes
        cipher = AES.new(key, AES.MODE_CBC, iv=iv)
        return cipher.decrypt(bytes(data) if isinstance(data, memoryview) else data)
    raw = bytes(data) if isinstance(data, memoryview) else data
    clear, _previous_cipher = _aes_cbc_decrypt_blocks_with_chain(raw, iv, _aes128_expand_key(key))
    return clear


@lru_cache(maxsize=64)
def _cryptography_aes_algorithm(key: bytes):
    backend = _cryptography_cipher_backend()
    if backend is None:
        return None
    _Cipher, algorithms, _modes = backend
    return algorithms.AES(key)


def _make_aes_ecb_decryptor(key: bytes):
    cache = getattr(_AES_ECB_THREAD_LOCAL, "decryptors", None)
    if cache is None:
        cache = {}
        _AES_ECB_THREAD_LOCAL.decryptors = cache
    cached = cache.get(key)
    if cached is not None:
        return cached
    crypto_aes = _crypto_aes_module()
    if crypto_aes is not None:
        AES = crypto_aes
        cipher = AES.new(key, AES.MODE_ECB)
        result = cipher.decrypt
    else:
        cryptography_backend = _cryptography_cipher_backend()
        if cryptography_backend is None:
            return None
        Cipher, algorithms, modes = cryptography_backend
        decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        result = decryptor.update
    cache[key] = result
    return result


def _xor_bytes(left: bytes, right: bytes) -> bytes:
    strxor = _crypto_strxor()
    if strxor is not None:
        return strxor(left, right)
    return bytes(a ^ b for a, b in zip(left, right, strict=False))


@lru_cache(maxsize=1)
def _cryptography_cipher_backend():
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except Exception:
        return None
    return Cipher, algorithms, modes


@lru_cache(maxsize=1)
def _crypto_aes_module():
    try:
        from Crypto.Cipher import AES
    except Exception:
        return None
    return AES


@lru_cache(maxsize=1)
def _crypto_strxor():
    try:
        from Crypto.Util.strxor import strxor
    except Exception:
        return None
    return strxor


def _aes_cbc_decrypt_blocks_with_chain(data: bytes, iv: bytes, expanded_key: list[int]) -> tuple[bytes, bytes]:
    output = bytearray()
    previous = iv
    for offset in range(0, len(data), 16):
        block = data[offset : offset + 16]
        if len(block) < 16:
            output.extend(block)
            break
        decrypted = _aes128_decrypt_block(block, expanded_key)
        output.extend(bytes(value ^ previous[index] for index, value in enumerate(decrypted)))
        previous = block
    return bytes(output), previous


def _ctr_initial_counter(iv: bytes) -> int:
    if len(iv) == 16:
        return int.from_bytes(iv, "big")
    if len(iv) == 8:
        return int.from_bytes(iv + b"\x00" * 8, "big")
    raise ValueError(f"Unsupported CENC IV size: {len(iv)}")


def _aes128_expand_key(key: bytes) -> list[int]:
    expanded = list(key)
    rcon_index = 0
    while len(expanded) < 176:
        temp = expanded[-4:]
        if len(expanded) % 16 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[value] for value in temp]
            temp[0] ^= _RCON[rcon_index]
            rcon_index += 1
        for value in temp:
            expanded.append(expanded[-16] ^ value)
    return expanded


def _aes128_encrypt_block(block: bytes, expanded_key: list[int]) -> bytes:
    state = list(block)
    _aes_add_round_key(state, expanded_key, 0)
    for round_index in range(1, 10):
        _aes_sub_bytes(state)
        _aes_shift_rows(state)
        _aes_mix_columns(state)
        _aes_add_round_key(state, expanded_key, round_index)
    _aes_sub_bytes(state)
    _aes_shift_rows(state)
    _aes_add_round_key(state, expanded_key, 10)
    return bytes(state)


def _aes128_decrypt_block(block: bytes, expanded_key: list[int]) -> bytes:
    state = list(block)
    _aes_add_round_key(state, expanded_key, 10)
    for round_index in range(9, 0, -1):
        _aes_inv_shift_rows(state)
        _aes_inv_sub_bytes(state)
        _aes_add_round_key(state, expanded_key, round_index)
        _aes_inv_mix_columns(state)
    _aes_inv_shift_rows(state)
    _aes_inv_sub_bytes(state)
    _aes_add_round_key(state, expanded_key, 0)
    return bytes(state)


def _aes_add_round_key(state: list[int], expanded_key: list[int], round_index: int) -> None:
    offset = round_index * 16
    for index in range(16):
        state[index] ^= expanded_key[offset + index]


def _aes_sub_bytes(state: list[int]) -> None:
    for index, value in enumerate(state):
        state[index] = _SBOX[value]


def _aes_inv_sub_bytes(state: list[int]) -> None:
    inverse = _inverse_sbox()
    for index, value in enumerate(state):
        state[index] = inverse[value]


def _aes_shift_rows(state: list[int]) -> None:
    state[1], state[5], state[9], state[13] = state[5], state[9], state[13], state[1]
    state[2], state[6], state[10], state[14] = state[10], state[14], state[2], state[6]
    state[3], state[7], state[11], state[15] = state[15], state[3], state[7], state[11]


def _aes_inv_shift_rows(state: list[int]) -> None:
    state[1], state[5], state[9], state[13] = state[13], state[1], state[5], state[9]
    state[2], state[6], state[10], state[14] = state[10], state[14], state[2], state[6]
    state[3], state[7], state[11], state[15] = state[7], state[11], state[15], state[3]


def _aes_mix_columns(state: list[int]) -> None:
    for column in range(4):
        offset = column * 4
        a0, a1, a2, a3 = state[offset : offset + 4]
        state[offset] = _xtime(a0) ^ (_xtime(a1) ^ a1) ^ a2 ^ a3
        state[offset + 1] = a0 ^ _xtime(a1) ^ (_xtime(a2) ^ a2) ^ a3
        state[offset + 2] = a0 ^ a1 ^ _xtime(a2) ^ (_xtime(a3) ^ a3)
        state[offset + 3] = (_xtime(a0) ^ a0) ^ a1 ^ a2 ^ _xtime(a3)


def _aes_inv_mix_columns(state: list[int]) -> None:
    for column in range(4):
        offset = column * 4
        a0, a1, a2, a3 = state[offset : offset + 4]
        state[offset] = _gf_mul(a0, 14) ^ _gf_mul(a1, 11) ^ _gf_mul(a2, 13) ^ _gf_mul(a3, 9)
        state[offset + 1] = _gf_mul(a0, 9) ^ _gf_mul(a1, 14) ^ _gf_mul(a2, 11) ^ _gf_mul(a3, 13)
        state[offset + 2] = _gf_mul(a0, 13) ^ _gf_mul(a1, 9) ^ _gf_mul(a2, 14) ^ _gf_mul(a3, 11)
        state[offset + 3] = _gf_mul(a0, 11) ^ _gf_mul(a1, 13) ^ _gf_mul(a2, 9) ^ _gf_mul(a3, 14)


def _xtime(value: int) -> int:
    value <<= 1
    if value & 0x100:
        value ^= 0x11B
    return value & 0xFF


def _gf_mul(value: int, factor: int) -> int:
    result = 0
    current = value
    multiplier = factor
    while multiplier:
        if multiplier & 1:
            result ^= current
        current = _xtime(current)
        multiplier >>= 1
    return result & 0xFF


def _inverse_sbox() -> list[int]:
    global _INV_SBOX
    if _INV_SBOX is not None:
        return _INV_SBOX
    inverse = [0] * 256
    for index, value in enumerate(_SBOX):
        inverse[value] = index
    _INV_SBOX = inverse
    return inverse
