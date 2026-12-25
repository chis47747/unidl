"""Generic fragmented-MP4 per-segment standard AES-128-CBC / ISO CBCS decryptor.

Supports standard ISO-BMFF media tracks using per-segment ``(key, iv)`` material
provided in process memory:
- ISO/IEC 23001-7 ``cbcs`` / ``cenc`` / ``cbc1`` / ``cens`` subsample & pattern
  decryption (e.g. 1:9 CBCS H.264/HEVC video with clear NAL headers and optional
  embedded closed captions) via :func:`decrypt_cenc_fragment_bytes`.
- Whole-block AES-128-CBC decryption (trailing bytes shorter than 16 bytes
  remain clear) for whole-sample encrypted audio tracks (e.g. ALAC/AAC).
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from itertools import pairwise
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .cenc_fragment import (
    CBC_SCHEMES,
    CTR_SCHEMES,
    CencInitMetadata,
    _first_mdat_payload_start,
    _mp4_boxes,
    _parse_saiz_saio_encryption,
    _parse_senc,
    _parse_tfhd,
    _parse_trun,
    _top_level_mdat_payload_ranges,
    decrypt_cenc_fragment_bytes,
    parse_cenc_init_metadata,
)
from .crypto_backend import use_rust_decrypter
from .embedding import managed_run
from .postprocess import (
    _copy_file_to_output,
    _report_decrypt_event,
    _validate_decryption_output,
    concat_media_files,
    normalize_decrypted_mp4_init,
    parse_keys,
    restamp_fragmented_mp4_sequence,
)

MaterialProvider = Callable[[Any], tuple[bytes, bytes]]
_CAPTION_HANDLER_TYPES = frozenset({b"clcp", b"sbtl", b"text"})
_CAPTION_SAMPLE_ENTRIES = frozenset({b"c608", b"c708"})
_VIDEO_VALIDATION_MAX_FRAMES = 60


def decrypt_whole_blocks_cbc(sample: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypt complete 16-byte AES-128-CBC blocks, leaving any trailing bytes clear."""
    if len(key) != 16:
        raise ValueError("Whole-sample AES-CBC requires a 16-byte content key")
    if len(iv) != 16:
        raise ValueError("Whole-sample AES-CBC requires a 16-byte IV")
    if not sample:
        return b""
    aligned = (len(sample) // 16) * 16
    if aligned == 0:
        return bytes(sample)
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    clear_head = dec.update(sample[:aligned]) + dec.finalize()
    return clear_head + sample[aligned:]


def _init_has_caption_track(raw: bytes) -> bool:
    """Detect closed-caption / subtitle tracks inside an ISO-BMFF init segment."""
    for moov_pos, moov_size, box_type, moov_hdr in _mp4_boxes(raw, 0, len(raw)):
        if box_type != b"moov":
            continue
        for trak_pos, trak_size, trak_type, trak_hdr in _mp4_boxes(
            raw, moov_pos + moov_hdr, moov_pos + moov_size
        ):
            if trak_type != b"trak":
                continue
            for mdia_pos, mdia_size, mdia_type, mdia_hdr in _mp4_boxes(
                raw, trak_pos + trak_hdr, trak_pos + trak_size
            ):
                if mdia_type != b"mdia":
                    continue
                mdia_end = mdia_pos + mdia_size
                for child_pos, child_size, child_type, child_hdr in _mp4_boxes(
                    raw, mdia_pos + mdia_hdr, mdia_end
                ):
                    if child_type == b"hdlr":
                        handler_off = child_pos + child_hdr + 8
                        if (
                            handler_off + 4 <= child_pos + child_size
                            and raw[handler_off : handler_off + 4] in _CAPTION_HANDLER_TYPES
                        ):
                            return True
                    elif child_type == b"minf":
                        for stbl_pos, stbl_size, stbl_type, stbl_hdr in _mp4_boxes(
                            raw, child_pos + child_hdr, child_pos + child_size
                        ):
                            if stbl_type != b"stbl":
                                continue
                            for stsd_pos, stsd_size, stsd_type, stsd_hdr in _mp4_boxes(
                                raw, stbl_pos + stbl_hdr, stbl_pos + stbl_size
                            ):
                                if stsd_type != b"stsd":
                                    continue
                                entries_start = stsd_pos + stsd_hdr + 8
                                stsd_end = stsd_pos + stsd_size
                                if entries_start >= stsd_end:
                                    continue
                                for _ep, _es, entry_type, _eh in _mp4_boxes(
                                    raw, entries_start, stsd_end
                                ):
                                    if entry_type in _CAPTION_SAMPLE_ENTRIES:
                                        return True
    return False


def _uses_cbcs_fragment_decrypt(stream_type: str, metadata: CencInitMetadata | None) -> bool:
    """Return True when parts must use ISO/IEC 23001-7 subsample/pattern fragment decryption."""
    if metadata is None or not metadata.default_groups_by_track:
        return False
    protected = [g for g in metadata.default_groups_by_track.values() if g.is_protected]
    if not protected:
        return False
    if not (metadata.schemes & (CBC_SCHEMES | CTR_SCHEMES)):
        return False
    if str(stream_type or "").lower() != "audio":
        return True
    return any(
        g.crypt_byte_block > 0 or g.skip_byte_block > 0 or g.scheme in CTR_SCHEMES
        for g in protected
    )


def _split_init_sections(parts: list[Path], segment_list: list) -> list[tuple[int, list[Path], list]]:
    init_indices = [
        index for index, segment in enumerate(segment_list) if getattr(segment, "index", None) == -1
    ]
    if len(init_indices) <= 1:
        return [(0, parts, segment_list)]
    bounds = [0, *init_indices[1:], len(segment_list)]
    return [
        (start, parts[start:end], segment_list[start:end])
        for start, end in pairwise(bounds)
        if end > start
    ]


def _validate_video_decode(path: Path) -> None:
    """Require ffmpeg to sample-decode decrypted video frames cleanly before publishing."""
    executable = shutil.which("ffmpeg")
    if not executable:
        return
    command = [
        executable,
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-frames:v",
        str(_VIDEO_VALIDATION_MAX_FRAMES),
        "-f",
        "null",
        "-",
    ]
    completed = managed_run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=120,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()[-1200:]
        raise ValueError(
            "Decrypted video failed ffmpeg validation"
            + (f": {detail}" if detail else f" (status {completed.returncode})")
        )


def _sample_ranges(data: bytearray, default_iv_sizes: dict[int, int]):
    """Yield ``(start, end, is_clear_only)`` byte ranges for every fMP4 sample in *data*."""
    mdat_ranges = _top_level_mdat_payload_ranges(data)
    fallback_mdat = _first_mdat_payload_start(mdat_ranges) if mdat_ranges else None
    for box_start, box_size, box_type, box_hdr in _mp4_boxes(data, 0, len(data)):
        if box_type != b"moof":
            continue
        box_end = box_start + box_size
        payload_start = box_start + box_hdr
        moof_mdat = next(
            (start for start, _end in mdat_ranges if start > box_start),
            fallback_mdat,
        )
        for traf_start, traf_size, child_type, traf_hdr in _mp4_boxes(data, payload_start, box_end):
            if child_type != b"traf":
                continue
            traf_payload = traf_start + traf_hdr
            traf_end = traf_start + traf_size
            tfhd = None
            raw_truns: list[tuple[int, int, int]] = []
            for grand_start, grand_size, grand_type, grand_hdr in _mp4_boxes(
                data, traf_payload, traf_end
            ):
                if grand_type == b"tfhd":
                    tfhd = _parse_tfhd(data, grand_start, grand_size, grand_hdr)
                elif grand_type == b"trun":
                    raw_truns.append((grand_start, grand_size, grand_hdr))
            if tfhd is None or not raw_truns:
                continue
            truns = []
            for t_start, t_size, t_hdr in raw_truns:
                parsed_trun = _parse_trun(data, t_start, t_size, t_hdr, tfhd.default_sample_size)
                if parsed_trun is not None:
                    truns.append(parsed_trun)
            if not truns:
                continue
            iv_size = default_iv_sizes.get(tfhd.track_id, 0)
            enc_entries = _parse_senc(data, traf_payload, traf_end, iv_size)
            if not enc_entries:
                enc_entries = _parse_saiz_saio_encryption(
                    data,
                    box_start,
                    traf_payload,
                    traf_end,
                    iv_size,
                )
            base_offset = tfhd.base_data_offset if tfhd.base_data_offset is not None else box_start
            running_offset = base_offset
            sample_idx = 0
            for trun in truns:
                if trun.data_offset is not None:
                    cursor = base_offset + trun.data_offset
                elif tfhd.base_data_offset is None and moof_mdat is not None and sample_idx == 0:
                    cursor = moof_mdat
                else:
                    cursor = running_offset
                for size_opt in trun.sample_sizes:
                    size = size_opt if size_opt is not None else (tfhd.default_sample_size or 0)
                    if size <= 0:
                        sample_idx += 1
                        continue
                    end = cursor + size
                    if cursor < 0 or end > len(data):
                        raise ValueError("fMP4 sample byte range extends past segment boundary")
                    clear_only = False
                    if enc_entries and sample_idx < len(enc_entries):
                        entry = enc_entries[sample_idx]
                        if entry.subsamples and all(enc == 0 for _clr, enc in entry.subsamples):
                            clear_only = True
                    yield cursor, end, clear_only
                    cursor = end
                    sample_idx += 1
                running_offset = cursor


def _write_decrypted_section(
    target_path: Path,
    *,
    start_index: int,
    section_parts: list[Path],
    section_segments: list,
    work_dir: Path,
    stream_type: str,
    decrypter: str,
    material_provider: MaterialProvider,
) -> tuple[int, int, int, int, bool, bool, Path | None]:
    sample_count = 0
    changed_count = 0
    cbcs_part_count = 0
    clear_part_count = 0
    used_cbcs_fragment = False
    has_captions = False
    is_video = str(stream_type or "audio").lower() != "audio"
    init_metadata: CencInitMetadata | None = None
    init_raw: bytes | None = None
    clear_init_bytes: bytes | None = None
    probe_path: Path | None = None
    default_iv_sizes: dict[int, int] = {}
    parsed_keys_cache: dict[bytes, list] = {}
    frag_decrypter = "rust" if use_rust_decrypter(decrypter) else "python"

    with target_path.open("wb") as target:
        for local_index, (part, segment) in enumerate(
            zip(section_parts, section_segments, strict=True)
        ):
            index = start_index + local_index
            if getattr(segment, "index", None) == -1:
                raw = part.read_bytes()
                init_raw = raw
                init_metadata = parse_cenc_init_metadata(raw)
                default_iv_sizes = {
                    track_id: group.iv_size
                    for track_id, group in init_metadata.default_groups_by_track.items()
                }
                if _init_has_caption_track(raw):
                    has_captions = True
                clear_init = work_dir / f"{index:08d}.init.mp4"
                normalize_decrypted_mp4_init(part, clear_init)
                if is_video and probe_path is None:
                    clear_init_bytes = clear_init.read_bytes()
                _copy_file_to_output(clear_init, target)
                continue

            if not getattr(segment, "encrypted", True):
                _copy_file_to_output(part, target)
                clear_part_count += 1
                continue

            key, iv = material_provider(segment)
            if _uses_cbcs_fragment_decrypt(stream_type, init_metadata):
                parsed_keys = parsed_keys_cache.get(key)
                if parsed_keys is None:
                    parsed_keys = parse_keys([key.hex()])
                    parsed_keys_cache[key] = parsed_keys
                decrypted = decrypt_cenc_fragment_bytes(
                    part,
                    keys=parsed_keys,
                    init_metadata=init_metadata,
                    default_constant_iv=iv,
                    decrypter=frag_decrypter,
                )
                if (
                    decrypted is None
                    and init_raw is not None
                    and init_metadata is not None
                    and b"cbcs" in init_metadata.schemes
                ):
                    from .cbcs_media.cbcs import decrypt_fragment as cbcs_decrypt_fragment

                    decrypted = bytearray(cbcs_decrypt_fragment(init_raw, part.read_bytes(), key).segment)
                if decrypted is None:
                    raise ValueError(
                        f"Standard ISO CENC/CBCS decryption failed for fMP4 media part {index}"
                    )
                if (
                    is_video
                    and probe_path is None
                    and clear_part_count == 0
                    and clear_init_bytes is not None
                ):
                    candidate_probe = work_dir / f"validate_probe_{index:08d}.mp4"
                    candidate_probe.write_bytes(clear_init_bytes + bytes(decrypted))
                    probe_path = candidate_probe
                    clear_init_bytes = None
                target.write(decrypted)
                used_cbcs_fragment = True
                cbcs_part_count += 1
                continue

            data = bytearray(part.read_bytes())
            ranges = list(_sample_ranges(data, default_iv_sizes))
            if not ranges:
                raise ValueError(f"fMP4 media part {index} contains no samples")
            for start, end, clear_only in ranges:
                sample_count += 1
                if clear_only:
                    continue
                encrypted = bytes(data[start:end])
                clear = decrypt_whole_blocks_cbc(encrypted, key, iv)
                if len(encrypted) >= 16 and clear != encrypted:
                    changed_count += 1
                data[start:end] = clear
            target.write(data)

    return (
        sample_count,
        changed_count,
        cbcs_part_count,
        clear_part_count,
        used_cbcs_fragment,
        has_captions,
        probe_path,
    )


def decrypt_sample_cbc_fmp4_parts(
    part_paths: Iterable[str | Path],
    segments,
    *,
    material_provider: MaterialProvider,
    output_path: str | Path,
    stream_type: str = "audio",
    decrypter: str = "python",
    event_callback: Callable[[str], None] | None = None,
) -> Path:
    """Decrypt each fMP4 part using per-segment ISO CBCS or whole-block AES-128-CBC."""
    parts = [Path(path) for path in part_paths]
    segment_list = list(segments)
    if not parts:
        raise ValueError("No downloaded fMP4 parts to decrypt")
    if len(parts) != len(segment_list):
        raise ValueError("Downloaded fMP4 parts do not match the HLS playlist")

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix=f"{output.stem}_samplecbc_", dir=str(output.parent)))
    temporary = output.with_name(f"{output.name}.tmp")
    sample_count = 0
    changed_count = 0
    cbcs_part_count = 0
    clear_part_count = 0
    used_cbcs_fragment = False
    has_captions = False
    video_probe_path: Path | None = None
    completed = False
    is_video = str(stream_type or "audio").lower() != "audio"
    sections = _split_init_sections(parts, segment_list)

    try:
        if len(sections) == 1:
            start_index, section_parts, section_segments = sections[0]
            (
                sample_count,
                changed_count,
                cbcs_part_count,
                clear_part_count,
                used_cbcs_fragment,
                has_captions,
                video_probe_path,
            ) = _write_decrypted_section(
                temporary,
                start_index=start_index,
                section_parts=section_parts,
                section_segments=section_segments,
                work_dir=work_dir,
                stream_type=stream_type,
                decrypter=decrypter,
                material_provider=material_provider,
            )
        else:
            section_outputs: list[Path] = []
            for section_index, (start_index, section_parts, section_segments) in enumerate(sections):
                section_path = work_dir / f"section_{section_index:04d}{output.suffix or '.mp4'}"
                (
                    sec_samples,
                    sec_changed,
                    sec_cbcs,
                    sec_clear,
                    sec_used_cbcs,
                    sec_captions,
                    sec_probe_path,
                ) = _write_decrypted_section(
                    section_path,
                    start_index=start_index,
                    section_parts=section_parts,
                    section_segments=section_segments,
                    work_dir=work_dir,
                    stream_type=stream_type,
                    decrypter=decrypter,
                    material_provider=material_provider,
                )
                sample_count += sec_samples
                changed_count += sec_changed
                cbcs_part_count += sec_cbcs
                clear_part_count += sec_clear
                used_cbcs_fragment |= sec_used_cbcs
                has_captions |= sec_captions
                if video_probe_path is None and sec_probe_path is not None:
                    video_probe_path = sec_probe_path
                section_outputs.append(section_path)
            if sample_count > 0 or cbcs_part_count > 0 or clear_part_count > 0:
                restamped = restamp_fragmented_mp4_sequence(
                    section_outputs,
                    start_decode_time=0,
                    normalize_large_composition_offsets=is_video,
                    preserve_subtitles=has_captions,
                    output_dir=work_dir,
                )
                merged = work_dir / f"merged{output.suffix or '.mp4'}"
                concat_media_files(restamped, merged, preserve_subtitles=has_captions)
                merged.replace(temporary)

        if sample_count <= 0 and cbcs_part_count <= 0 and clear_part_count <= 0:
            raise ValueError("Whole-sample AES-CBC did not process any media samples")
        _validate_decryption_output(temporary)
        if used_cbcs_fragment and is_video:
            _validate_video_decode(video_probe_path or temporary)
        temporary.replace(output)
        completed = True
        if used_cbcs_fragment and sample_count == 0:
            _report_decrypt_event(
                event_callback,
                f"engine: standard ISO CBCS ({cbcs_part_count} fragment parts decrypted)",
            )
        elif used_cbcs_fragment:
            _report_decrypt_event(
                event_callback,
                f"engine: standard ISO CBCS + whole-sample AES-128-CBC "
                f"({cbcs_part_count} CBCS parts, {changed_count}/{sample_count} samples)",
            )
        else:
            _report_decrypt_event(
                event_callback,
                f"engine: whole-sample AES-128-CBC ({changed_count}/{sample_count} samples decrypted)",
            )
        return output
    finally:
        if not completed:
            temporary.unlink(missing_ok=True)
        shutil.rmtree(work_dir, ignore_errors=True)


__all__ = ["decrypt_sample_cbc_fmp4_parts", "decrypt_whole_blocks_cbc"]
