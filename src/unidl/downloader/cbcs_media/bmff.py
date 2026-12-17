"""ISO BMFF parsing and clear-stream rebuilding for FairPlay fMP4.

The parser understands visual sample entries (78-byte fixed header), audio
sample entries (28-byte version-0 header plus QuickTime version-1/2 extras),
``sinf/frma`` original formats, ``tenc`` patterns, ``senc`` IVs and sub-samples,
and multi-track/multi-``trun`` fragments.  Rebuilding removes protection boxes
and restores the original sample-entry fourcc from ``frma``.
"""

from __future__ import annotations

import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

_CONTAINERS = frozenset(
    {
        b"moov",
        b"trak",
        b"mdia",
        b"minf",
        b"stbl",
        b"mvex",
        b"moof",
        b"traf",
        b"edts",
        b"dinf",
        b"sinf",
        b"schi",
        b"wave",
        b"udta",
        b"mfra",
        b"tref",
        b"meco",
    }
)

_VIDEO_SAMPLE_ENTRY_TYPES = frozenset({b"encv", b"avc1", b"avc3", b"hvc1", b"hev1", b"vp09", b"av01"})
_AUDIO_SAMPLE_ENTRY_TYPES = frozenset(
    {b"enca", b"mp4a", b"alac", b"ac-3", b"ec-3", b"ac-4", b"Opus", b"fLaC", b"lpcm", b"sowt", b"twos"}
)
_SAMPLE_ENTRY_TYPES = _VIDEO_SAMPLE_ENTRY_TYPES | _AUDIO_SAMPLE_ENTRY_TYPES
_ENCRYPTION_META_BOXES = frozenset({b"senc", b"saiz", b"saio"})
_VISUAL_HEADER_SIZE = 78
_AUDIO_BASE_HEADER_SIZE = 28
_TFHD_BASE_DATA_OFFSET = 0x000001
_TFHD_DEFAULT_BASE_IS_MOOF = 0x020000
_TRUN_DATA_OFFSET = 0x000001


@dataclass(frozen=True)
class Box:
    """Parsed ISO BMFF box slice.  ``offset`` is relative to the parsed buffer."""

    typ: bytes
    offset: int
    size: int
    header_size: int
    body: bytes = field(repr=False)
    raw: bytes = field(repr=False)


@dataclass(frozen=True)
class Subsample:
    """A ``senc`` clear/protected byte pair."""

    clear_bytes: int
    protected_bytes: int


@dataclass(frozen=True)
class SencSample:
    """A ``senc`` per-sample IV and optional sub-samples."""

    iv: bytes = field(repr=False)
    subsamples: tuple[Subsample, ...] = ()


@dataclass(frozen=True)
class TencInfo:
    """Parsed ``tenc`` Track Encryption Box metadata."""

    version: int
    flags: int
    crypt_byte_block: int
    skip_byte_block: int
    is_protected: int
    per_sample_iv_size: int
    kid: bytes = field(repr=False)
    constant_iv: bytes = field(repr=False)

    @property
    def pattern(self) -> tuple[int, int]:
        return self.crypt_byte_block, self.skip_byte_block


@dataclass(frozen=True)
class SampleEntry:
    """A ``stsd`` sample entry and its protection metadata."""

    typ: bytes
    header_size: int
    raw: bytes = field(repr=False)
    body: bytes = field(repr=False)
    children: tuple[Box, ...] = ()
    original_format: bytes | None = None
    tenc: TencInfo | None = None

    @property
    def is_encrypted(self) -> bool:
        return self.typ in (b"encv", b"enca") or self.original_format is not None

    @property
    def clear_type(self) -> bytes:
        return self.original_format or self.typ

    @property
    def is_video(self) -> bool:
        return self.clear_type in _VIDEO_SAMPLE_ENTRY_TYPES

    @property
    def is_audio(self) -> bool:
        return self.clear_type in _AUDIO_SAMPLE_ENTRY_TYPES


@dataclass(frozen=True)
class TrackInfo:
    """Track id and sample descriptions from an init segment."""

    track_id: int
    sample_entries: tuple[SampleEntry, ...]
    handler_type: bytes | None = None

    def sample_entry(self, index: int = 1) -> SampleEntry:
        if not 1 <= index <= len(self.sample_entries):
            raise ValueError(f"sample description index {index} outside 1..{len(self.sample_entries)}")
        return self.sample_entries[index - 1]


@dataclass(frozen=True)
class InitSegment:
    """Parsed ``moov`` tracks and optional protection scheme."""

    tracks: tuple[TrackInfo, ...]
    scheme_type: bytes | None = None

    def track(self, track_id: int) -> TrackInfo:
        for track in self.tracks:
            if track.track_id == track_id:
                return track
        raise ValueError(f"track {track_id} not present in init segment")

    def sample_entry(self, track_id: int, index: int = 1) -> SampleEntry:
        return self.track(track_id).sample_entry(index)


