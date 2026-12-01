use aes::Aes128;
use cipher::generic_array::GenericArray;
use cipher::{BlockDecrypt, BlockDecryptMut, BlockEncrypt, KeyInit, KeyIvInit, StreamCipher};
use ctr::Ctr128BE;
use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyMemoryView, PySlice};
use rayon::prelude::*;
use sm4::Sm4;

#[derive(Clone, Copy)]
struct SendConstPtr(usize);

impl SendConstPtr {
    #[inline]
    fn new(p: *const u8) -> Self {
        Self(p as usize)
    }

    #[inline]
    fn as_ptr(self) -> *const u8 {
        self.0 as *const u8
    }
}

fn validate_cbcs_pattern(crypt_blocks: usize, skip_blocks: usize) -> PyResult<()> {
    if crypt_blocks > 0 && skip_blocks > 0 {
        let total_blocks = crypt_blocks
            .checked_add(skip_blocks)
            .ok_or_else(|| PyValueError::new_err("CBCS pattern block count overflow"))?;
        let step = total_blocks
            .checked_mul(16)
            .ok_or_else(|| PyValueError::new_err("CBCS pattern stride overflow"))?;
        if step == 0 {
            return Err(PyValueError::new_err(
                "CBCS pattern stride must be positive",
            ));
        }
    }
    Ok(())
}

/// Pipelined in-place CBCS (and full-block CBC) decryption on a mutable slice.
///
/// In CBCS pattern mode, CBC chaining carries strictly across encrypted blocks
/// (skipping clear stripes), and trailing `< 16`-byte remainders stay clear.
/// Because CBC decryption inputs are known ciphertexts, we decrypt up to 8
/// blocks in one `decrypt_blocks` call to saturate AES-NI / ARMv8 pipelines
/// with zero heap allocations and zero touching of skipped clear bytes.
fn cbcs_pattern_inplace_slice(
    data: &mut [u8],
    cipher: &Aes128,
    iv: &[u8; 16],
    crypt_blocks: usize,
    skip_blocks: usize,
) {
    let full_len = (data.len() / 16) * 16;
    if full_len == 0 {
        return;
    }
    let (cbytes, step) = if crypt_blocks > 0 && skip_blocks > 0 {
        match crypt_blocks.checked_mul(16).zip(
            crypt_blocks
                .checked_add(skip_blocks)
                .and_then(|s| s.checked_mul(16)),
        ) {
            Some((c, s)) if c > 0 && s > 0 => (c, s),
            _ => return,
        }
    } else {
        (full_len, full_len)
    };

    let mut prev = *iv;
    let mut blocks = [GenericArray::<u8, cipher::typenum::U16>::default(); 8];
    let mut prevs = [[0u8; 16]; 8];
    let mut offsets = [0usize; 8];
    let mut batch_len: usize = 0;

    let flush = |data: &mut [u8],
                 blocks: &mut [GenericArray<u8, cipher::typenum::U16>; 8],
                 prevs: &[[u8; 16]; 8],
                 offsets: &[usize; 8],
                 count: usize| {
        if count == 0 {
            return;
        }
        cipher.decrypt_blocks(&mut blocks[..count]);
        for i in 0..count {
            let pos = offsets[i];
            let dst = &mut data[pos..pos + 16];
            let dec = blocks[i].as_slice();
            let p = &prevs[i];
            for b in 0..16 {
                dst[b] = dec[b] ^ p[b];
            }
        }
    };

    let mut stripe = 0usize;
    while stripe < full_len {
        let stripe_end = stripe.saturating_add(cbytes).min(full_len);
        let mut pos = stripe;
        while pos < stripe_end {
            let mut ct = [0u8; 16];
            ct.copy_from_slice(&data[pos..pos + 16]);
            blocks[batch_len] = GenericArray::from(ct);
            prevs[batch_len] = prev;
            offsets[batch_len] = pos;
            prev = ct;
            batch_len += 1;
            if batch_len == 8 {
                flush(data, &mut blocks, &prevs, &offsets, 8);
                batch_len = 0;
            }
            pos += 16;
        }
        match stripe.checked_add(step) {
            Some(next) => stripe = next,
            None => break,
        }
    }
    flush(data, &mut blocks, &prevs, &offsets, batch_len);
}

