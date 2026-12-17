"""HLS MPEG-TS SAMPLE-AES primitives for video and audio access units.

These helpers operate on already-demultiplexed PES payloads.  Video uses the
Annex-B NAL walker; AAC/AC-3/EC-3 frames are decrypted after a clear header.
All paths share the same AES-CBC kernel as FairPlay fMP4 and native ``mode=4``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from .crypto import AES_BLOCK_SIZE, cbc_decrypt_region, expand_cbc_iv

_ADTS_SYNC = 0xFFF
_ADTS_HEADER_SIZE = 7
_ADTS_HEADER_SIZE_CRC = 9
_AC3_SYNC = 0x0B77

_AC3_WORDS_32_48 = (
    64,
    64,
    80,
    80,
    96,
    96,
    112,
    112,
    128,
    128,
    160,
    160,
    192,
    192,
    224,
    224,
    256,
    256,
    320,
    320,
    384,
    384,
    448,
    448,
    512,
    512,
    640,
    640,
    768,
    768,
    896,
    896,
    1024,
    1024,
    1152,
    1152,
    1280,
    1280,
)
_AC3_WORDS_44 = (
    69,
    70,
    87,
    88,
    104,
    105,
    121,
    122,
    139,
    140,
    174,
    175,
    208,
    209,
    243,
    244,
    278,
    279,
    348,
    349,
    417,
    418,
    487,
    488,
    557,
    558,
    696,
    697,
    835,
    836,
    975,
    976,
    1114,
    1115,
    1253,
    1254,
    1393,
    1394,
)


class MpegTsError(ValueError):
    """An MPEG-TS SAMPLE-AES access unit is malformed or unsupported."""


@dataclass(frozen=True)
class AdtsHeader:
    """The fields of an AAC ADTS header needed for frame decryption."""

    profile: int
    sample_rate_index: int
    channel_configuration: int
    frame_length: int
    header_size: int
    protection_absent: bool
    raw_data_blocks: int
    raw: bytes = field(repr=False)


@dataclass(frozen=True)
class _AnnexBSegment:
    code_start: int
    body_start: int
    end: int


def _require_key(content_key: bytes) -> bytes:
    key = bytes(content_key)
    if len(key) != AES_BLOCK_SIZE:
        raise MpegTsError(f"content key must be 16 bytes, got {len(key)}")
    return key


def _decrypt_body(
    content_key: bytes,
    iv: bytes,
    data: bytes,
    *,
    start: int,
    end: int,
    crypt_byte_block: int,
    skip_byte_block: int,
) -> bytes:
    decrypted, _chain = cbc_decrypt_region(
        _require_key(content_key),
        expand_cbc_iv(iv),
        data,
        start=start,
        end=end,
        crypt_byte_block=crypt_byte_block,
        skip_byte_block=skip_byte_block,
    )
    return decrypted


def _video_nal_is_encrypted(first_byte: int, codec: str) -> bool:
    if codec == "h264":
        return (first_byte & 0x1F) in (1, 5)
    if codec == "hevc":
        return 0 <= ((first_byte >> 1) & 0x3F) <= 31
    raise MpegTsError(f"unsupported video codec {codec!r}")


def decrypt_nalu(
    content_key: bytes,
    iv: bytes,
    nal: bytes,
    *,
    codec: str = "h264",
    clear_prefix: int = 32,
    crypt_byte_block: int = 1,
    skip_byte_block: int = 9,
) -> bytes:
    """Decrypt one raw NAL unit using the HLS SAMPLE-AES video pattern.

    Only VCL NAL units are touched.  ``clear_prefix`` counts from the NAL
    header, and incomplete AES blocks at the end remain clear.
    """

    source = bytes(nal)
    if not source:
        return source
    if clear_prefix < 0:
        raise MpegTsError("clear_prefix must be non-negative")
    if len(source) <= clear_prefix or not _video_nal_is_encrypted(source[0], codec):
        return source
    return _decrypt_body(
        content_key,
        iv,
        source,
        start=clear_prefix,
        end=len(source),
        crypt_byte_block=crypt_byte_block,
        skip_byte_block=skip_byte_block,
    )


def _annexb_segments(data: bytes) -> list[_AnnexBSegment]:
    segments: list[_AnnexBSegment] = []
    search = 0
    last_start = -1
    while True:
        position = data.find(b"\x00\x00\x01", search)
        if position < 0:
            break
        code_start = position - 1 if position > 0 and data[position - 1] == 0 else position
        if code_start > last_start:
            segments.append(_AnnexBSegment(code_start=code_start, body_start=position + 3, end=len(data)))
            last_start = code_start
        search = position + 3
    for index in range(len(segments) - 1):
        segments[index] = _AnnexBSegment(
            code_start=segments[index].code_start,
            body_start=segments[index].body_start,
            end=segments[index + 1].code_start,
        )
    return segments


def decrypt_annexb_sample(
    content_key: bytes,
    iv: bytes,
    sample: bytes,
    *,
    codec: str = "h264",
    clear_prefix: int = 32,
    crypt_byte_block: int = 1,
    skip_byte_block: int = 9,
) -> bytes:
    """Decrypt every VCL NAL unit in an Annex-B sample, preserving framing."""

    source = bytes(sample)
    segments = _annexb_segments(source)
    if not segments:
        return source
    out = bytearray(source[: segments[0].code_start])
    for segment in segments:
        out.extend(source[segment.code_start : segment.body_start])
        body = source[segment.body_start : segment.end]
        out.extend(
            decrypt_nalu(
                content_key,
                iv,
                body,
                codec=codec,
                clear_prefix=clear_prefix,
                crypt_byte_block=crypt_byte_block,
                skip_byte_block=skip_byte_block,
            )
        )
    return bytes(out)


def parse_adts_header(frame: bytes) -> AdtsHeader:
    """Parse and validate an AAC ADTS header."""

    raw = bytes(frame)
    if len(raw) < _ADTS_HEADER_SIZE:
        raise MpegTsError("ADTS frame shorter than 7-byte header")
    if (int.from_bytes(raw[:2], "big") >> 4) != _ADTS_SYNC:
        raise MpegTsError("not an ADTS frame")
    if raw[1] & 0x06:
        raise MpegTsError("ADTS layer must be zero")
    protection_absent = bool(raw[1] & 0x01)
    header_size = _ADTS_HEADER_SIZE if protection_absent else _ADTS_HEADER_SIZE_CRC
    if len(raw) < header_size:
        raise MpegTsError("ADTS frame shorter than its CRC header")
    profile = (raw[2] >> 6) & 0x03
    sample_rate_index = (raw[2] >> 2) & 0x0F
    if sample_rate_index == 0x0F:
        raise MpegTsError("ADTS explicit sample rate is not supported")
    channel_configuration = ((raw[2] & 0x01) << 2) | ((raw[3] >> 6) & 0x03)
    frame_length = ((raw[3] & 0x03) << 11) | (raw[4] << 3) | (raw[5] >> 5)
    if frame_length < header_size:
        raise MpegTsError("ADTS frame length is smaller than its header")
    return AdtsHeader(
        profile=profile,
        sample_rate_index=sample_rate_index,
        channel_configuration=channel_configuration,
        frame_length=frame_length,
        header_size=header_size,
        protection_absent=protection_absent,
        raw_data_blocks=raw[6] & 0x03,
        raw=raw[:header_size],
    )


def _decrypt_audio_access_unit(
    content_key: bytes,
    iv: bytes,
    frame: bytes,
    *,
    frame_length: int,
    clear_prefix: int,
    crypt_byte_block: int,
    skip_byte_block: int,
) -> bytes:
    source = bytes(frame)
    if frame_length <= 0 or frame_length > len(source):
        raise MpegTsError(f"audio frame length {frame_length} exceeds supplied data {len(source)}")
    if clear_prefix < 0 or clear_prefix > frame_length:
        raise MpegTsError("audio clear_prefix is outside the frame")
    decrypted = _decrypt_body(
        content_key,
        iv,
        source,
        start=clear_prefix,
        end=frame_length,
        crypt_byte_block=crypt_byte_block,
        skip_byte_block=skip_byte_block,
    )
    if frame_length == len(source):
        return decrypted
    return decrypted + source[frame_length:]


def decrypt_adts_frame(
    content_key: bytes,
    iv: bytes,
    frame: bytes,
    *,
    clear_prefix: int = 16,
    crypt_byte_block: int = 0,
    skip_byte_block: int = 0,
) -> bytes:
    """Decrypt one AAC ADTS frame, leaving the ADTS header clear."""

    header = parse_adts_header(frame)
    if clear_prefix < header.header_size:
        raise MpegTsError("clear_prefix would encrypt the ADTS header")
    return _decrypt_audio_access_unit(
        content_key,
        iv,
        frame,
        frame_length=header.frame_length,
        clear_prefix=clear_prefix,
        crypt_byte_block=crypt_byte_block,
        skip_byte_block=skip_byte_block,
    )


def _eac3_frame_size(frame: bytes) -> int:
    raw = bytes(frame)
    if len(raw) < 4:
        raise MpegTsError("E-AC-3 frame shorter than 4 bytes")
    if int.from_bytes(raw[:2], "big") != _AC3_SYNC:
        raise MpegTsError("not an AC-3/E-AC-3 syncframe")
    stream_type = raw[2] >> 6
    if stream_type == 3:
        raise MpegTsError("reserved E-AC-3 stream type")
    frame_size = (((raw[2] & 0x07) << 8) | raw[3]) + 1
    return frame_size * 2


def _ac3_frame_size(frame: bytes) -> int:
    raw = bytes(frame)
    if len(raw) < 5:
        raise MpegTsError("AC-3 frame shorter than 5 bytes")
    if int.from_bytes(raw[:2], "big") != _AC3_SYNC:
        raise MpegTsError("not an AC-3/E-AC-3 syncframe")
    fscod = raw[4] >> 6
    frmsizecod = raw[4] & 0x3F
    if fscod == 3:
        raise MpegTsError("reserved AC-3 sample rate code")
    if frmsizecod >= len(_AC3_WORDS_32_48):
        raise MpegTsError("reserved AC-3 frame size code")
    words = _AC3_WORDS_44[frmsizecod] if fscod == 1 else _AC3_WORDS_32_48[frmsizecod]
    return words * 2


def decrypt_eac3_frame(
    content_key: bytes,
    iv: bytes,
    frame: bytes,
    *,
    clear_prefix: int = 16,
    crypt_byte_block: int = 0,
    skip_byte_block: int = 0,
    frame_size: int | None = None,
) -> bytes:
    """Decrypt one E-AC-3 syncframe."""

    size = _eac3_frame_size(frame) if frame_size is None else frame_size
    return _decrypt_audio_access_unit(
        content_key,
        iv,
        frame,
        frame_length=size,
        clear_prefix=clear_prefix,
        crypt_byte_block=crypt_byte_block,
        skip_byte_block=skip_byte_block,
    )


def decrypt_ac3_frame(
    content_key: bytes,
    iv: bytes,
    frame: bytes,
    *,
    clear_prefix: int = 16,
    crypt_byte_block: int = 0,
    skip_byte_block: int = 0,
    frame_size: int | None = None,
) -> bytes:
    """Decrypt one AC-3 syncframe."""

    size = _ac3_frame_size(frame) if frame_size is None else frame_size
    return _decrypt_audio_access_unit(
        content_key,
        iv,
        frame,
        frame_length=size,
        clear_prefix=clear_prefix,
        crypt_byte_block=crypt_byte_block,
        skip_byte_block=skip_byte_block,
    )


def _decrypt_stream(
    content_key: bytes,
    iv: bytes,
    data: bytes,
    *,
    frame_size: Callable[[bytes], int],
    decrypt_frame: Callable[..., bytes],
    clear_prefix: int,
) -> bytes:
    source = bytes(data)
    out = bytearray()
    pos = 0
    while pos < len(source):
        size = frame_size(source[pos:])
        if size <= 0 or pos + size > len(source):
            raise MpegTsError("stream ends in a partial access unit")
        out.extend(decrypt_frame(content_key, iv, source[pos : pos + size], clear_prefix=clear_prefix))
        pos += size
    return bytes(out)


def decrypt_adts_stream(
    content_key: bytes,
    iv: bytes,
    data: bytes,
    *,
    clear_prefix: int = 16,
) -> bytes:
    """Decrypt a concatenated AAC ADTS stream."""

    return _decrypt_stream(
        content_key,
        iv,
        data,
        frame_size=lambda frame: parse_adts_header(frame).frame_length,
        decrypt_frame=decrypt_adts_frame,
        clear_prefix=clear_prefix,
    )


def decrypt_ac3_stream(
    content_key: bytes,
    iv: bytes,
    data: bytes,
    *,
    clear_prefix: int = 16,
) -> bytes:
    """Decrypt a concatenated AC-3 stream."""

    return _decrypt_stream(
        content_key,
        iv,
        data,
        frame_size=_ac3_frame_size,
        decrypt_frame=decrypt_ac3_frame,
        clear_prefix=clear_prefix,
    )


def decrypt_eac3_stream(
    content_key: bytes,
    iv: bytes,
    data: bytes,
    *,
    clear_prefix: int = 16,
) -> bytes:
    """Decrypt a concatenated E-AC-3 stream."""

    return _decrypt_stream(
        content_key,
        iv,
        data,
        frame_size=_eac3_frame_size,
        decrypt_frame=decrypt_eac3_frame,
        clear_prefix=clear_prefix,
    )


__all__ = [
    "AdtsHeader",
    "MpegTsError",
    "decrypt_ac3_frame",
    "decrypt_ac3_stream",
    "decrypt_adts_frame",
    "decrypt_adts_stream",
    "decrypt_annexb_sample",
    "decrypt_eac3_frame",
    "decrypt_eac3_stream",
    "decrypt_nalu",
    "parse_adts_header",
]
