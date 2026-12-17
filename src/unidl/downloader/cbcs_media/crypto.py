"""Standard AES-128-CBC pattern primitives shared by ISO ``cbcs`` and HLS ``SAMPLE-AES``."""

from __future__ import annotations

from Crypto.Cipher import AES

AES_BLOCK_SIZE = 16

SAMPLE_MODE_CBC_SKIP_FIRST_BLOCK = 1
SAMPLE_MODE_VIDEO_CBC_PATTERN = 4
SAMPLE_MODE_CBC_WHOLE_BLOCKS = 5

_VIDEO_CLEAR_PREFIX = 32
_VIDEO_CRYPT_BLOCKS = 1
_VIDEO_SKIP_BLOCKS = 9
_MAX_VIDEO_LENGTH_SLACK = 4


class MediaCryptoError(ValueError):
    """Raised when standard AES-CBC / CBCS media decryption inputs are invalid."""


def _require_aes128_key(content_key: bytes) -> bytes:
    key = bytes(content_key)
    if len(key) != 16:
        raise MediaCryptoError("content key must be 16 bytes")
    return key


def _require_iv(iv: bytes) -> bytes:
    value = bytes(iv)
    if len(value) != AES_BLOCK_SIZE:
        raise MediaCryptoError("sample IV must be 16 bytes")
    return value


def expand_cbc_iv(iv: bytes) -> bytes:
    """Expand an 8-byte CENC IV to the 16-byte AES-CBC IV.

    ISO/IEC 23001-7 defines an 8-byte per-sample IV as the first half of the
    CBC IV; the remaining counter half starts at zero.
    """
    value = bytes(iv)
    if len(value) == AES_BLOCK_SIZE:
        return value
    if len(value) == 8:
        return value + b"\x00" * 8
    raise MediaCryptoError("sample IV must be 8 or 16 bytes")


def cbc_decrypt_region(
    content_key: bytes,
    iv: bytes,
    data: bytes,
    *,
    start: int = 0,
    end: int | None = None,
    crypt_byte_block: int = 0,
    skip_byte_block: int = 0,
    require_trailing_byte: bool = False,
) -> tuple[bytes, bytes]:
    """Decrypt complete AES blocks in ``data[start:end]`` and return the chain.

    ``crypt_byte_block == skip_byte_block == 0`` selects full-sample CBC. A
    positive ``crypt_byte_block`` selects a repeating pattern; only complete
    AES blocks are touched and the trailing partial block stays clear.
    """
    key = _require_aes128_key(content_key)
    chain = _require_iv(iv)
    source = bytes(data)
    out = bytearray(source)
    limit = len(source) if end is None else min(int(end), len(source))
    pos = max(0, int(start))
    if pos >= limit:
        return bytes(out), chain

    ecb = AES.new(key, AES.MODE_ECB)
    if crypt_byte_block == 0 and skip_byte_block == 0:
        while pos + AES_BLOCK_SIZE <= limit:
            if require_trailing_byte and pos + AES_BLOCK_SIZE >= limit:
                return bytes(out), chain
            cipher = bytes(out[pos : pos + AES_BLOCK_SIZE])
            plain = bytes(a ^ b for a, b in zip(ecb.decrypt(cipher), chain, strict=True))
            out[pos : pos + AES_BLOCK_SIZE] = plain
            chain = cipher
            pos += AES_BLOCK_SIZE
        return bytes(out), chain

    if crypt_byte_block <= 0 or skip_byte_block < 0:
        raise MediaCryptoError("invalid CBC crypt/skip pattern")

    step = (crypt_byte_block + skip_byte_block) * AES_BLOCK_SIZE
    while pos < limit:
        cycle_start = pos
        for _ in range(crypt_byte_block):
            if pos + AES_BLOCK_SIZE > limit:
                return bytes(out), chain
            if require_trailing_byte and pos + AES_BLOCK_SIZE >= limit:
                return bytes(out), chain
            cipher = bytes(out[pos : pos + AES_BLOCK_SIZE])
            plain = bytes(a ^ b for a, b in zip(ecb.decrypt(cipher), chain, strict=True))
            out[pos : pos + AES_BLOCK_SIZE] = plain
            chain = cipher
            pos += AES_BLOCK_SIZE
        pos = cycle_start + step
    return bytes(out), chain


