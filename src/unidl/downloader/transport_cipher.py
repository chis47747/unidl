"""Generic standard stream-level transport decryption (e.g. full-file AES-128-CTR)."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

from Crypto.Cipher import AES

AES_CTR_CIPHER = "aes-ctr"
SUPPORTED_TRANSPORT_CIPHERS = (AES_CTR_CIPHER,)


class TransportCipherError(ValueError):
    """Stream transport cipher metadata or payload is invalid."""


def transport_cipher_context(stream: Any) -> dict[str, Any] | None:
    """Read a validated ``transport_cipher`` descriptor from ``stream.extra['raw']``."""
    extra = getattr(stream, "extra", None)
    raw = extra.get("raw") if isinstance(extra, dict) else None
    if not isinstance(raw, dict) or "transport_cipher" not in raw:
        return None
    value = raw["transport_cipher"]
    if not isinstance(value, dict):
        raise TransportCipherError("Invalid transport cipher descriptor")
    # The manifest describes the source, never the state of a particular output.
    return {
        "cipher": _validate_cipher(value.get("cipher")),
        "key": _hex_bytes(value.get("key"), label="key", expected_len=16).hex(),
        "iv": _hex_bytes(value.get("iv"), label="IV", expected_len=16).hex(),
        "codec": str(value.get("codec") or getattr(stream, "extension", "") or "").strip().casefold(),
    }


def transport_fingerprint(stream: Any) -> str:
    """Versioned resume scope. No raw transport parameters in checkpoint files."""
    context = transport_cipher_context(stream)
    if context is None:
        return ""
    payload = json.dumps(context, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(b"transport-assembled-v1\0" + payload).hexdigest()


def decrypt_transport_cipher_bytes(
    data: bytes,
    key_hex: str,
    iv_hex: str,
    *,
    cipher: str = AES_CTR_CIPHER,
) -> bytes:
    """Decrypt a full buffer from byte zero using a standard transport cipher."""
    algo = _validate_cipher(cipher)
    key = _hex_bytes(key_hex, label="key", expected_len=16)
    iv = _hex_bytes(iv_hex, label="IV", expected_len=16)
    if algo == AES_CTR_CIPHER:
        return AES.new(key, AES.MODE_CTR, nonce=b"", initial_value=int.from_bytes(iv, "big")).decrypt(data)
    raise TransportCipherError(f"Unsupported transport cipher: {cipher}")


def decrypt_transport_cipher_file(
    path: str | Path,
    key_hex: str,
    iv_hex: str,
    *,
    cipher: str = AES_CTR_CIPHER,
    codec: str = "",
) -> Path:
    """Atomically decrypt one assembled media file in place."""
    source = Path(path)
    _validate_cipher(cipher)
    key = _hex_bytes(key_hex, label="key", expected_len=16)
    iv = _hex_bytes(iv_hex, label="IV", expected_len=16)
    if not source.is_file():
        raise TransportCipherError(f"Transport-encrypted media file does not exist: {source}")
    stat = source.stat()
    if stat.st_size == 0:
        raise TransportCipherError("Transport-encrypted media file is empty")
    if _looks_like_json_error(source):
        raise TransportCipherError(
            "Media CDN returned a JSON error instead of encrypted media; the URL may have expired"
        )
    if _looks_like_clear_media(source, codec or source.suffix):
        return source

    temporary = None
    stream_cipher = AES.new(key, AES.MODE_CTR, nonce=b"", initial_value=int.from_bytes(iv, "big"))
    try:
        with source.open("rb") as input_file, tempfile.NamedTemporaryFile(
            dir=source.parent, suffix=source.suffix, delete=False,
        ) as output_file:
            temporary = Path(output_file.name)
            while True:
                chunk = input_file.read(1024 * 1024)
                if not chunk:
                    break
                output_file.write(stream_cipher.decrypt(chunk))
            output_file.flush()
        if not _looks_like_clear_media(temporary, codec or source.suffix):
            raise TransportCipherError("Transport output is not recognizable media; source retained")
        temporary.replace(source)
    except (OSError, ValueError) as exc:
        if isinstance(exc, TransportCipherError):
            raise
        raise TransportCipherError(f"Stream transport decryption failed: {exc}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return source


def _validate_cipher(cipher: str) -> str:
    algo = str(cipher or "").strip().casefold()
    if algo not in SUPPORTED_TRANSPORT_CIPHERS:
        raise TransportCipherError(f"Unsupported transport cipher: {cipher}")
    return algo


def _hex_bytes(value: str, *, label: str, expected_len: int) -> bytes:
    text = str(value or "").strip()
    if len(text) != expected_len * 2:
        raise TransportCipherError(f"Transport cipher {label} must be {expected_len * 2} hex characters")
    try:
        raw = bytes.fromhex(text)
    except ValueError as exc:
        raise TransportCipherError(f"Transport cipher {label} is not valid hex") from exc
    if len(raw) != expected_len:
        raise TransportCipherError(f"Transport cipher {label} must decode to {expected_len} bytes")
    return raw


def _looks_like_json_error(path: Path) -> bool:
    try:
        with path.open("rb") as input_file:
            prefix = input_file.read(65536)
    except OSError as exc:
        raise TransportCipherError(f"Could not read media file: {exc}") from exc
    stripped = prefix.lstrip()
    if not stripped or stripped[:1] not in {b"{", b"["}:
        return False
    try:
        json.loads(prefix.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return True


def _looks_like_clear_media(path: Path, codec: str) -> bool:
    try:
        with path.open("rb") as input_file:
            prefix = input_file.read(512)
    except OSError as exc:
        raise TransportCipherError(f"Could not inspect media file: {exc}") from exc
    # A format sanity check, not authentication. Require a real container or
    # frame header before replacing the input, including for raw ADTS audio.
    kind = str(codec or "").casefold().lstrip(".")
    if len(prefix) < 8:
        return False
    if prefix.startswith(b"fLaC"):
        return True
    if kind == "flac":
        return False
    if prefix[4:8] in {b"ftyp", b"styp", b"moof", b"moov", b"free", b"mdat"}:
        return True
    if prefix.startswith((b"OggS", b"\x1aE\xdf\xa3", b"FORM", b"caff")):
        return True
    if prefix.startswith(b"RIFF") and prefix[8:12] in {b"WAVE", b"AVI "}:
        return True
    if prefix.startswith(b"ID3") and len(prefix) >= 10 and prefix[3] in {2, 3, 4}:
        return not any(b & 0x80 for b in prefix[6:10])
    if prefix[0] == 0xFF and prefix[1] & 0xF6 == 0xF0:
        size = ((prefix[3] & 3) << 11) | (prefix[4] << 3) | (prefix[5] >> 5)
        return (prefix[2] >> 2) & 15 < 13 and 7 <= size <= path.stat().st_size
    if prefix[0] == 0xFF and prefix[1] & 0xE0 == 0xE0 and prefix[1] & 6:
        return prefix[1] & 0x18 != 8 and prefix[2] >> 4 != 15 and prefix[2] & 12 != 12
    if prefix.startswith((b"\x0b\x77", b"\x7f\xfe\x80\x01", b"\x00\x00\x00\x01")):
        return True
    return len(prefix) > 376 and prefix[0] == prefix[188] == prefix[376] == 0x47


__all__ = [
    "AES_CTR_CIPHER",
    "SUPPORTED_TRANSPORT_CIPHERS",
    "TransportCipherError",
    "decrypt_transport_cipher_bytes",
    "decrypt_transport_cipher_file",
    "transport_cipher_context",
]