@dataclass(frozen=True)
class TrunSample:
    """One sample entry in a ``trun``."""

    size: int
    duration: int
    flags: int
    composition_time_offset: int


@dataclass(frozen=True)
class TrunInfo:
    """A parsed ``trun`` box."""

    box: Box = field(repr=False)
    flags: int
    data_offset: int | None
    samples: tuple[TrunSample, ...]

    @property
    def sample_sizes(self) -> tuple[int, ...]:
        return tuple(sample.size for sample in self.samples)


@dataclass(frozen=True)
class TfhdInfo:
    """A parsed ``tfhd`` box."""

    box: Box = field(repr=False)
    flags: int
    track_id: int
    sample_description_index: int
    base_data_offset: int | None
    default_sample_size: int
    default_sample_duration: int
    default_sample_flags: int

    @property
    def default_base_is_moof(self) -> bool:
        return bool(self.flags & _TFHD_DEFAULT_BASE_IS_MOOF)


@dataclass(frozen=True)
class TrafFragment:
    """Samples and protection metadata for one ``traf``."""

    track_id: int
    sample_description_index: int
    base_decode_time: int
    samples: tuple[bytes, ...] = field(repr=False)
    sample_offsets: tuple[int, ...]
    senc_samples: tuple[SencSample, ...]
    senc_box: Box | None = field(default=None, repr=False)
    truns: tuple[TrunInfo, ...] = ()
    tfhd: TfhdInfo | None = field(default=None, repr=False)
    traf_box: Box | None = field(default=None, repr=False)

    @property
    def sample_sizes(self) -> tuple[int, ...]:
        return tuple(len(sample) for sample in self.samples)


@dataclass(frozen=True)
class Fragment:
    """A ``moof`` + ``mdat`` fragment."""

    moof: Box = field(repr=False)
    mdat: Box = field(repr=False)
    trafs: tuple[TrafFragment, ...]
    sequence_number: int | None = None


def make_box(typ: bytes, body: bytes) -> bytes:
    """Encode a BMFF box, switching to a 64-bit size when required."""

    if len(typ) != 4:
        raise ValueError(f"box type must be 4 bytes, got {typ!r}")
    size = 8 + len(body)
    if size <= 0xFFFFFFFF:
        return struct.pack(">I4s", size, typ) + body
    return struct.pack(">I4sQ", 1, typ, 16 + len(body)) + body


def iter_boxes(data: bytes, start: int = 0, end: int | None = None) -> list[Box]:
    """Iterate contiguous BMFF boxes in ``data[start:end]``."""

    limit = len(data) if end is None else min(end, len(data))
    boxes: list[Box] = []
    pos = max(0, start)
    while pos + 8 <= limit:
        size, typ = struct.unpack_from(">I4s", data, pos)
        header_size = 8
        if size == 1:
            if pos + 16 > limit:
                raise ValueError(f"truncated extended box header at offset {pos}")
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header_size = 16
        elif size == 0:
            size = limit - pos
        if size < header_size or pos + size > limit:
            raise ValueError(f"invalid BMFF box size {size} for {typ!r} at offset {pos}")
        boxes.append(
            Box(
                typ=typ,
                offset=pos,
                size=size,
                header_size=header_size,
                body=data[pos + header_size : pos + size],
                raw=data[pos : pos + size],
            )
        )
        pos += size
    if pos != limit and any(data[pos:limit]):
        raise ValueError(f"{limit - pos} trailing bytes after BMFF boxes at offset {pos}")
    return boxes


def _audio_header_size(body: bytes) -> int:
    if len(body) < 10:
        return _AUDIO_BASE_HEADER_SIZE
    version = struct.unpack_from(">H", body, 8)[0]
    if version == 1:
        return _AUDIO_BASE_HEADER_SIZE + 16
    if version == 2:
        return _AUDIO_BASE_HEADER_SIZE + 36
    return _AUDIO_BASE_HEADER_SIZE


def child_start_offset(box: Box) -> int | None:
    """Return the fixed-header length before a box's child boxes, if any."""

    if box.typ in _CONTAINERS:
        return 0
    if box.typ == b"stsd":
        return 8
    if box.typ == b"meta":
        return 4
    if box.typ in _VIDEO_SAMPLE_ENTRY_TYPES:
        return _VISUAL_HEADER_SIZE
    if box.typ in _AUDIO_SAMPLE_ENTRY_TYPES:
        return _audio_header_size(box.body)
    return None


