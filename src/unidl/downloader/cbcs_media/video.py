"""Annex-B video helpers for CBC pattern decryption.

The native walker only recognises 3-byte ``00 00 01`` start codes.  It keeps
any bytes before the first start code, drops a trailing zero immediately before
the next start code, and handles only NAL lengths of at least 48 bytes.  For
H.264 NAL types 1 and 5 it removes emulation-prevention bytes, prepends a
4-byte length, calls ``mode=4``, and emits the decrypted body without putting
the prevention bytes back.
"""

from __future__ import annotations

from dataclasses import dataclass

from .crypto import (
    _video_nal_is_encrypted,
    _video_nal_type,
    decrypt_sample_mode4,
)

_START_CODE = b"\x00\x00\x01"
_MIN_NAL_LENGTH = 48


class AnnexBError(ValueError):
    """The sample does not contain an Annex-B start code."""


def strip_epb(data: bytes) -> bytes:
    """Remove H.264 emulation-prevention bytes exactly like the native helper."""

    out = bytearray()
    zeros = 0
    index = 0
    length = len(data)
    while index < length:
        value = data[index]
        if zeros == 2 and value == 0x03 and index + 1 < length and data[index + 1] <= 0x03:
            zeros = 0
            index += 1
            continue
        out.append(value)
        zeros = zeros + 1 if value == 0 else 0
        index += 1
    return bytes(out)


def restore_epb(data: bytes) -> bytes:
    """Insert H.264 emulation-prevention bytes after ``00 00`` before ``00..03``."""

    out = bytearray()
    zeros = 0
    for value in data:
        if zeros >= 2 and value <= 0x03:
            out.append(0x03)
            zeros = 0
        out.append(value)
        zeros = zeros + 1 if value == 0 else 0
    return bytes(out)


@dataclass(frozen=True)
class AnnexBNal:
    """A NAL unit slice inside an Annex-B sample."""

    start: int
    end: int
    nal: bytes


def find_annexb_start_codes(sample: bytes) -> list[int]:
    """Return offsets of every 3-byte Annex-B start code."""

    starts: list[int] = []
    pos = sample.find(_START_CODE)
    while pos >= 0:
        starts.append(pos)
        pos = sample.find(_START_CODE, pos + len(_START_CODE))
    return starts


def iter_annexb_nals(sample: bytes) -> list[AnnexBNal]:
    """Split an Annex-B sample using the same trailing-zero rule as native."""

    starts = find_annexb_start_codes(sample)
    if not starts:
        raise AnnexBError("no Annex-B NAL units found")
    nals: list[AnnexBNal] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(sample)
        if index + 1 < len(starts) and end > start and sample[end - 1] == 0:
            end -= 1
        nals.append(AnnexBNal(start=start, end=end, nal=sample[start:end]))
    return nals


def decrypt_video_sample_mode4(
    content_key: bytes,
    iv: bytes,
    sample: bytes,
    *,
    codec: str = "h264",
    clear_prefix: int = 32,
    crypt_byte_block: int = 1,
    skip_byte_block: int = 9,
) -> bytes:
    """Decrypt an Annex-B sample using the native ``mode=4`` NAL policy.

    The H.264 path applies the pattern to slice NAL units; the HEVC path
    applies the same CBC pattern to HEVC VCL NAL units.
    """

    source = bytes(sample)
    starts = find_annexb_start_codes(source)
    if not starts:
        raise AnnexBError("no Annex-B NAL units found")

    out = bytearray()
    if starts[0] > 0:
        out.extend(source[: starts[0]])

    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(source)
        if index + 1 < len(starts) and end > start and source[end - 1] == 0:
            end -= 1
        nal = source[start:end]
        nal_type = _video_nal_type(nal[3], codec) if len(nal) > 3 else 0
        if _video_nal_is_encrypted(nal_type, codec) and len(nal) >= _MIN_NAL_LENGTH:
            body = strip_epb(nal[3:])
            framed = len(body).to_bytes(4, "big") + body
            decrypted = decrypt_sample_mode4(
                content_key,
                iv,
                framed,
                codec=codec,
                clear_prefix=clear_prefix,
                crypt_byte_block=crypt_byte_block,
                skip_byte_block=skip_byte_block,
            )
            out.extend(_START_CODE)
            out.extend(decrypted[4:])
        else:
            out.extend(nal)
        if index + 1 < len(starts) and end < starts[index + 1]:
            out.extend(source[end : starts[index + 1]])
    return bytes(out)


def iter_length_prefixed_nals(sample: bytes, *, length_size: int = 4) -> list[bytes]:
    """Split an AVCC/HVCC-style length-prefixed sample into NAL units."""

    if length_size not in (1, 2, 4):
        raise ValueError("length_size must be 1, 2 or 4")
    nals: list[bytes] = []
    pos = 0
    while pos < len(sample):
        if pos + length_size > len(sample):
            raise ValueError("truncated length-prefixed NAL size")
        size = int.from_bytes(sample[pos : pos + length_size], "big")
        pos += length_size
        if pos + size > len(sample):
            raise ValueError("length-prefixed NAL exceeds sample")
        nals.append(sample[pos : pos + size])
        pos += size
    return nals


def decrypt_length_prefixed_video_sample(
    content_key: bytes,
    iv: bytes,
    sample: bytes,
    *,
    codec: str = "h264",
    length_size: int = 4,
    clear_prefix: int = 32,
    crypt_byte_block: int = 1,
    skip_byte_block: int = 9,
) -> bytes:
    """Decrypt each length-prefixed NAL with the native-style clear/pattern policy."""

    out = bytearray()
    for nal in iter_length_prefixed_nals(sample, length_size=length_size):
        nal_type = _video_nal_type(nal[0], codec) if nal else -1
        if len(nal) >= _MIN_NAL_LENGTH and _video_nal_is_encrypted(nal_type, codec):
            body = strip_epb(nal)
            framed = len(body).to_bytes(4, "big") + body
            decrypted = decrypt_sample_mode4(
                content_key,
                iv,
                framed,
                codec=codec,
                clear_prefix=clear_prefix,
                crypt_byte_block=crypt_byte_block,
                skip_byte_block=skip_byte_block,
            )
            clear = decrypted[4:]
        else:
            clear = nal
        out.extend(len(clear).to_bytes(length_size, "big"))
        out.extend(clear)
    return bytes(out)
