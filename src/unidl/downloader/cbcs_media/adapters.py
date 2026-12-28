"""Per-delivery FairPlay media adapters for the shared HLS decryptor contract."""

from __future__ import annotations

import re
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from urllib.parse import parse_qsl, urlparse

from ...core.cdm import CdmError
from .bmff import rebuild_clear_init
from .cbcs import decrypt_fragment

_HEX32 = re.compile(r"^[0-9a-f]{32}$")


def clean_sample_aes_hex(value: object) -> str:
    """Return a 32-char lowercase hex string or empty string when absent/invalid."""
    text = str(value or "").strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    cleaned = text.replace("-", "")
    return cleaned if _HEX32.fullmatch(cleaned) else ""


def vault_key_map(drm_info: Any) -> dict[str, str]:
    """Return lowercase ``kid -> key`` pairs carried in ``drm_info.context['vault_keys']``."""
    context = getattr(drm_info, "context", None)
    if not isinstance(context, Mapping):
        return {}
    found: dict[str, str] = {}
    for entry in context.get("vault_keys") or ():
        kid_raw, sep, key_raw = str(entry or "").strip().partition(":")
        if not sep:
            continue
        kid = clean_sample_aes_hex(kid_raw)
        key = clean_sample_aes_hex(key_raw)
        if kid and key and key != "0" * 32:
            found.setdefault(kid, key)
    for kid, key in list(found.items()):
        alias = uuid.UUID(hex=kid).bytes_le.hex()
        if alias != kid:
            found.setdefault(alias, key)
    return found