def _collect_boxes(data: bytes, target: bytes, *, allow_sample_entries: bool = False) -> list[Box]:
    matches: list[Box] = []
    for box in iter_boxes(data):
        if box.typ == target:
            matches.append(box)
        if box.typ in _CONTAINERS:
            matches.extend(_collect_boxes(box.body, target))
        elif box.typ == b"stsd":
            matches.extend(_collect_boxes(box.body[8:], target, allow_sample_entries=True))
        elif allow_sample_entries and box.typ in _SAMPLE_ENTRY_TYPES:
            header_size = child_start_offset(box)
            if header_size is not None and header_size <= len(box.body):
                matches.extend(_collect_boxes(box.body[header_size:], target))
    return matches


def find_all_boxes(data: bytes, target: bytes) -> list[Box]:
    """Recursively collect all boxes matching ``target``."""

    return _collect_boxes(data, target)


def find_box(data: bytes, target: bytes) -> Box:
    """Return the first matching box or raise ``ValueError``."""

    matches = find_all_boxes(data, target)
    if not matches:
        raise ValueError(f"missing required BMFF box {target!r}")
    return matches[0]


def parse_tenc(body: bytes) -> TencInfo:
    """Parse a ``tenc`` box body."""

    if len(body) < 24:
        raise ValueError(f"tenc box too short: {len(body)}")
    version = body[0]
    flags = int.from_bytes(body[1:4], "big")
    crypt_skip = body[5]
    crypt_byte_block = crypt_skip >> 4
    skip_byte_block = crypt_skip & 0x0F
    is_protected = body[6]
    per_sample_iv_size = body[7]
    kid = body[8:24]
    constant_iv = b""
    if is_protected and per_sample_iv_size == 0:
        if len(body) <= 24:
            raise ValueError("tenc indicates constant_iv but has no IV length")
        iv_len = body[24]
        if len(body) < 25 + iv_len:
            raise ValueError("truncated constant_iv in tenc box")
        constant_iv = bytes(body[25 : 25 + iv_len])
    if per_sample_iv_size not in (0, 8, 16):
        raise ValueError(f"unsupported tenc per_sample_iv_size {per_sample_iv_size}")
    return TencInfo(
        version=version,
        flags=flags,
        crypt_byte_block=crypt_byte_block,
        skip_byte_block=skip_byte_block,
        is_protected=is_protected,
        per_sample_iv_size=per_sample_iv_size,
        kid=kid,
        constant_iv=constant_iv,
    )


def parse_sample_entry(entry: Box) -> SampleEntry:
    """Parse a sample entry, including ``sinf/frma`` and ``tenc``."""

    header_size = child_start_offset(entry)
    if header_size is None:
        return SampleEntry(typ=entry.typ, header_size=0, raw=entry.raw, body=entry.body)
    if len(entry.body) < header_size:
        raise ValueError(f"sample entry {entry.typ!r} shorter than its fixed header")
    children = tuple(iter_boxes(entry.body, header_size))
    original_format: bytes | None = None
    tenc: TencInfo | None = None
    for child in children:
        if child.typ != b"sinf":
            continue
        inner = iter_boxes(child.body)
        frma = next((box for box in inner if box.typ == b"frma"), None)
        if frma is not None and len(frma.body) >= 4:
            original_format = bytes(frma.body[:4])
        schi = next((box for box in inner if box.typ == b"schi"), None)
        if schi is not None:
            tenc_box = next((box for box in iter_boxes(schi.body) if box.typ == b"tenc"), None)
            if tenc_box is not None:
                tenc = parse_tenc(tenc_box.body)
    return SampleEntry(
        typ=entry.typ,
        header_size=header_size,
        raw=entry.raw,
        body=entry.body,
        children=children,
        original_format=original_format,
        tenc=tenc,
    )


def parse_stsd_box(stsd: Box) -> tuple[SampleEntry, ...]:
    """Parse all entries in an ``stsd`` box."""

    if len(stsd.body) < 8:
        raise ValueError("stsd box too short")
    entry_count = struct.unpack_from(">I", stsd.body, 4)[0]
    entry_boxes = iter_boxes(stsd.body, 8)
    if len(entry_boxes) < entry_count:
        raise ValueError(f"stsd declares {entry_count} entries but contains {len(entry_boxes)}")
    return tuple(parse_sample_entry(box) for box in entry_boxes[:entry_count])


def _parse_tkhd_track_id(body: bytes) -> int:
    if len(body) < 4:
        raise ValueError("tkhd box too short")
    version = body[0]
    offset = 20 if version == 1 else 12
    if len(body) < offset + 4:
        raise ValueError("tkhd box missing track id")
    return struct.unpack_from(">I", body, offset)[0]


def _direct_child(box: Box, typ: bytes) -> Box | None:
    offset = child_start_offset(box) or 0
    return next((child for child in iter_boxes(box.body, offset) if child.typ == typ), None)


