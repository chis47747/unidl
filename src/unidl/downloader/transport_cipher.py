"""Generic standard stream-level transport decryption (e.g. full-file AES-128-CTR)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from Crypto.Cipher import AES

AES_CTR_CIPHER = "aes-ctr"
SUPPORTED_TRANSPORT_CIPHERS = (AES_CTR_CIPHER,)
_DECRYPTED_FILES: set[tuple[str, str, str, str, int, int, int, int]] = set()


class TransportCipherError(ValueError):
    """Stream transport cipher metadata or payload is invalid."""


def transport_cipher_context(stream: Any) -> dict[str, Any] | None:
    """Read a validated ``transport_cipher`` descriptor from ``stream.extra['raw']``."""
    extra = getattr(stream, "extra", None)
    raw = extra.get("raw") if isinstance(extra, dict) else None
    value = raw.get("transport_cipher") if isinstance(raw, dict) else None
    if not isinstance(value, dict):
        return None
    cipher = str(value.get("cipher") or "").strip().casefold()
    key = str(value.get("key") or "").strip()
    iv = str(value.get("iv") or "").strip()
    if cipher not in SUPPORTED_TRANSPORT_CIPHERS or len(key) != 32 or len(iv) != 32:
        return None
    try:
        key_bytes = bytes.fromhex(key)
        iv_bytes = bytes.fromhex(iv)
    except ValueError:
        return None
    if len(key_bytes) != 16 or len(iv_bytes) != 16:
        return None
    value["cipher"] = cipher
    value["key"] = key.casefold()
    value["iv"] = iv.casefold()
    value["codec"] = str(value.get("codec") or "").strip().casefold()
    value["decrypted"] = bool(value.get("decrypted"))
    return value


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
    algo = _validate_cipher(cipher)
    key = _hex_bytes(key_hex, label="key", expected_len=16)
    iv = _hex_bytes(iv_hex, label="IV", expected_len=16)
    if not source.is_file():
        raise TransportCipherError(f"Transport-encrypted media file does not exist: {source}")
    stat = source.stat()
    if stat.st_size == 0:
        raise TransportCipherError("Transport-encrypted media file is empty")
    identity = (
        str(source.resolve()),
        algo,
        key.hex(),
        iv.hex(),
        int(stat.st_dev),
        int(stat.st_ino),
        int(stat.st_size),
        int(stat.st_mtime_ns),
    )
    if identity in _DECRYPTED_FILES:
        return source
    if _looks_like_json_error(source):
        raise TransportCipherError(
            "Media CDN returned a JSON error instead of encrypted media; the URL may have expired"
        )
    if _looks_like_clear_media(source, codec or source.suffix):
        _DECRYPTED_FILES.add(identity)
        return source

    temporary = source.with_name(f".{source.name}.tcipher.tmp")
    temporary.unlink(missing_ok=True)
    stream_cipher = AES.new(key, AES.MODE_CTR, nonce=b"", initial_value=int.from_bytes(iv, "big"))
    try:
        with source.open("rb") as input_file, temporary.open("wb") as output_file:
            while True:
                chunk = input_file.read(1024 * 1024)
                if not chunk:
                    break
                output_file.write(stream_cipher.decrypt(chunk))
            output_file.flush()
        temporary.replace(source)
        replaced = source.stat()
        _DECRYPTED_FILES.add(
            (
                str(source.resolve()),
                algo,
                key.hex(),
                iv.hex(),
                int(replaced.st_dev),
                int(replaced.st_ino),
                int(replaced.st_size),
                int(replaced.st_mtime_ns),
            )
        )
    except (OSError, ValueError) as exc:
        temporary.unlink(missing_ok=True)
        if isinstance(exc, TransportCipherError):
            raise
        raise TransportCipherError(f"Stream transport decryption failed: {exc}") from exc
    finally:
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
            prefix = input_file.read(16)
    except OSError as exc:
        raise TransportCipherError(f"Could not inspect media file: {exc}") from exc
    kind = str(codec or "").casefold().lstrip(".")
    if prefix.startswith(b"fLaC"):
        return True
    if kind in {"ogg", "opus", "vorbis"} and prefix.startswith(b"OggS"):
        return True
    if kind in {"mp3", "aac"} and prefix.startswith(b"ID3"):
        return True
    return kind in {"mp4", "m4a", "aac", "alac"} and len(prefix) >= 8 and prefix[4:8] == b"ftyp"


__all__ = [
    "AES_CTR_CIPHER",
    "SUPPORTED_TRANSPORT_CIPHERS",
    "TransportCipherError",
    "decrypt_transport_cipher_bytes",
    "decrypt_transport_cipher_file",
    "transport_cipher_context",
]
