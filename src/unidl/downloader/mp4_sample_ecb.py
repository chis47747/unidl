"""Generic ISO-BMFF per-sample AES-128-ECB decryption and bounded MP4 meta probing.

Zero service- or vendor-specific keys or derivation rules live here:
- ``extract_mp4_meta_keys`` / ``probe_remote_mp4_meta`` read standard ISO-BMFF
  ``moov -> meta -> keys/ilst`` ASCII string entries via bounded local HTTP Range
  requests so cloud key derivation never sees media bytes.
- ``decrypt_mp4_sample_ecb_file`` decrypts each standard MP4 ``stbl`` sample's
  full 16-byte blocks with standard AES-128-ECB, preserving clear trailing bytes.
"""

from __future__ import annotations

import contextlib
import re
import struct
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from Crypto.Cipher import AES

from .mp4_metadata import walk_boxes

_U32 = struct.Struct(">I")
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)
_PREFIX_BYTES = 256 * 1024
_MAX_MOOV_BYTES = 8 * 1024 * 1024
_MAX_LOCAL_MOOV_BYTES = 32 * 1024 * 1024
_MAX_TOP_BOXES = 128
_MAX_SAMPLES = 2_000_000
_MAX_META_KEYS = 1024
_MAX_META_VALUE_BYTES = 4096
_COPY_CHUNK = 1024 * 1024


class Mp4SampleEcbError(RuntimeError):
    """Raised when an MP4 container cannot be probed or decrypted via MP4-SAMPLE-ECB."""


def _box_payload(data: bytes, box: tuple[int, int, bytes, int]) -> bytes:
    position, size, _kind, header = box
    return data[position + header : position + size]