def parse_track(trak: Box) -> TrackInfo:
    """Parse ``tkhd`` and ``stsd`` from a ``trak`` box."""

    tkhd = _direct_child(trak, b"tkhd")
    if tkhd is None:
        raise ValueError("trak missing tkhd")
    track_id = _parse_tkhd_track_id(tkhd.body)
    stsd = find_box(trak.raw, b"stsd")
    entries = parse_stsd_box(stsd)
    hdlr_boxes = find_all_boxes(trak.raw, b"hdlr")
    handler_type = None
    if hdlr_boxes and len(hdlr_boxes[0].body) >= 12:
        handler_type = bytes(hdlr_boxes[0].body[8:12])
    return TrackInfo(track_id=track_id, sample_entries=entries, handler_type=handler_type)


def parse_init(init_bytes: bytes) -> InitSegment:
    """Parse all tracks from an init segment's ``moov``."""

    raw = bytes(init_bytes)
    moov = find_box(raw, b"moov")
    traks = [box for box in iter_boxes(moov.body) if box.typ == b"trak"]
    if not traks:
        raise ValueError("init segment moov contains no trak boxes")
    schm_boxes = find_all_boxes(raw, b"schm")
    scheme_type = None
    if schm_boxes and len(schm_boxes[0].body) >= 8:
        scheme_type = bytes(schm_boxes[0].body[4:8])
    return InitSegment(
        tracks=tuple(parse_track(trak) for trak in traks),
        scheme_type=scheme_type,
    )


def _parse_tfhd(box: Box) -> TfhdInfo:
    body = box.body
    if len(body) < 8:
        raise ValueError(f"tfhd too short: {len(body)}")
    flags = int.from_bytes(body[1:4], "big")
    track_id = struct.unpack_from(">I", body, 4)[0]
    pos = 8
    base_data_offset: int | None = None
    if flags & _TFHD_BASE_DATA_OFFSET:
        if pos + 8 > len(body):
            raise ValueError("truncated tfhd base_data_offset")
        base_data_offset = struct.unpack_from(">Q", body, pos)[0]
        pos += 8
    sample_desc_index = 1
    if flags & 0x000002:
        if pos + 4 > len(body):
            raise ValueError("truncated tfhd sample_description_index")
        sample_desc_index = struct.unpack_from(">I", body, pos)[0]
        pos += 4
    default_sample_duration = 0
    if flags & 0x000008:
        if pos + 4 > len(body):
            raise ValueError("truncated tfhd default_sample_duration")
        default_sample_duration = struct.unpack_from(">I", body, pos)[0]
        pos += 4
    default_sample_size = 0
    if flags & 0x000010:
        if pos + 4 > len(body):
            raise ValueError("truncated tfhd default_sample_size")
        default_sample_size = struct.unpack_from(">I", body, pos)[0]
        pos += 4
    default_sample_flags = 0
    if flags & 0x000020:
        if pos + 4 > len(body):
            raise ValueError("truncated tfhd default_sample_flags")
        default_sample_flags = struct.unpack_from(">I", body, pos)[0]
    return TfhdInfo(
        box=box,
        flags=flags,
        track_id=track_id,
        sample_description_index=sample_desc_index,
        base_data_offset=base_data_offset,
        default_sample_size=default_sample_size,
        default_sample_duration=default_sample_duration,
        default_sample_flags=default_sample_flags,
    )


def _parse_tfdt(body: bytes) -> int:
    if len(body) < 8:
        raise ValueError("tfdt box too short")
    return struct.unpack_from(">Q", body, 4)[0] if body[0] == 1 else struct.unpack_from(">I", body, 4)[0]