def cbc_encrypt_region(
    content_key: bytes,
    iv: bytes,
    data: bytes,
    *,
    start: int = 0,
    end: int | None = None,
    crypt_byte_block: int = 0,
    skip_byte_block: int = 0,
    require_trailing_byte: bool = False,
) -> tuple[bytes, bytes]:
    """Inverse of :func:`cbc_decrypt_region`, used to build offline fixtures."""
    key = _require_aes128_key(content_key)
    chain = _require_iv(iv)
    source = bytes(data)
    out = bytearray(source)
    limit = len(source) if end is None else min(int(end), len(source))
    pos = max(0, int(start))
    if pos >= limit:
        return bytes(out), chain

    ecb = AES.new(key, AES.MODE_ECB)
    if crypt_byte_block == 0 and skip_byte_block == 0:
        while pos + AES_BLOCK_SIZE <= limit:
            if require_trailing_byte and pos + AES_BLOCK_SIZE >= limit:
                return bytes(out), chain
            plain = bytes(out[pos : pos + AES_BLOCK_SIZE])
            cipher = ecb.encrypt(bytes(a ^ b for a, b in zip(plain, chain, strict=True)))
            out[pos : pos + AES_BLOCK_SIZE] = cipher
            chain = cipher
            pos += AES_BLOCK_SIZE
        return bytes(out), chain

    if crypt_byte_block <= 0 or skip_byte_block < 0:
        raise MediaCryptoError("invalid CBC crypt/skip pattern")

    step = (crypt_byte_block + skip_byte_block) * AES_BLOCK_SIZE
    while pos < limit:
        cycle_start = pos
        for _ in range(crypt_byte_block):
            if pos + AES_BLOCK_SIZE > limit:
                return bytes(out), chain
            if require_trailing_byte and pos + AES_BLOCK_SIZE >= limit:
                return bytes(out), chain
            plain = bytes(out[pos : pos + AES_BLOCK_SIZE])
            cipher = ecb.encrypt(bytes(a ^ b for a, b in zip(plain, chain, strict=True)))
            out[pos : pos + AES_BLOCK_SIZE] = cipher
            chain = cipher
            pos += AES_BLOCK_SIZE
        pos = cycle_start + step
    return bytes(out), chain


def _video_nal_type(first_byte: int, codec: str) -> int:
    if codec == "h264":
        return first_byte & 0x1F
    if codec == "hevc":
        return (first_byte >> 1) & 0x3F
    raise ValueError(f"unsupported video codec {codec!r}")


def _video_nal_is_encrypted(nal_type: int, codec: str) -> bool:
    if codec == "h264":
        return nal_type in (1, 5)
    if codec == "hevc":
        return 0 <= nal_type <= 31
    return False


def decrypt_sample_mode4(
    content_key: bytes,
    iv: bytes,
    framed_sample: bytes,
    *,
    codec: str = "h264",
    clear_prefix: int = _VIDEO_CLEAR_PREFIX,
    crypt_byte_block: int = _VIDEO_CRYPT_BLOCKS,
    skip_byte_block: int = _VIDEO_SKIP_BLOCKS,
) -> bytes:
    """Decrypt a 4-byte-length-prefixed VCL NAL using standard 1:9 CBC pattern."""
    key = _require_aes128_key(content_key)
    chain_iv = _require_iv(iv)
    sample = bytes(framed_sample)
    if not sample:
        raise MediaCryptoError("encrypted sample must not be empty")
    if len(sample) < 4:
        raise MediaCryptoError("video sample is shorter than its 4-byte NAL length")
    if len(sample) == 4:
        return sample

    declared = int.from_bytes(sample[:4], "big")
    body = sample[4:]
    body_len = len(body)
    if declared > body_len or declared + _MAX_VIDEO_LENGTH_SLACK < body_len:
        raise MediaCryptoError(
            f"video NAL length {declared} is inconsistent with body length {body_len}"
        )
    if declared == 0 or body_len == 0:
        return sample
    if not _video_nal_is_encrypted(_video_nal_type(body[0], codec), codec):
        return sample

    out, _chain = cbc_decrypt_region(
        key,
        chain_iv,
        sample,
        start=4 + clear_prefix,
        end=4 + declared,
        crypt_byte_block=crypt_byte_block,
        skip_byte_block=skip_byte_block,
        require_trailing_byte=True,
    )
    return out