fn validate_writable_buffer(buf: &PyBuffer<u8>) -> PyResult<usize> {
    if buf.readonly() {
        return Err(PyValueError::new_err("buffer must be writable"));
    }
    if !buf.is_c_contiguous() || buf.dimensions() != 1 {
        return Err(PyValueError::new_err("buffer must be 1D C-contiguous"));
    }
    Ok(buf.len_bytes())
}

// Access writable exporters using Python's memoryview operations while the GIL
// is held. Buffer exports pin storage, but do not give Rust exclusive access.
fn snapshot_range(
    view: &Bound<'_, PyAny>,
    start: usize,
    end: usize,
    output: &mut Vec<u8>,
) -> PyResult<()> {
    let slice = PySlice::new(view.py(), start as isize, end as isize, 1);
    let snapshot = view.get_item(slice)?.call_method0("tobytes")?;
    output.extend_from_slice(snapshot.downcast::<PyBytes>()?.as_bytes());
    Ok(())
}

fn write_range(view: &Bound<'_, PyAny>, start: usize, bytes: &[u8]) -> PyResult<()> {
    let py = view.py();
    let slice = PySlice::new(py, start as isize, (start + bytes.len()) as isize, 1);
    view.set_item(slice, PyBytes::new(py, bytes))
}

fn strip_epb(raw: &[u8]) -> (Vec<u8>, usize) {
    let n = raw.len();
    if n < 3 {
        return (raw.to_vec(), 0);
    }
    // Fast pre-scan: avoid allocating/copying piece by piece when no 00 00 03 exists.
    let mut out = Vec::with_capacity(n);
    let mut i = 0usize;
    let mut copy_from = 0usize;
    while i + 2 < n {
        if raw[i] == 0 && raw[i + 1] == 0 && raw[i + 2] == 3 {
            out.extend_from_slice(&raw[copy_from..i + 2]);
            i += 3;
            copy_from = i;
        } else {
            i += 1;
        }
    }
    out.extend_from_slice(&raw[copy_from..]);
    let stripped = n - out.len();
    (out, stripped)
}

fn detect_aes_hw() -> bool {
    #[cfg(any(target_arch = "x86_64", target_arch = "x86"))]
    {
        std::arch::is_x86_feature_detected!("aes")
    }
    #[cfg(all(
        target_arch = "aarch64",
        aes_armv8,
        any(target_vendor = "apple", target_os = "linux", target_os = "android")
    ))]
    {
        std::arch::is_aarch64_feature_detected!("aes")
    }
    #[cfg(all(
        target_arch = "aarch64",
        aes_armv8,
        not(any(target_vendor = "apple", target_os = "linux", target_os = "android"))
    ))]
    {
        cfg!(target_feature = "aes")
    }
    #[cfg(not(any(
        target_arch = "x86_64",
        target_arch = "x86",
        all(target_arch = "aarch64", aes_armv8)
    )))]
    {
        false
    }
}

#[pyfunction]
fn info(py: Python<'_>) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);
    dict.set_item("version", env!("CARGO_PKG_VERSION"))?;
    dict.set_item("api_version", 2)?;
    dict.set_item("threads", rayon::current_num_threads())?;
    dict.set_item("aes_hw", detect_aes_hw())?;
    let features = PyList::new(
        py,
        ["cbcs-inplace", "cenc-batch", "sm4-rayon", "bbts-sparse"],
    )?;
    dict.set_item("features", features)?;
    Ok(dict.unbind())
}