def parse_trun(box: Box, *, default_sample_size: int, default_sample_duration: int) -> TrunInfo:
    """Parse a ``trun`` box."""

    body = box.body
    if len(body) < 8:
        raise ValueError(f"trun too short: {len(body)}")
    version = body[0]
    flags = int.from_bytes(body[1:4], "big")
    sample_count = struct.unpack_from(">I", body, 4)[0]
    pos = 8
    data_offset: int | None = None
    if flags & _TRUN_DATA_OFFSET:
        if pos + 4 > len(body):
            raise ValueError("truncated trun data_offset")
        data_offset = struct.unpack_from(">i", body, pos)[0]
        pos += 4
    first_sample_flags = 0
    if flags & 0x000004:
        if pos + 4 > len(body):
            raise ValueError("truncated trun first_sample_flags")
        first_sample_flags = struct.unpack_from(">I", body, pos)[0]
        pos += 4
    samples: list[TrunSample] = []
    for index in range(sample_count):
        duration = default_sample_duration
        if flags & 0x000100:
            if pos + 4 > len(body):
                raise ValueError("truncated trun sample duration")
            duration = struct.unpack_from(">I", body, pos)[0]
            pos += 4
        size = default_sample_size
        if flags & 0x000200:
            if pos + 4 > len(body):
                raise ValueError("truncated trun sample size")
            size = struct.unpack_from(">I", body, pos)[0]
            pos += 4
        sample_flags = first_sample_flags if index == 0 and first_sample_flags else 0
        if flags & 0x000400:
            if pos + 4 > len(body):
                raise ValueError("truncated trun sample flags")
            sample_flags = struct.unpack_from(">I", body, pos)[0]
            pos += 4
        composition_time_offset = 0
        if flags & 0x000800:
            if pos + 4 > len(body):
                raise ValueError("truncated trun composition offset")
            raw_offset = struct.unpack_from(">I", body, pos)[0]
            composition_time_offset = (
                raw_offset - 0x100000000 if version == 1 and raw_offset & 0x80000000 else raw_offset
            )
            pos += 4
        samples.append(
            TrunSample(
                size=size,
                duration=duration,
                flags=sample_flags,
                composition_time_offset=composition_time_offset,
            )
        )
    if pos > len(body):
        raise ValueError("trun sample table exceeds box body")
    return TrunInfo(box=box, flags=flags, data_offset=data_offset, samples=tuple(samples))


def parse_senc(body: bytes, *, iv_size: int, sample_count: int | None = None) -> tuple[SencSample, ...]:
    """Parse a ``senc`` box body."""

    if len(body) < 8:
        raise ValueError(f"senc too short: {len(body)}")
    flags = int.from_bytes(body[1:4], "big")
    declared_count = struct.unpack_from(">I", body, 4)[0]
    count = declared_count if sample_count is None else sample_count
    if count != declared_count:
        raise ValueError(f"senc sample count {declared_count} != trun sample count {count}")
    has_subsamples = bool(flags & 0x000002)
    pos = 8
    entries: list[SencSample] = []
    for _ in range(count):
        if pos + iv_size > len(body):
            raise ValueError("truncated IV in senc box")
        iv = bytes(body[pos : pos + iv_size])
        pos += iv_size
        subsamples: list[Subsample] = []
        if has_subsamples:
            if pos + 2 > len(body):
                raise ValueError("truncated senc sub-sample count")
            sub_count = struct.unpack_from(">H", body, pos)[0]
            pos += 2
            for _ in range(sub_count):
                if pos + 6 > len(body):
                    raise ValueError("truncated senc sub-sample entry")
                clear_bytes, protected_bytes = struct.unpack_from(">HI", body, pos)
                pos += 6
                subsamples.append(Subsample(clear_bytes=clear_bytes, protected_bytes=protected_bytes))
        entries.append(SencSample(iv=iv, subsamples=tuple(subsamples)))
    if pos != len(body):
        raise ValueError(f"senc parsed to {pos} bytes, expected {len(body)}")
    return tuple(entries)


def _is_empty_senc_box(body: bytes) -> bool:
    """Return True for a header-only ``senc`` box declaring zero samples and no sub-samples."""

    return (
        len(body) == 8
        and (int.from_bytes(body[1:4], "big") & 0x000002) == 0
        and struct.unpack_from(">I", body, 4)[0] == 0
    )


def parse_traf(traf: Box, *, moof_offset: int, mdat_payload_offset: int) -> TrafFragment:
    """Parse a ``traf``'s ``tfhd``/``tfdt``/``trun`` metadata."""

    tfhd_box = _direct_child(traf, b"tfhd")
    if tfhd_box is None:
        raise ValueError("traf missing tfhd")
    tfhd = _parse_tfhd(tfhd_box)
    trun_boxes = [box for box in iter_boxes(traf.body) if box.typ == b"trun"]
    if not trun_boxes:
        raise ValueError("traf missing trun")
    truns = tuple(
        parse_trun(
            box,
            default_sample_size=tfhd.default_sample_size,
            default_sample_duration=tfhd.default_sample_duration,
        )
        for box in trun_boxes
    )
    tfdt = _direct_child(traf, b"tfdt")
    base_decode_time = _parse_tfdt(tfdt.body) if tfdt is not None else 0
    senc_boxes = [box for box in iter_boxes(traf.body) if box.typ == b"senc"]
    if len(senc_boxes) > 1:
        raise ValueError("multiple senc boxes in one traf are not supported")
    senc_box = senc_boxes[0] if senc_boxes else None
    sample_count = sum(len(trun.samples) for trun in truns)
    if senc_box is not None:
        declared = struct.unpack_from(">I", senc_box.body, 4)[0] if len(senc_box.body) >= 8 else -1
        # Defer header-only zero-sample senc boxes to attach_senc, where tenc constant_iv is known.
        if declared != sample_count and not _is_empty_senc_box(senc_box.body):
            raise ValueError(f"senc sample count {declared} != trun sample count {sample_count}")

    base = tfhd.base_data_offset if tfhd.base_data_offset is not None else moof_offset
    cursor: int | None = None
    sample_offsets: list[int] = []
    for trun in truns:
        if trun.data_offset is not None:
            run_start = base + trun.data_offset
        elif cursor is not None:
            run_start = cursor
        else:
            run_start = mdat_payload_offset
        pos = run_start
        for sample in trun.samples:
            sample_offsets.append(pos)
            pos += sample.size
        cursor = pos
    if sample_offsets and min(sample_offsets) < mdat_payload_offset:
        raise ValueError("fragment sample offsets precede mdat payload")
    return TrafFragment(
        track_id=tfhd.track_id,
        sample_description_index=tfhd.sample_description_index,
        base_decode_time=base_decode_time,
        samples=(),
        sample_offsets=tuple(sample_offsets),
        senc_samples=(),
        senc_box=senc_box,
        truns=truns,
        tfhd=tfhd,
        traf_box=traf,
    )


