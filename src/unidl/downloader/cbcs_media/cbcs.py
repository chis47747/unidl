"""Generic FairPlay ``cbcs`` decryption and clear fMP4 repackaging."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from .bmff import (
    InitSegment,
    SampleEntry,
    SencSample,
    Subsample,
    TencInfo,
    attach_senc,
    parse_fragments,
    parse_init,
    rebuild_clear_init,
    rebuild_clear_segment,
)
from .crypto import AES_BLOCK_SIZE, cbc_decrypt_region, expand_cbc_iv
from .hevc import (
    decrypt_hevc_no_senc_sample,
    looks_like_clear_length_prefixed_hevc,
    parse_hevc_param_sets,
)

_SCHEME_CBCS = b"cbcs"


class CbcsError(ValueError):
    """The fragment or key material cannot be decrypted as FairPlay ``cbcs``."""


@dataclass(frozen=True)
class SampleEncryption:
    """Per-sample IV and sub-sample map used by one sample."""

    iv: bytes = field(repr=False)
    subsamples: tuple[Subsample, ...] = ()


@dataclass(frozen=True)
class ClearMedia:
    """Decrypted samples and rebuilt clear init/segment boxes."""

    init: bytes = field(repr=False)
    segment: bytes = field(repr=False)
    samples: tuple[bytes, ...] = field(repr=False)
    samples_by_track: Mapping[int, tuple[bytes, ...]] = field(default_factory=dict, repr=False)
    scheme: bytes = _SCHEME_CBCS

    @property
    def clear_init(self) -> bytes:
        return self.init

    @property
    def clear_segment(self) -> bytes:
        return self.segment


DecryptionResult = ClearMedia


def _resolve_content_key(
    content_keys: Mapping[int, bytes] | Mapping[bytes, bytes] | bytes,
    track_id: int,
    kid: bytes,
) -> bytes:
    if isinstance(content_keys, (bytes, bytearray, memoryview)):
        key = bytes(content_keys)
    else:
        candidate = content_keys.get(track_id)
        if candidate is None and kid:
            candidate = content_keys.get(kid)
        if candidate is None:
            raise CbcsError(f"no content key supplied for track {track_id} (kid={kid.hex()})")
        key = bytes(candidate)
    if len(key) != AES_BLOCK_SIZE:
        raise CbcsError(f"content key must be 16 bytes, got {len(key)}")
    return key


def _resolve_iv(sample: SencSample, tenc: TencInfo, sample_index: int) -> bytes:
    if len(sample.iv) in (8, AES_BLOCK_SIZE):
        return sample.iv
    if tenc.constant_iv:
        return tenc.constant_iv
    if tenc.per_sample_iv_size == 0:
        raise CbcsError(f"sample {sample_index} has no per-sample IV and tenc has no constant_iv")
    raise CbcsError(f"sample {sample_index} IV has unsupported size {len(sample.iv)}")


def decrypt_sample(
    content_key: bytes,
    encryption: SampleEncryption,
    sample: bytes,
    *,
    crypt_byte_block: int = 0,
    skip_byte_block: int = 0,
) -> bytes:
    """Decrypt one ``cbcs`` sample, resetting CBC state for each sub-sample.

    Whole-sample CBC is selected by ``crypt_byte_block == skip_byte_block == 0``.
    Otherwise the protected region of each sub-sample uses the repeating
    ``crypt_byte_block:skip_byte_block`` pattern.
    """

    key = bytes(content_key)
    if len(key) != AES_BLOCK_SIZE:
        raise CbcsError(f"content key must be 16 bytes, got {len(key)}")
    iv = expand_cbc_iv(encryption.iv)
    source = bytes(sample)
    out = bytearray(source)

    if not encryption.subsamples:
        decrypted, _chain = cbc_decrypt_region(
            key,
            iv,
            source,
            crypt_byte_block=crypt_byte_block,
            skip_byte_block=skip_byte_block,
        )
        return decrypted

    pos = 0
    for subsample in encryption.subsamples:
        if subsample.clear_bytes < 0 or subsample.protected_bytes < 0:
            raise CbcsError("sub-sample byte counts must be non-negative")
        protected_start = pos + subsample.clear_bytes
        protected_end = protected_start + subsample.protected_bytes
        if protected_end > len(source):
            raise CbcsError("sub-sample map exceeds sample size")
        if subsample.protected_bytes:
            decrypted, _chain = cbc_decrypt_region(
                key,
                iv,
                out,
                start=protected_start,
                end=protected_end,
                crypt_byte_block=crypt_byte_block,
                skip_byte_block=skip_byte_block,
            )
            out = bytearray(decrypted)
        pos = protected_end
    return bytes(out)


def decrypt_sample_entry(
    entry: SampleEntry,
    samples: Sequence[bytes],
    senc_samples: Sequence[SencSample],
    content_key: bytes,
) -> tuple[bytes, ...]:
    """Decrypt every sample in a track using its ``tenc`` pattern."""

    tenc = entry.tenc
    if tenc is None:
        raise CbcsError(f"sample entry {entry.typ!r} has no tenc box")
    if not senc_samples and tenc.per_sample_iv_size and not tenc.constant_iv:
        raise CbcsError("fragment has no senc IVs and tenc has no constant_iv")
    crypt_byte_block, skip_byte_block = tenc.pattern
    if (
        not senc_samples
        and samples
        and tenc.per_sample_iv_size == 0
        and tenc.constant_iv
        and entry.clear_type in (b"hvc1", b"hev1")
    ):
        hvcc = next((box for box in entry.children if box.typ == b"hvcC"), None)
        if hvcc is not None:
            params = parse_hevc_param_sets(hvcc.body)
            if any(looks_like_clear_length_prefixed_hevc(sample, params) for sample in samples[:3]):
                iv = expand_cbc_iv(tenc.constant_iv)
                return tuple(
                    decrypt_hevc_no_senc_sample(
                        sample,
                        content_key,
                        iv,
                        params,
                        crypt_byte_block=crypt_byte_block,
                        skip_byte_block=skip_byte_block,
                    )
                    for sample in samples
                )
    decrypted: list[bytes] = []
    for index, sample in enumerate(samples):
        if index < len(senc_samples):
            senc = senc_samples[index]
        elif tenc.constant_iv:
            senc = SencSample(iv=tenc.constant_iv)
        else:
            raise CbcsError(f"missing senc entry for sample {index}")
        iv = _resolve_iv(senc, tenc, index)
        decrypted.append(
            decrypt_sample(
                content_key,
                SampleEncryption(iv=iv, subsamples=senc.subsamples),
                sample,
                crypt_byte_block=crypt_byte_block,
                skip_byte_block=skip_byte_block,
            )
        )
    return tuple(decrypted)


def _check_scheme(init: InitSegment, scheme: str | bytes | None) -> bytes:
    selected = init.scheme_type
    if scheme is not None:
        selected = scheme.encode("ascii") if isinstance(scheme, str) else bytes(scheme)
    if selected is None:
        return _SCHEME_CBCS
    if selected != _SCHEME_CBCS:
        raise CbcsError(f"unsupported protection scheme {selected!r}; this module implements cbcs")
    return selected


def decrypt_fragment(
    init_bytes: bytes,
    segment_bytes: bytes,
    content_keys: Mapping[int, bytes] | Mapping[bytes, bytes] | bytes,
    *,
    scheme: str | bytes | None = None,
) -> ClearMedia:
    """Decrypt a generic FairPlay fMP4 fragment or multi-fragment segment.

    ``content_keys`` may be a single 16-byte key or a mapping keyed by track id
    or by the ``tenc`` default KID.  Track ids are tried first.
    """

    init = parse_init(init_bytes)
    fragments = parse_fragments(segment_bytes)
    selected_scheme = _check_scheme(init, scheme)

    clear_segments: list[bytes] = []
    by_track: dict[int, list[bytes]] = {}
    flattened: list[bytes] = []
    for raw_fragment in fragments:
        fragment = attach_senc(raw_fragment, init)
        decrypted_by_traf: list[tuple[bytes, ...]] = []
        for traf in fragment.trafs:
            entry = init.sample_entry(traf.track_id, traf.sample_description_index)
            tenc = entry.tenc
            if not entry.is_encrypted or tenc is None or not tenc.is_protected:
                samples = tuple(traf.samples)
            else:
                key = _resolve_content_key(content_keys, traf.track_id, tenc.kid)
                samples = decrypt_sample_entry(entry, traf.samples, traf.senc_samples, key)
            decrypted_by_traf.append(samples)
            by_track.setdefault(traf.track_id, []).extend(samples)
            flattened.extend(samples)
        clear_segments.append(rebuild_clear_segment(fragment, decrypted_by_traf))

    clear_init = rebuild_clear_init(init_bytes)
    return ClearMedia(
        init=clear_init,
        segment=b"".join(clear_segments),
        samples=tuple(flattened),
        samples_by_track={track_id: tuple(items) for track_id, items in by_track.items()},
        scheme=selected_scheme,
    )


def decrypt_to_clear_mp4(
    init_bytes: bytes,
    segment_bytes: bytes,
    content_keys: Mapping[int, bytes] | Mapping[bytes, bytes] | bytes,
    *,
    scheme: str | bytes | None = None,
) -> tuple[bytes, bytes]:
    """Return ``(clear_init, clear_segment)`` for a FairPlay fMP4 pair."""

    result = decrypt_fragment(init_bytes, segment_bytes, content_keys, scheme=scheme)
    return result.clear_init, result.clear_segment


__all__ = [
    "CbcsError",
    "ClearMedia",
    "DecryptionResult",
    "SampleEncryption",
    "Subsample",
    "decrypt_fragment",
    "decrypt_sample",
    "decrypt_sample_entry",
    "decrypt_to_clear_mp4",
]