def _read_table(data: bytes, box: tuple[int, int, bytes, int], width: int) -> list[tuple[int, ...]]:
    payload = _box_payload(data, box)
    if len(payload) < 8 or payload[:4] != b"\0\0\0\0":
        raise Mp4SampleEcbError("Invalid MP4 sample table header")
    count = _U32.unpack_from(payload, 4)[0]
    if count > _MAX_SAMPLES or len(payload) != 8 + count * width:
        raise Mp4SampleEcbError("Invalid MP4 sample table length")
    fmt = ">Q" if width == 8 else ">" + "I" * (width // 4)
    return list(struct.iter_unpack(fmt, payload[8:]))


def mp4_sample_ranges(moov: bytes, total_size: int) -> tuple[tuple[int, int], ...]:
    """Return sorted non-overlapping ``(offset, length)`` sample ranges from ``moov``."""
    ranges: list[tuple[int, int]] = []
    for parent in walk_boxes(moov):
        position, size, kind, header = parent
        if kind != b"stbl":
            continue
        children = {box[2]: box for box in walk_boxes(moov, position + header, position + size)}
        if not all(k in children for k in (b"stsz", b"stsc")) or not (
            {b"stco", b"co64"} & children.keys()
        ):
            raise Mp4SampleEcbError("MP4 sample decryption requires standard stsz/stsc/stco tables")
        sizes_payload = _box_payload(moov, children[b"stsz"])
        if len(sizes_payload) < 12 or sizes_payload[:4] != b"\0\0\0\0":
            raise Mp4SampleEcbError("Invalid MP4 stsz box")
        fixed, count = struct.unpack_from(">II", sizes_payload, 4)
        if not count or count > _MAX_SAMPLES or len(sizes_payload) != 12 + (0 if fixed else count * 4):
            raise Mp4SampleEcbError("Invalid MP4 sample count")
        sample_sizes = (
            [fixed] * count
            if fixed
            else [row[0] for row in struct.iter_unpack(">I", sizes_payload[12:])]
        )
        chunk_box = children.get(b"co64") or children[b"stco"]
        chunks = _read_table(moov, chunk_box, 8 if b"co64" in children else 4)
        mapping = _read_table(moov, children[b"stsc"], 12)
        if (
            not mapping
            or mapping[0][0] != 1
            or any(
                first >= following[0] or not per_chunk or not description
                for (first, per_chunk, description), following in zip(
                    mapping, mapping[1:] + [(len(chunks) + 1, 1, 1)], strict=True
                )
            )
        ):
            raise Mp4SampleEcbError("Invalid MP4 stsc chunk mapping")
        sample_idx = entry_idx = 0
        for chunk_num, (offset,) in enumerate(chunks, 1):
            while entry_idx + 1 < len(mapping) and mapping[entry_idx + 1][0] <= chunk_num:
                entry_idx += 1
            for _ in range(mapping[entry_idx][1]):
                if sample_idx >= count:
                    raise Mp4SampleEcbError("MP4 chunks exceed declared sample count")
                length = sample_sizes[sample_idx]
                if length <= 0 or offset < 0 or offset + length > total_size:
                    raise Mp4SampleEcbError("MP4 sample lies outside file bounds")
                ranges.append((offset, length))
                offset += length
                sample_idx += 1
        if sample_idx != count:
            raise Mp4SampleEcbError("MP4 chunks do not cover every declared sample")
    ranges.sort()
    if not ranges or any(
        a + size > b for (a, size), (b, _) in zip(ranges, ranges[1:], strict=False)
    ):
        raise Mp4SampleEcbError("MP4 container has missing or overlapping samples")
    return tuple(ranges)


def extract_mp4_meta_keys(moov: bytes, wanted_keys: Iterable[str]) -> dict[str, str]:
    """Extract requested ``mdta`` string values from ``moov -> meta -> keys/ilst``."""
    targets = {
        str(name).strip().encode("utf-8"): str(name).strip()
        for name in wanted_keys
        if str(name).strip()
    }
    if not targets:
        return {}
    found: dict[str, str] = {}
    for position, size, kind, header in walk_boxes(moov):
        if kind != b"meta":
            continue
        if position + header + 4 >= position + size:
            continue
        children = list(walk_boxes(moov, position + header + 4, position + size))
        keys_box = next((box for box in children if box[2] == b"keys"), None)
        ilst_box = next((box for box in children if box[2] == b"ilst"), None)
        if keys_box is None or ilst_box is None:
            continue
        payload = _box_payload(moov, keys_box)
        if len(payload) < 8:
            continue
        count = _U32.unpack_from(payload, 4)[0]
        cursor = 8
        wanted_indices: dict[bytes, str] = {}
        for index in range(1, min(count, _MAX_META_KEYS) + 1):
            if cursor + 8 > len(payload):
                break
            length = _U32.unpack_from(payload, cursor)[0]
            if length < 8 or cursor + length > len(payload):
                break
            if payload[cursor + 4 : cursor + 8] == b"mdta":
                key_bytes = payload[cursor + 8 : cursor + length]
                if key_bytes in targets:
                    wanted_indices[index.to_bytes(4, "big")] = targets[key_bytes]
            cursor += length
        if not wanted_indices:
            continue
        start, length, _, head = ilst_box
        for item in walk_boxes(moov, start + head, start + length):
            key_name = wanted_indices.get(item[2])
            if key_name is None:
                continue
            p, n, _, h = item
            for val_box in walk_boxes(moov, p + h, p + n):
                if val_box[2] != b"data":
                    continue
                raw = _box_payload(moov, val_box)
                if raw[:8] == b"\0\0\0\1\0\0\0\0" and 8 < len(raw) <= 8 + _MAX_META_VALUE_BYTES:
                    try:
                        found[key_name] = raw[8:].decode("utf-8")
                    except UnicodeError:
                        continue
    return found


def probe_remote_mp4_meta(
    url: str,
    headers: Mapping[str, str],
    wanted_keys: Iterable[str],
    *,
    proxy: str | None = None,
    timeout: float = 20.0,
    fetcher: Callable[[int, int], tuple[bytes, int]] | None = None,
) -> dict[str, str]:
    """Read only the MP4 box headers + ``moov`` via local HTTP Range and extract ``meta`` keys."""
    clean_keys = [str(k).strip() for k in wanted_keys if str(k).strip()]
    if not clean_keys:
        return {}

    session = None
    total_size = 0
    prefix = b""

    def _http_fetch(start: int, end: int) -> tuple[bytes, int]:
        nonlocal session
        if session is None:
            import requests

            session = requests.Session()
            session.trust_env = not bool(proxy)
            if proxy:
                session.proxies = {"http": proxy, "https": proxy}
        req_headers = {
            **{str(k): str(v) for k, v in headers.items() if str(k).strip()},
            "Range": f"bytes={start}-{end}",
            "Accept-Encoding": "identity",
        }
        import requests

        try:
            with session.get(url, headers=req_headers, timeout=(10, timeout), stream=True) as resp:
                if resp.status_code == 206:
                    m = _CONTENT_RANGE_RE.fullmatch((resp.headers.get("Content-Range") or "").strip())
                    if m is None or int(m[1]) != start:
                        raise Mp4SampleEcbError("MP4 server returned an invalid Content-Range header")
                    last = int(m[2])
                    total = int(m[3]) if m[3].isdigit() else (last + 1)
                    expected = last - start + 1
                    if expected <= 0 or expected > _MAX_MOOV_BYTES:
                        raise Mp4SampleEcbError("MP4 Range response exceeds allowed metadata size")
                    buf = bytearray()
                    for chunk in resp.iter_content(65536):
                        buf.extend(chunk)
                        if len(buf) > expected:
                            raise Mp4SampleEcbError("MP4 Range response exceeded declared length")
                    if len(buf) != expected:
                        raise Mp4SampleEcbError("MP4 Range response was truncated")
                    return bytes(buf), total
                if resp.status_code == 200 and start == 0:
                    limit = min(end - start + 1, _MAX_MOOV_BYTES)
                    buf = bytearray()
                    for chunk in resp.iter_content(65536):
                        buf.extend(chunk[: max(0, limit - len(buf))])
                        if len(buf) >= limit:
                            break
                    cl_raw = resp.headers.get("Content-Length") or ""
                    total = int(cl_raw) if cl_raw.isdigit() else len(buf)
                    return bytes(buf), total
                raise Mp4SampleEcbError(f"MP4 metadata Range probe failed (HTTP {resp.status_code})")
        except requests.RequestException as exc:
            raise Mp4SampleEcbError(f"MP4 metadata Range probe failed: {exc}") from exc

    fetch_fn = fetcher or _http_fetch

    def _read_range(start: int, end: int) -> bytes:
        nonlocal total_size
        if prefix and start < len(prefix) and (
            (total_size and min(end, total_size - 1) < len(prefix)) or end < len(prefix)
        ):
            stop = min(end + 1, total_size) if total_size else (end + 1)
            return prefix[start:stop]
        data, reported_total = fetch_fn(start, end)
        if reported_total > 0:
            total_size = reported_total
        return data

    try:
        prefix, total_size = fetch_fn(0, _PREFIX_BYTES - 1)
        if total_size <= 0:
            total_size = len(prefix)
        position = 0
        for _ in range(_MAX_TOP_BOXES):
            if position >= total_size:
                break
            head = _read_range(position, min(total_size - 1, position + 15))
            if len(head) < 8:
                break
            size, kind = struct.unpack_from(">I4s", head)
            if size == 1:
                if len(head) < 16:
                    break
                size = struct.unpack_from(">Q", head, 8)[0]
            elif size == 0:
                size = total_size - position
            if size < 8 or position + size > total_size:
                break
            if kind == b"moov":
                if size > _MAX_MOOV_BYTES:
                    raise Mp4SampleEcbError("MP4 moov box exceeds maximum metadata size")
                moov = _read_range(position, position + size - 1)
                return extract_mp4_meta_keys(moov, clean_keys)
            position += size
        return {}
    finally:
        if session is not None:
            session.close()


def _locate_local_moov(path: Path) -> tuple[bytes, int]:
    total_size = path.stat().st_size
    if total_size < 8:
        raise Mp4SampleEcbError("MP4 file is too small")
    with path.open("rb") as fh:
        position = 0
        for _ in range(_MAX_TOP_BOXES):
            if position >= total_size:
                break
            fh.seek(position)
            head = fh.read(16)
            if len(head) < 8:
                break
            size, kind = struct.unpack_from(">I4s", head)
            if size == 1:
                if len(head) < 16:
                    break
                size = struct.unpack_from(">Q", head, 8)[0]
            elif size == 0:
                size = total_size - position
            if size < 8 or position + size > total_size:
                raise Mp4SampleEcbError("Invalid MP4 top-level box length")
            if kind == b"moov":
                if size > _MAX_LOCAL_MOOV_BYTES:
                    raise Mp4SampleEcbError("MP4 moov box exceeds supported size")
                fh.seek(position)
                moov = fh.read(size)
                if len(moov) != size:
                    raise Mp4SampleEcbError("Truncated MP4 moov box")
                return moov, total_size
            position += size
    raise Mp4SampleEcbError("MP4 file does not contain a moov box")


def _copy_exact(src, dst, count: int) -> None:
    remaining = count
    while remaining > 0:
        chunk = src.read(min(_COPY_CHUNK, remaining))
        if not chunk:
            raise Mp4SampleEcbError("Unexpected EOF while copying MP4 bytes")
        dst.write(chunk)
        remaining -= len(chunk)


def decrypt_mp4_sample_ecb_file(
    source_path: Path,
    key: bytes,
    output_path: Path | None = None,
) -> Path:
    """Decrypt all MP4 ``stbl`` samples' 16-byte blocks in ``source_path`` with AES-128-ECB."""
    if not isinstance(key, (bytes, bytearray)) or len(key) != 16:
        raise Mp4SampleEcbError("MP4-SAMPLE-ECB requires a 16-byte AES key")
    src_path = Path(source_path)
    dst_path = Path(output_path) if output_path is not None else src_path.with_suffix(f".dec{src_path.suffix}")
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    moov, total_size = _locate_local_moov(src_path)
    ranges = mp4_sample_ranges(moov, total_size)
    cipher = AES.new(bytes(key), AES.MODE_ECB)

    tmp_path = dst_path.with_name(dst_path.name + ".decrypting")
    try:
        with src_path.open("rb") as src, tmp_path.open("wb") as dst:
            cursor = 0
            for offset, length in ranges:
                if offset > cursor:
                    _copy_exact(src, dst, offset - cursor)
                    cursor = offset
                elif offset < cursor:
                    raise Mp4SampleEcbError("Overlapping MP4 sample offsets")
                enc_len = (length // 16) * 16
                tail_len = length - enc_len
                remaining = enc_len
                while remaining > 0:
                    # Always read multiples of 16 bytes for ECB decryption.
                    step = min(_COPY_CHUNK, remaining)
                    step -= step % 16
                    block = src.read(step)
                    if len(block) != step:
                        raise Mp4SampleEcbError("Unexpected EOF while decrypting MP4 sample")
                    dst.write(cipher.decrypt(block))
                    remaining -= step
                if tail_len > 0:
                    tail = src.read(tail_len)
                    if len(tail) != tail_len:
                        raise Mp4SampleEcbError("Unexpected EOF while copying MP4 sample tail")
                    dst.write(tail)
                cursor += length
            if cursor < total_size:
                _copy_exact(src, dst, total_size - cursor)
        tmp_path.replace(dst_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return dst_path