def _match_fragment_mdat(
    moof: Box,
    moof_index: int,
    moofs: list[Box],
    mdats: list[Box],
) -> Box:
    """Resolve the ``mdat`` box holding payloads referenced by ``moof``."""

    for traf_box in iter_boxes(moof.body):
        if traf_box.typ != b"traf":
            continue
        tfhd_box = _direct_child(traf_box, b"tfhd")
        if tfhd_box is None:
            continue
        tfhd = _parse_tfhd(tfhd_box)
        base = tfhd.base_data_offset if tfhd.base_data_offset is not None else moof.offset
        for child in iter_boxes(traf_box.body):
            if child.typ != b"trun":
                continue
            trun = parse_trun(
                child,
                default_sample_size=tfhd.default_sample_size,
                default_sample_duration=tfhd.default_sample_duration,
            )
            if trun.data_offset is None:
                continue
            sample_start = base + trun.data_offset
            has_samples = any(size > 0 for size in trun.sample_sizes)
            for mdat in mdats:
                payload_start = mdat.offset + mdat.header_size
                payload_end = mdat.offset + mdat.size
                if payload_start <= sample_start and (
                    sample_start < payload_end if has_samples else sample_start <= payload_end
                ):
                    return mdat
    if len(moofs) == len(mdats) and mdats[moof_index].offset > moof.offset:
        return mdats[moof_index]
    return next((mdat for mdat in mdats if mdat.offset > moof.offset), mdats[0])


def _parse_one_fragment(raw: bytes, moof: Box, mdat: Box) -> Fragment:
    mfhd = _direct_child(moof, b"mfhd")
    sequence_number = struct.unpack_from(">I", mfhd.body, 4)[0] if mfhd is not None and len(mfhd.body) >= 8 else None
    mdat_payload_offset = mdat.offset + mdat.header_size
    mdat_end = mdat.offset + mdat.size
    trafs: list[TrafFragment] = []
    for traf_box in (box for box in iter_boxes(moof.body) if box.typ == b"traf"):
        traf = parse_traf(traf_box, moof_offset=moof.offset, mdat_payload_offset=mdat_payload_offset)
        samples: list[bytes] = []
        sizes = (size for trun in traf.truns for size in trun.sample_sizes)
        for offset, size in zip(traf.sample_offsets, sizes, strict=True):
            end = offset + size
            if offset < mdat_payload_offset or end > mdat_end:
                raise ValueError("fragment sample exceeds mdat payload bounds")
            samples.append(raw[offset:end])
        trafs.append(replace(traf, samples=tuple(samples)))
    return Fragment(moof=moof, mdat=mdat, trafs=tuple(trafs), sequence_number=sequence_number)


def parse_fragments(segment_bytes: bytes) -> tuple[Fragment, ...]:
    """Parse every ``moof`` + ``mdat`` fragment pair in ``segment_bytes``."""

    raw = bytes(segment_bytes)
    top_level = iter_boxes(raw)
    moofs = [box for box in top_level if box.typ == b"moof"]
    mdats = [box for box in top_level if box.typ == b"mdat"]
    if not moofs:
        raise ValueError("segment missing moof box")
    if not mdats:
        raise ValueError("segment missing mdat box")
    return tuple(
        _parse_one_fragment(raw, moof, _match_fragment_mdat(moof, index, moofs, mdats))
        for index, moof in enumerate(moofs)
    )


def parse_fragment(segment_bytes: bytes) -> Fragment:
    """Parse the first ``moof``/``traf``/``trun``/``senc`` and slice ``mdat`` samples."""

    return parse_fragments(segment_bytes)[0]