def extract_sample_aes_kid(uri: str) -> str:
    """Derive a 32-hex KID from an HLS FairPlay URI when available."""
    raw = str(uri or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme.lower() == "skd" and parsed.netloc.lower() == "itunes.apple.com":
        match = re.fullmatch(r"/p([0-9]{1,20})/c([0-9]+)", parsed.path)
        if match and int(match[1]) < 1 << 64:
            slot = f"c{match[2]}".encode("ascii")
            return (int(match[1]).to_bytes(8, "big") + slot.ljust(8, b" ")[:8]).hex()
    for name, value in parse_qsl(parsed.query, keep_blank_values=True):
        if name.lower() in {"keyid", "kid"}:
            if kid := clean_sample_aes_hex(value):
                return kid
    for candidate in (parsed.netloc, *(seg for seg in parsed.path.split("/") if seg)):
        if kid := clean_sample_aes_hex(candidate):
            return kid
    return ""


def normalize_sample_aes_records(records: Iterable[Mapping[str, Any]]) -> tuple[dict[str, str], ...]:
    """Validate and normalize serialized FairPlay SAMPLE-AES key/IV records."""
    normalized: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in records:
        if not isinstance(item, Mapping):
            raise ValueError("SAMPLE-AES key material entry must be a mapping")
        raw_key = item.get("key")
        key_hex = clean_sample_aes_hex(raw_key)
        if not key_hex:
            raise ValueError("SAMPLE-AES key material requires a 16-byte hexadecimal key")
        raw_iv = item.get("iv")
        iv_hex = clean_sample_aes_hex(raw_iv)
        if not iv_hex:
            raise ValueError("SAMPLE-AES key material requires a 16-byte hexadecimal IV")
        uri = str(item.get("uri") or "").strip()
        raw_kid = item.get("kid")
        kid_hex = ""
        if raw_kid not in (None, ""):
            kid_hex = clean_sample_aes_hex(raw_kid)
            if not kid_hex:
                raise ValueError("SAMPLE-AES key material KID must be 16-byte hexadecimal")
        elif uri:
            kid_hex = extract_sample_aes_kid(uri)
        if not uri and not kid_hex:
            raise ValueError("SAMPLE-AES key material requires a key URI or KID")
        identity = (uri, kid_hex, key_hex, iv_hex)
        if identity in seen:
            continue
        seen.add(identity)
        record = {"key": key_hex, "iv": iv_hex}
        if kid_hex:
            record["kid"] = kid_hex
        if uri:
            record["uri"] = uri
        normalized.append(record)
    return tuple(normalized)


def _records_from_material_maps(
    materials_by_uri: Mapping[str, tuple[bytes, bytes]],
    materials_by_kid: Mapping[str, tuple[bytes, bytes]],
) -> tuple[dict[str, str], ...]:
    records: list[dict[str, str]] = []
    matched_kids: set[str] = set()
    for uri, (key, iv) in materials_by_uri.items():
        clean_uri = str(uri or "").strip()
        kid = extract_sample_aes_kid(clean_uri)
        if not kid:
            candidates = [
                k for k, mat in materials_by_kid.items() if mat == (bytes(key), bytes(iv))
            ]
            if len(candidates) == 1:
                kid = candidates[0]
        if kid:
            matched_kids.add(kid)
        records.append({"uri": clean_uri, "kid": kid, "key": bytes(key).hex(), "iv": bytes(iv).hex()})
    for kid, (key, iv) in materials_by_kid.items():
        if kid in matched_kids:
            continue
        records.append({"kid": kid, "key": bytes(key).hex(), "iv": bytes(iv).hex()})
    return normalize_sample_aes_records(records)


class SampleAesDecryptor:
    """Session and portable key/IV provider for legacy SAMPLE-AES MPEG-TS and packed-audio streams."""

    defer_to_sample_postprocess = True

    def __init__(
        self,
        materials_by_uri: Mapping[str, tuple[bytes, bytes]],
        materials_by_kid: Mapping[str, tuple[bytes, bytes]],
        display: Iterable[str],
        *,
        records: Iterable[Mapping[str, Any]] | None = None,
        error_cls: type[Exception] = CdmError,
        error_prefix: str = "FairPlay SAMPLE-AES",
    ) -> None:
        self._error_cls = error_cls
        self._error_prefix = error_prefix
        self._by_uri: dict[str, tuple[bytes, bytes]] = {
            str(uri).strip(): (bytes(key), bytes(iv))
            for uri, (key, iv) in materials_by_uri.items()
            if str(uri).strip()
        }
        self._by_kid: dict[str, tuple[bytes, bytes]] = {}
        for kid, (key, iv) in materials_by_kid.items():
            cleaned = clean_sample_aes_hex(kid)
            if cleaned:
                self._by_kid[cleaned] = (bytes(key), bytes(iv))
        self._display = list(dict.fromkeys(str(item).strip() for item in display if str(item).strip()))
        self._records = (
            normalize_sample_aes_records(records)
            if records is not None
            else _records_from_material_maps(self._by_uri, self._by_kid)
        )
        self._closed = False

    @classmethod
    def from_records(
        cls,
        records: Iterable[Mapping[str, Any]],
        *,
        error_cls: type[Exception] = CdmError,
        error_prefix: str = "FairPlay SAMPLE-AES",
    ) -> SampleAesDecryptor:
        """Reconstruct a live decryptor from normalized serialized ``hls_sample_aes`` records."""
        normalized = normalize_sample_aes_records(records)
        by_uri: dict[str, tuple[bytes, bytes]] = {}
        by_kid: dict[str, tuple[bytes, bytes]] = {}
        display: list[str] = []
        for row in normalized:
            pair = (bytes.fromhex(row["key"]), bytes.fromhex(row["iv"]))
            if uri := row.get("uri"):
                by_uri.setdefault(uri, pair)
            if kid := row.get("kid"):
                by_kid.setdefault(kid, pair)
                display.append(f"{kid}:{row['key']}")
            else:
                display.append(row["key"])
        return cls(
            by_uri,
            by_kid,
            display,
            records=normalized,
            error_cls=error_cls,
            error_prefix=error_prefix,
        )

    @property
    def records(self) -> tuple[dict[str, str], ...]:
        return tuple(dict(row) for row in self._records)

    def export_sample_aes_records(self) -> tuple[dict[str, str], ...]:
        return self.records

    def display_keys(self) -> list[str]:
        return list(self._display)

    def sample_aes_material(self, segment: Any) -> tuple[bytes, bytes]:
        if self._closed:
            raise self._error_cls(f"{self._error_prefix} decryptor is closed")
        uri = str(getattr(segment, "key_uri", "") or "").strip()
        kid = clean_sample_aes_hex(getattr(segment, "key_id", None)) or extract_sample_aes_kid(uri)
        material = self._by_uri.get(uri) or (self._by_kid.get(kid) if kid else None)
        if material is None and not uri and not kid:
            if len(self._by_uri) == 1:
                material = next(iter(self._by_uri.values()))
            elif not self._by_uri and len(self._by_kid) == 1:
                material = next(iter(self._by_kid.values()))
        if material is None:
            raise self._error_cls(f"{self._error_prefix} segment has no authorized key material")
        explicit_iv = getattr(segment, "key_iv", None)
        iv = material[1] if explicit_iv is None else bytes(explicit_iv)
        if len(iv) != 16:
            raise self._error_cls(f"{self._error_prefix} segment has no 16-byte CBC IV")
        return material[0], iv

    def decrypt(self, sample: bytes, segment: Any = None) -> bytes:
        del sample, segment
        if self._closed:
            raise self._error_cls(f"{self._error_prefix} decryptor is closed")
        raise self._error_cls(f"{self._error_prefix} streams require segment-level SAMPLE-AES decryption")

    def close(self) -> None:
        self._by_uri.clear()
        self._by_kid.clear()
        self._records = ()
        self._closed = True


_BMFF_BOX_TYPES = frozenset({b"ftyp", b"moov", b"styp", b"sidx", b"prft", b"emsg", b"moof", b"mdat", b"free", b"skip"})
_BMFF_INIT_TYPES = frozenset({b"ftyp", b"moov"})


def _is_bmff_data(data: bytes) -> bool:
    return len(data) >= 8 and data[4:8] in _BMFF_BOX_TYPES


def _is_bmff_init_data(data: bytes) -> bool:
    return len(data) >= 8 and data[4:8] in _BMFF_INIT_TYPES


def _url_dir_prefix(url: str) -> str:
    parsed = urlparse(str(url or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    path = parsed.path or "/"
    directory = path.rsplit("/", 1)[0] + "/"
    return parsed._replace(path=directory, params="", query="", fragment="").geturl()


class HybridFairPlayDecryptor:
    """Thread-safe decryptor supporting keyless fMP4 ``cbcs`` and legacy ``SAMPLE-AES`` tracks."""

    hls_method = "FAIRPLAY"
    defer_to_sample_postprocess = False

    def __init__(
        self,
        *,
        fmp4_by_uri: Mapping[str, bytes],
        fmp4_by_kid: Mapping[str, bytes] = (),
        init_by_segment_url: Mapping[str, bytes] = (),
        init_by_prefix: Mapping[str, bytes] = (),
        init_by_key_uri: Mapping[str, bytes] = (),
        init_url_by_segment_url: Mapping[str, str] = (),
        legacy_urls: Iterable[str] = (),
        sample_aes: SampleAesDecryptor | None = None,
        fetch_init: Callable[[str], bytes] | None = None,
        error_cls: type[Exception] = CdmError,
        error_prefix: str = "FairPlay",
    ) -> None:
        self._lock = threading.RLock()
        self._error_cls = error_cls
        self._error_prefix = error_prefix
        self._fmp4_by_uri: dict[str, bytes] = {
            str(uri).strip(): bytes(key)
            for uri, key in fmp4_by_uri.items()
            if str(uri).strip() and len(bytes(key)) == 16
        }
        self._fmp4_by_kid: dict[str, bytes] = {}
        for kid, key in dict(fmp4_by_kid).items():
            cleaned = clean_sample_aes_hex(kid)
            raw_key = bytes(key)
            if cleaned and len(raw_key) == 16:
                self._fmp4_by_kid[cleaned] = raw_key
        self._init_by_segment_url: dict[str, bytes] = {
            str(url).strip(): bytes(raw)
            for url, raw in dict(init_by_segment_url).items()
            if str(url).strip() and raw
        }
        self._init_by_prefix: dict[str, bytes] = {
            str(prefix).strip(): bytes(raw)
            for prefix, raw in dict(init_by_prefix).items()
            if str(prefix).strip() and raw
        }
        self._init_by_key_uri: dict[str, bytes] = {
            str(uri).strip(): bytes(raw)
            for uri, raw in dict(init_by_key_uri).items()
            if str(uri).strip() and raw
        }
        self._init_url_by_segment_url: dict[str, str] = {
            str(seg_url).strip(): str(init_url).strip()
            for seg_url, init_url in dict(init_url_by_segment_url).items()
            if str(seg_url).strip() and str(init_url).strip()
        }
        self._legacy_urls: set[str] = {str(url).strip() for url in legacy_urls if str(url).strip()}
        self._sample_aes = sample_aes
        self._fetch_init = fetch_init
        self._closed = False

    @property
    def records(self) -> tuple[dict[str, str], ...]:
        return self._sample_aes.records if self._sample_aes is not None else ()

    def export_sample_aes_records(self) -> tuple[dict[str, str], ...]:
        return self.records

    def sample_aes_material(self, segment: Any) -> tuple[bytes, bytes]:
        if self._closed:
            raise self._error_cls(f"{self._error_prefix} decryptor is closed")
        if self._sample_aes is None:
            raise self._error_cls(f"{self._error_prefix} stream has no SAMPLE-AES key material")
        return self._sample_aes.sample_aes_material(segment)

    def _remember_init_locked(self, data: bytes, segment: Any) -> None:
        raw = bytes(data)
        seg_url = str(getattr(segment, "url", "") or "").strip()
        key_uri = str(getattr(segment, "key_uri", "") or "").strip()
        if seg_url:
            self._init_by_segment_url[seg_url] = raw
            prefix = _url_dir_prefix(seg_url)
            if prefix:
                self._init_by_prefix[prefix] = raw
        if key_uri:
            self._init_by_key_uri.setdefault(key_uri, raw)

    def _resolve_init_locked(self, segment: Any) -> bytes | None:
        seg_url = str(getattr(segment, "url", "") or "").strip()
        if seg_url and seg_url in self._init_by_segment_url:
            return self._init_by_segment_url[seg_url]
        prefix = _url_dir_prefix(seg_url)
        if prefix and prefix in self._init_by_prefix:
            return self._init_by_prefix[prefix]
        init_url = self._init_url_by_segment_url.get(seg_url, "")
        if init_url and self._fetch_init is not None:
            fetched = bytes(self._fetch_init(init_url))
            if fetched:
                self._init_by_segment_url[seg_url] = fetched
                if prefix:
                    self._init_by_prefix[prefix] = fetched
                return fetched
        key_uri = str(getattr(segment, "key_uri", "") or "").strip()
        if key_uri and key_uri in self._init_by_key_uri:
            return self._init_by_key_uri[key_uri]
        if len(self._init_by_prefix) == 1:
            return next(iter(self._init_by_prefix.values()))
        if len(self._init_by_key_uri) == 1:
            return next(iter(self._init_by_key_uri.values()))
        return None

    def _resolve_fmp4_key(self, segment: Any) -> Mapping[bytes, bytes] | bytes:
        key_uri = str(getattr(segment, "key_uri", "") or "").strip()
        kid = clean_sample_aes_hex(getattr(segment, "key_id", None))
        if kid and kid in self._fmp4_by_kid:
            return self._fmp4_by_kid[kid]
        if key_uri and key_uri in self._fmp4_by_uri:
            return self._fmp4_by_uri[key_uri]
        if self._fmp4_by_kid:
            return {bytes.fromhex(k): v for k, v in self._fmp4_by_kid.items()}
        if len(self._fmp4_by_uri) == 1:
            return next(iter(self._fmp4_by_uri.values()))
        raise self._error_cls(f"{self._error_prefix} fMP4 segment has no resolved content key")

    def decrypt(self, data: bytes, segment: Any = None) -> bytes:
        with self._lock:
            if self._closed:
                raise self._error_cls(f"{self._error_prefix} decryptor is closed")
            seg_url = str(getattr(segment, "url", "") or "").strip()
            if (seg_url and seg_url in self._legacy_urls) or not _is_bmff_data(data):
                return data
            if getattr(segment, "index", None) == -1 or _is_bmff_init_data(data):
                self._remember_init_locked(data, segment)
                return rebuild_clear_init(data)
            init_bytes = self._resolve_init_locked(segment)
            if not init_bytes:
                raise self._error_cls(f"{self._error_prefix} fMP4 fragment is missing its init segment")
            content_key = self._resolve_fmp4_key(segment)
        return decrypt_fragment(init_bytes, data, content_key).segment

    def close(self) -> None:
        with self._lock:
            self._fmp4_by_uri.clear()
            self._fmp4_by_kid.clear()
            self._init_by_segment_url.clear()
            self._init_by_prefix.clear()
            self._init_by_key_uri.clear()
            self._init_url_by_segment_url.clear()
            self._legacy_urls.clear()
            self._closed = True
        if self._sample_aes is not None:
            self._sample_aes.close()


class FragmentDecryptor:
    hls_method = "FAIRPLAY"

    def __init__(self, init_bytes: bytes, content_keys: Mapping[int | bytes, bytes] | bytes):
        self._init = bytes(init_bytes)
        self._keys = dict(content_keys) if isinstance(content_keys, Mapping) else bytes(content_keys)
        self._closed = False

    def decrypt(self, data: bytes, segment=None) -> bytes:
        if self._closed:
            raise ValueError("FairPlay media decryptor is closed")
        if getattr(segment, "index", None) == -1:
            return rebuild_clear_init(data)
        return decrypt_fragment(self._init, data, self._keys).segment

    def close(self) -> None:
        self._closed = True
        self._keys = b""
        self._init = b""