#[pyfunction]
#[pyo3(signature = (buf, start, end, key, iv, crypt_blocks=0, skip_blocks=0))]
fn decrypt_cbcs_pattern_inplace(
    py: Python<'_>,
    buf: &Bound<'_, PyAny>,
    start: usize,
    end: usize,
    key: &[u8],
    iv: &[u8],
    crypt_blocks: usize,
    skip_blocks: usize,
) -> PyResult<()> {
    let key_arr: [u8; 16] = key
        .try_into()
        .map_err(|_| PyValueError::new_err("AES-128 key must be 16 bytes."))?;
    let iv_arr: [u8; 16] = iv
        .try_into()
        .map_err(|_| PyValueError::new_err("CBCS IV must be 16 bytes."))?;
    validate_cbcs_pattern(crypt_blocks, skip_blocks)?;

    let view = PyMemoryView::from(buf)?;
    let py_buf = PyBuffer::<u8>::get(view.as_any())?;
    let len = validate_writable_buffer(&py_buf)?;
    if start > end || end > len {
        return Err(PyValueError::new_err("slice bounds out of range"));
    }
    let view = view.call_method1("cast", ("B",))?;
    let mut owned = Vec::with_capacity(end - start);
    snapshot_range(&view, start, end, &mut owned)?;
    py.allow_threads(|| {
        let cipher = Aes128::new_from_slice(&key_arr).expect("16-byte AES key");
        cbcs_pattern_inplace_slice(&mut owned, &cipher, &iv_arr, crypt_blocks, skip_blocks);
    });
    write_range(&view, start, &owned)
}

type RawTrafOp = (Vec<(usize, usize)>, Vec<u8>, Vec<u8>, bool, usize, usize);

struct ValidatedOp {
    ranges: Vec<(usize, usize)>,
    key: [u8; 16],
    iv16: [u8; 16],
    is_cbc: bool,
    crypt_blocks: usize,
    skip_blocks: usize,
}

#[pyfunction]
fn decrypt_cenc_traf_inplace(
    py: Python<'_>,
    buf: &Bound<'_, PyAny>,
    ops: Vec<RawTrafOp>,
) -> PyResult<bool> {
    if ops.is_empty() {
        return Ok(false);
    }
    let view = PyMemoryView::from(buf)?;
    let py_buf = PyBuffer::<u8>::get(view.as_any())?;
    let len = validate_writable_buffer(&py_buf)?;

    let mut validated = Vec::with_capacity(ops.len());
    for (ranges, key, iv, is_cbc, crypt_blocks, skip_blocks) in ops {
        let key_arr: [u8; 16] = key
            .as_slice()
            .try_into()
            .map_err(|_| PyValueError::new_err("AES-128 key must be 16 bytes."))?;
        let mut iv16 = [0u8; 16];
        if is_cbc {
            if iv.len() != 16 {
                return Err(PyValueError::new_err(format!(
                    "Unsupported CBCS IV size: {}",
                    iv.len()
                )));
            }
            validate_cbcs_pattern(crypt_blocks, skip_blocks)?;
            iv16.copy_from_slice(&iv);
        } else if iv.len() == 16 {
            iv16.copy_from_slice(&iv);
        } else if iv.len() == 8 {
            iv16[..8].copy_from_slice(&iv);
        } else {
            return Err(PyValueError::new_err(format!(
                "Unsupported CENC IV size: {}",
                iv.len()
            )));
        }
        for &(s, e) in &ranges {
            if s > e || e > len {
                return Err(PyValueError::new_err("sample range out of buffer bounds"));
            }
        }
        validated.push(ValidatedOp {
            ranges,
            key: key_arr,
            iv16,
            is_cbc,
            crypt_blocks,
            skip_blocks,
        });
    }

    // Snapshot only encrypted ranges, in batches bounded by size, except for
    // an individual large sample whose CTR state spans its subsamples.
    const BATCH_BYTES: usize = 4 * 1024 * 1024;
    const BATCH_SAMPLES: usize = 512;
    let mut positions: Vec<_> = validated
        .iter()
        .flat_map(|op| op.ranges.iter().copied())
        .filter(|&(s, e)| s < e)
        .collect();
    positions.sort_unstable();
    if positions.windows(2).any(|pair| pair[0].1 > pair[1].0) {
        return Err(PyValueError::new_err("overlapping encrypted sample ranges"));
    }
    if positions.is_empty() {
        return Ok(false);
    }
    drop(positions);

    let view = view.call_method1("cast", ("B",))?;
    let mut owned = Vec::new();
    let mut cached_key: Option<([u8; 16], Aes128)> = None;
    let mut first = 0;
    while first < validated.len() {
        owned.clear();
        let mut last = first;
        for op in validated.iter().skip(first).take(BATCH_SAMPLES) {
            let size: usize = op.ranges.iter().map(|&(s, e)| e - s).sum();
            if last > first && owned.len().saturating_add(size) > BATCH_BYTES {
                break;
            }
            owned.reserve(size);
            for &(s, e) in &op.ranges {
                if s < e {
                    snapshot_range(&view, s, e, &mut owned)?;
                }
            }
            last += 1;
        }
        let batch = &validated[first..last];
        py.allow_threads(|| {
            let mut cursor = 0;
            for op in batch {
                if op.is_cbc {
                    if cached_key.as_ref().map(|(key, _)| key) != Some(&op.key) {
                        cached_key =
                            Some((op.key, Aes128::new_from_slice(&op.key).expect("AES key")));
                    }
                    let cipher = &cached_key.as_ref().expect("cached AES key").1;
                    for &(s, e) in &op.ranges {
                        let next = cursor + (e - s);
                        cbcs_pattern_inplace_slice(
                            &mut owned[cursor..next],
                            cipher,
                            &op.iv16,
                            op.crypt_blocks,
                            op.skip_blocks,
                        );
                        cursor = next;
                    }
                } else {
                    let mut stream = Ctr128BE::<Aes128>::new((&op.key).into(), (&op.iv16).into());
                    for &(s, e) in &op.ranges {
                        let next = cursor + (e - s);
                        stream.apply_keystream(&mut owned[cursor..next]);
                        cursor = next;
                    }
                }
            }
        });
        let mut cursor = 0;
        for op in batch {
            for &(s, e) in &op.ranges {
                if s < e {
                    let next = cursor + (e - s);
                    write_range(&view, s, &owned[cursor..next])?;
                    cursor = next;
                }
            }
        }
        first = last;
    }
    Ok(true)
}