def attach_senc(
    fragment: Fragment,
    init: InitSegment,
    *,
    iv_size_override: int | None = None,
) -> Fragment:
    """Attach parsed ``senc`` entries using each track's ``tenc`` IV size."""

    updated: list[TrafFragment] = []
    for traf in fragment.trafs:
        entry = init.sample_entry(traf.track_id, traf.sample_description_index)
        tenc = entry.tenc
        iv_size = iv_size_override if iv_size_override is not None else (tenc.per_sample_iv_size if tenc else 0)
        if traf.senc_box is not None:
            if (
                _is_empty_senc_box(traf.senc_box.body)
                and iv_size == 0
                and tenc is not None
                and tenc.is_protected
                and bool(tenc.constant_iv)
            ):
                senc_samples = ()
            else:
                senc_samples = parse_senc(
                    traf.senc_box.body,
                    iv_size=iv_size,
                    sample_count=len(traf.samples),
                )
        else:
            senc_samples = ()
        updated.append(replace(traf, senc_samples=senc_samples))
    return replace(fragment, trafs=tuple(updated))


def _strip_sinf(children: tuple[Box, ...]) -> bytes:
    return b"".join(child.raw for child in children if child.typ != b"sinf")


def _rebuild_sample_entry(entry: Box) -> bytes:
    header_size = child_start_offset(entry)
    if header_size is None or header_size > len(entry.body):
        return entry.raw
    children = iter_boxes(entry.body, header_size)
    if not any(child.typ == b"sinf" for child in children):
        return entry.raw
    sinf = next(child for child in children if child.typ == b"sinf")
    frma = next((box for box in iter_boxes(sinf.body) if box.typ == b"frma"), None)
    if frma is not None and len(frma.body) >= 4:
        original_format = bytes(frma.body[:4])
    elif entry.typ == b"encv":
        original_format = b"avc1"
    elif entry.typ == b"enca":
        original_format = b"mp4a"
    else:
        original_format = entry.typ
    kept = _strip_sinf(children)
    return make_box(original_format, entry.body[:header_size] + kept)


def rebuild_clear_init(init_bytes: bytes) -> bytes:
    """Restore clear sample-entry fourccs and remove all ``sinf`` boxes."""

    def rebuild(data: bytes) -> bytes:
        out = bytearray()
        for box in iter_boxes(data):
            if box.typ == b"stsd":
                if len(box.body) < 8:
                    raise ValueError("stsd box too short")
                entries = iter_boxes(box.body, 8)
                rebuilt = b"".join(_rebuild_sample_entry(entry) for entry in entries)
                out.extend(make_box(b"stsd", box.body[:8] + rebuilt))
            elif box.typ in _CONTAINERS:
                out.extend(make_box(box.typ, rebuild(box.body)))
            else:
                out.extend(box.raw)
        return bytes(out)

    return rebuild(bytes(init_bytes))


def _rebuild_tfhd(body: bytes) -> bytes:
    if len(body) < 8:
        raise ValueError("tfhd body too short")
    version = body[0]
    flags = int.from_bytes(body[1:4], "big")
    track_id = body[4:8]
    pos = 8
    extras = bytearray()
    if flags & _TFHD_BASE_DATA_OFFSET:
        pos += 8
    if flags & 0x000002:
        extras.extend(body[pos : pos + 4])
        pos += 4
    if flags & 0x000008:
        extras.extend(body[pos : pos + 4])
        pos += 4
    if flags & 0x000010:
        extras.extend(body[pos : pos + 4])
        pos += 4
    if flags & 0x000020:
        extras.extend(body[pos : pos + 4])
        pos += 4
    new_flags = (flags & ~_TFHD_BASE_DATA_OFFSET) | _TFHD_DEFAULT_BASE_IS_MOOF
    return bytes([version]) + new_flags.to_bytes(3, "big") + track_id + bytes(extras)


def _rebuild_trun(body: bytes, data_offset: int, sample_sizes: Sequence[int] | None = None) -> bytes:
    if len(body) < 8:
        raise ValueError("trun body too short")
    version = body[0]
    flags = int.from_bytes(body[1:4], "big")
    encoded = struct.pack(">i", data_offset)
    if sample_sizes is not None:
        count = struct.unpack_from(">I", body, 4)[0]
        if len(sample_sizes) != count:
            raise ValueError("replacement sample count does not match trun")
        pos = 8 + (4 if flags & _TRUN_DATA_OFFSET else 0)
        extras = bytearray()
        if flags & 0x000004:
            extras.extend(body[pos : pos + 4])
            pos += 4
        for size in sample_sizes:
            if flags & 0x000100:
                extras.extend(body[pos : pos + 4])
                pos += 4
            extras.extend(struct.pack(">I", size))
            if flags & 0x000200:
                pos += 4
            for flag in (0x000400, 0x000800):
                if flags & flag:
                    extras.extend(body[pos : pos + 4])
                    pos += 4
        if pos != len(body):
            raise ValueError("replacement trun layout does not match source")
        new_flags = flags | _TRUN_DATA_OFFSET | 0x000200
        return bytes([version]) + new_flags.to_bytes(3, "big") + body[4:8] + encoded + extras
    if flags & _TRUN_DATA_OFFSET:
        return bytes([version]) + flags.to_bytes(3, "big") + body[4:8] + encoded + body[12:]
    new_flags = flags | _TRUN_DATA_OFFSET
    return bytes([version]) + new_flags.to_bytes(3, "big") + body[4:8] + encoded + body[8:]


def rebuild_clear_segment(
    fragment: Fragment,
    decrypted_by_traf: Sequence[Sequence[bytes]],
    *,
    allow_size_changes: bool = False,
) -> bytes:
    """Rebuild a clear ``moof`` + ``mdat`` from decrypted traf samples."""

    if len(decrypted_by_traf) != len(fragment.trafs):
        raise ValueError("decrypted traf count does not match fragment")
    for traf, decrypted in zip(fragment.trafs, decrypted_by_traf, strict=True):
        expected = [size for trun in traf.truns for size in trun.sample_sizes]
        if len(decrypted) != len(expected):
            raise ValueError("decrypted sample count does not match fragment trun")
        if not allow_size_changes and [len(sample) for sample in decrypted] != expected:
            raise ValueError("decrypted sample sizes do not match fragment trun")

    def build_moof(offsets: Mapping[int, tuple[int, ...]]) -> bytes:
        traf_parts: list[bytes] = []
        for traf_index, traf in enumerate(fragment.trafs):
            assert traf.traf_box is not None
            children: list[bytes] = []
            trun_index = 0
            sample_index = 0
            for child in iter_boxes(traf.traf_box.body):
                if child.typ in _ENCRYPTION_META_BOXES:
                    continue
                if child.typ == b"tfhd":
                    children.append(make_box(b"tfhd", _rebuild_tfhd(child.body)))
                elif child.typ == b"trun":
                    offset = offsets[traf_index][trun_index]
                    count = len(traf.truns[trun_index].samples)
                    sizes = [len(s) for s in decrypted_by_traf[traf_index][sample_index : sample_index + count]]
                    children.append(
                        make_box(b"trun", _rebuild_trun(child.body, offset, sizes if allow_size_changes else None))
                    )
                    sample_index += count
                    trun_index += 1
                else:
                    children.append(child.raw)
            traf_parts.append(make_box(b"traf", b"".join(children)))
        moof_children: list[bytes] = []
        replacement = 0
        for child in iter_boxes(fragment.moof.body):
            if child.typ == b"traf":
                if replacement >= len(traf_parts):
                    raise ValueError("moof contains more traf boxes than were parsed")
                moof_children.append(traf_parts[replacement])
                replacement += 1
            else:
                moof_children.append(child.raw)
        if replacement != len(traf_parts):
            raise ValueError("moof traf count changed during rebuilding")
        return make_box(b"moof", b"".join(moof_children))

    placeholder = build_moof({index: tuple(0 for trun in traf.truns) for index, traf in enumerate(fragment.trafs)})
    payload_start = len(placeholder) + len(make_box(b"mdat", b""))
    offsets: dict[int, tuple[int, ...]] = {}
    cursor = payload_start
    for traf_index, traf in enumerate(fragment.trafs):
        traf_offsets: list[int] = []
        sample_index = 0
        for trun in traf.truns:
            traf_offsets.append(cursor)
            count = len(trun.samples)
            cursor += sum(len(sample) for sample in decrypted_by_traf[traf_index][sample_index : sample_index + count])
            sample_index += count
        offsets[traf_index] = tuple(traf_offsets)

    clear_moof = build_moof(offsets)
    if len(clear_moof) != len(placeholder):
        raise ValueError("clear moof size changed while assigning data offsets")
    payload = b"".join(bytes(sample) for samples in decrypted_by_traf for sample in samples)
    return clear_moof + make_box(b"mdat", payload)


__all__ = [
    "Box",
    "Fragment",
    "InitSegment",
    "SampleEntry",
    "SencSample",
    "Subsample",
    "TencInfo",
    "TfhdInfo",
    "TrackInfo",
    "TrafFragment",
    "TrunInfo",
    "TrunSample",
    "attach_senc",
    "child_start_offset",
    "find_all_boxes",
    "find_box",
    "iter_boxes",
    "make_box",
    "parse_fragment",
    "parse_fragments",
    "parse_init",
    "parse_senc",
    "parse_tenc",
    "rebuild_clear_init",
    "rebuild_clear_segment",
]