#[pyfunction]
fn decrypt_sm4_nal_batch(
    py: Python<'_>,
    items: Vec<(Bound<'_, PyBytes>, usize, Vec<u8>, Vec<u8>)>,
) -> PyResult<Vec<(Py<PyBytes>, usize)>> {
    if items.is_empty() {
        return Ok(Vec::new());
    }
    struct Job {
        ptr: SendConstPtr,
        len: usize,
        clear_leader: usize,
        key: [u8; 16],
        iv: [u8; 16],
    }

    let mut jobs = Vec::with_capacity(items.len());
    for (nal_obj, clear_leader, key, iv) in &items {
        let key_arr: [u8; 16] = key
            .as_slice()
            .try_into()
            .map_err(|_| PyValueError::new_err("SM4 key must be 16 bytes."))?;
        let iv_arr: [u8; 16] = iv
            .as_slice()
            .try_into()
            .map_err(|_| PyValueError::new_err("SM4 IV must be 16 bytes."))?;
        let raw = nal_obj.as_bytes();
        jobs.push(Job {
            ptr: SendConstPtr::new(raw.as_ptr()),
            len: raw.len(),
            clear_leader: *clear_leader,
            key: key_arr,
            iv: iv_arr,
        });
    }

    let process = |job: &Job| -> (Vec<u8>, usize) {
        // SAFETY: `items` holds live immutable `PyBytes` references on the caller's stack.
        let raw = unsafe { std::slice::from_raw_parts(job.ptr.as_ptr(), job.len) };
        let (mut buf, stripped) = strip_epb(raw);
        let clear_leader = job.clear_leader;
        if buf.len().saturating_sub(clear_leader) > 16 {
            let encrypted_size = ((buf.len() - clear_leader - 1) / 16) * 16;
            if encrypted_size > 0 {
                let mut dec = cbc::Decryptor::<Sm4>::new((&job.key).into(), (&job.iv).into());
                let target = &mut buf[clear_leader..clear_leader + encrypted_size];
                for chunk in target.chunks_exact_mut(16) {
                    dec.decrypt_block_mut(GenericArray::from_mut_slice(chunk));
                }
            }
        }
        (buf, stripped)
    };

    let results: Vec<(Vec<u8>, usize)> = py.allow_threads(|| {
        if jobs.len() >= 4 {
            jobs.par_iter().map(process).collect()
        } else {
            jobs.iter().map(process).collect()
        }
    });

    let mut out = Vec::with_capacity(results.len());
    for (buf, stripped) in results {
        out.push((PyBytes::new(py, &buf).unbind(), stripped));
    }
    Ok(out)
}

#[pyfunction]
fn decrypt_bbts_sparse_payload(
    py: Python<'_>,
    es: &Bound<'_, PyBytes>,
    block_key: &[u8],
    aes_key: &[u8],
) -> PyResult<Py<PyBytes>> {
    let key_arr: [u8; 16] = aes_key
        .try_into()
        .map_err(|_| PyValueError::new_err("BBTS AES key must be 16 bytes."))?;
    let mut counter_bytes = [0u8; 16];
    let prefix_len = block_key.len().min(12);
    counter_bytes[..prefix_len].copy_from_slice(&block_key[..prefix_len]);
    let base_counter = u128::from_be_bytes(counter_bytes);

    let es_slice = es.as_bytes();
    let es_ptr = SendConstPtr::new(es_slice.as_ptr());
    let es_len = es_slice.len();

    let output = py.allow_threads(move || {
        // SAFETY: `es` is a live immutable `PyBytes` on the caller's stack.
        let raw = unsafe { std::slice::from_raw_parts(es_ptr.as_ptr(), es_len) };
        let (mut out, _stripped) = strip_epb(raw);
        let size = out.len();
        let blocks = size.div_ceil(16);
        if blocks > 0 {
            let cipher = Aes128::new_from_slice(&key_arr).expect("16-byte AES key");
            let mut aes_blocks = [GenericArray::<u8, cipher::typenum::U16>::default(); 8];
            let mut aes_block_idxs = [0usize; 8];
            let mut aes_count = 0usize;

            let flush_aes = |out: &mut [u8],
                             aes_blocks: &mut [GenericArray<u8, cipher::typenum::U16>; 8],
                             aes_block_idxs: &[usize; 8],
                             count: usize| {
                if count == 0 {
                    return;
                }
                cipher.encrypt_blocks(&mut aes_blocks[..count]);
                for i in 0..count {
                    let bidx = aes_block_idxs[i];
                    let start = bidx * 16;
                    let end = (start + 16).min(size);
                    let mask = aes_blocks[i].as_slice();
                    for j in 0..(end - start) {
                        out[start + j] ^= mask[j];
                    }
                }
            };

            for bidx in 0..blocks {
                let c = base_counter.wrapping_add((bidx as u128) + 1).to_be_bytes();
                if bidx % 10 == 0 || bidx + 1 == blocks {
                    aes_blocks[aes_count] = GenericArray::from(c);
                    aes_block_idxs[aes_count] = bidx;
                    aes_count += 1;
                    if aes_count == 8 {
                        flush_aes(&mut out, &mut aes_blocks, &aes_block_idxs, 8);
                        aes_count = 0;
                    }
                } else {
                    let start = bidx * 16;
                    let end = (start + 16).min(size);
                    for j in 0..(end - start) {
                        out[start + j] ^= c[j];
                    }
                }
            }
            flush_aes(&mut out, &mut aes_blocks, &aes_block_idxs, aes_count);
        }
        if size < raw.len() {
            out.extend_from_slice(&raw[size..]);
        }
        out
    });

    Ok(PyBytes::new(py, &output).unbind())
}

#[pymodule]
fn _unidl_crypto(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(info, m)?)?;
    m.add_function(wrap_pyfunction!(decrypt_cbcs_pattern_inplace, m)?)?;
    m.add_function(wrap_pyfunction!(decrypt_cenc_traf_inplace, m)?)?;
    m.add_function(wrap_pyfunction!(decrypt_sm4_nal_batch, m)?)?;
    m.add_function(wrap_pyfunction!(decrypt_bbts_sparse_payload, m)?)?;
    Ok(())
}
