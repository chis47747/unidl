"""Stateless H.265 / HEVC parameter-set and slice-header parser for ``cbcs``."""

from __future__ import annotations

from dataclasses import dataclass, field

from .crypto import cbc_decrypt_region
from .video import strip_epb

_MAX_SLICE_HEADER_SCAN_BYTES = 4096


class HevcBitstreamError(ValueError):
    """Raised when HEVC configuration or slice headers cannot be parsed."""


class _BitReader:
    """MSB-first RBSP bitstream reader supporting Exp-Golomb coding."""

    __slots__ = ("_data", "_pos", "_total_bits")

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0
        self._total_bits = len(data) * 8

    @property
    def pos(self) -> int:
        return self._pos

    def u(self, count: int) -> int:
        if count <= 0:
            return 0
        if self._pos + count > self._total_bits:
            raise HevcBitstreamError("unexpected end of HEVC RBSP bitstream")
        value = 0
        pos = self._pos
        data = self._data
        for _ in range(count):
            value = (value << 1) | ((data[pos >> 3] >> (7 - (pos & 7))) & 1)
            pos += 1
        self._pos = pos
        return value

    def ue(self) -> int:
        leading_zeros = 0
        while self.u(1) == 0:
            leading_zeros += 1
            if leading_zeros > 31:
                raise HevcBitstreamError("invalid Exp-Golomb code in HEVC header")
        if leading_zeros == 0:
            return 0
        return ((1 << leading_zeros) - 1) + self.u(leading_zeros)

    def se(self) -> int:
        code = self.ue()
        return (code + 1) >> 1 if (code & 1) else -(code >> 1)

    def byte_alignment(self) -> None:
        if self.u(1) != 1:
            raise HevcBitstreamError("expected HEVC rbsp_trailing alignment bit 1")
        while self._pos & 7:
            if self.u(1) != 0:
                raise HevcBitstreamError("expected HEVC rbsp_trailing zero bit")


@dataclass(frozen=True)
class HevcSpsInfo:
    """Decoded H.265 SPS syntax elements required by ``slice_segment_header``."""

    sps_id: int
    chroma_format_idc: int
    separate_colour_plane_flag: int
    log2_max_pic_order_cnt_lsb: int
    sample_adaptive_offset_enabled: bool
    num_short_term_ref_pic_sets: int
    st_rps_num_delta_pocs: tuple[int, ...]
    st_rps_num_used: tuple[int, ...]
    long_term_ref_pics_present: bool
    num_long_term_ref_pics_sps: int
    sps_temporal_mvp_enabled: bool
    pic_size_in_ctbs_y: int


@dataclass(frozen=True)
class HevcPpsInfo:
    """Decoded H.265 PPS syntax elements required by ``slice_segment_header``."""

    pps_id: int
    sps_id: int
    dependent_slice_segments_enabled: bool
    output_flag_present: bool
    num_extra_slice_header_bits: int
    cabac_init_present: bool
    num_ref_idx_l0_default_active: int
    num_ref_idx_l1_default_active: int
    pps_slice_chroma_qp_offsets_present: bool
    weighted_pred: bool
    weighted_bipred: bool
    tiles_enabled: bool
    entropy_coding_sync_enabled: bool
    pps_loop_filter_across_slices_enabled: bool
    deblocking_filter_override_enabled: bool
    pps_deblocking_filter_disabled: bool
    lists_modification_present: bool
    slice_segment_header_extension_present: bool


@dataclass
class HevcParamSets:
    """Parsed HEVC decoder configuration record and active SPS/PPS tables."""

    nal_length_size: int = 4
    spss: dict[int, HevcSpsInfo] = field(default_factory=dict)
    ppss: dict[int, HevcPpsInfo] = field(default_factory=dict)


def _skip_scaling_list(reader: _BitReader) -> None:
    for size_id in range(4):
        step = 3 if size_id == 3 else 1
        for _ in range(0, 6, step):
            if not reader.u(1):
                reader.ue()
            else:
                coef_num = min(64, 1 << (4 + (size_id << 1)))
                if size_id > 1:
                    reader.se()
                for _ in range(coef_num):
                    reader.se()


def _parse_short_term_ref_pic_set(
    reader: _BitReader,
    rps_idx: int,
    num_short_term_rps: int,
    prev_num_delta_pocs: list[int],
) -> tuple[int, int]:
    inter_pred = reader.u(1) if rps_idx != 0 else 0
    if inter_pred:
        delta_idx_minus1 = reader.ue() if rps_idx == num_short_term_rps else 0
        reader.u(1)  # delta_rps_sign
        reader.ue()  # abs_delta_rps_minus1
        ref_idx = rps_idx - (delta_idx_minus1 + 1)
        if not 0 <= ref_idx < len(prev_num_delta_pocs):
            raise HevcBitstreamError("invalid HEVC inter_ref_pic_set reference index")
        num_delta = prev_num_delta_pocs[ref_idx]
        count_used = 0
        count_total = 0
        for _ in range(num_delta + 1):
            used = reader.u(1)
            use_delta = 1 if used else reader.u(1)
            if used:
                count_used += 1
            if used or use_delta:
                count_total += 1
        return count_total, count_used

    num_negative_pics = reader.ue()
    num_positive_pics = reader.ue()
    used_count = 0
    for _ in range(num_negative_pics):
        reader.ue()
        used_count += reader.u(1)
    for _ in range(num_positive_pics):
        reader.ue()
        used_count += reader.u(1)
    return num_negative_pics + num_positive_pics, used_count


def parse_hevc_sps(nal_body: bytes) -> HevcSpsInfo:
    """Parse an H.265 SPS NAL unit (including its 2-byte NAL header)."""
    if len(nal_body) < 4:
        raise HevcBitstreamError("HEVC SPS NAL too short")
    reader = _BitReader(strip_epb(nal_body[2:]))
    reader.u(4)  # sps_video_parameter_set_id
    max_sub_layers_m1 = reader.u(3)
    reader.u(1)  # sps_temporal_id_nesting_flag

    # profile_tier_level(1, max_sub_layers_m1)
    reader.u(96)
    sub_profile_present = [reader.u(1) for _ in range(max_sub_layers_m1)]
    sub_level_present = [reader.u(1) for _ in range(max_sub_layers_m1)]
    if max_sub_layers_m1 > 0:
        reader.u((8 - max_sub_layers_m1) * 2)
    for idx in range(max_sub_layers_m1):
        if sub_profile_present[idx]:
            reader.u(88)
        if sub_level_present[idx]:
            reader.u(8)

    sps_id = reader.ue()
    chroma_format_idc = reader.ue()
    separate_colour_plane_flag = reader.u(1) if chroma_format_idc == 3 else 0
    pic_width = reader.ue()
    pic_height = reader.ue()
    if reader.u(1):  # conformance_window_flag
        for _ in range(4):
            reader.ue()
    reader.ue()  # bit_depth_luma_minus8
    reader.ue()  # bit_depth_chroma_minus8
    log2_poc_minus4 = reader.ue()
    sub_layer_ordering = reader.u(1)
    for _ in range(0 if sub_layer_ordering else max_sub_layers_m1, max_sub_layers_m1 + 1):
        reader.ue()
        reader.ue()
        reader.ue()
    log2_min_luma_cb_minus3 = reader.ue()
    log2_diff_max_min_luma_cb = reader.ue()
    reader.ue()  # log2_min_luma_transform_block_size_minus2
    reader.ue()  # log2_diff_max_min_luma_transform_block_size
    reader.ue()  # max_transform_hierarchy_depth_inter
    reader.ue()  # max_transform_hierarchy_depth_intra
    if reader.u(1) and reader.u(1):
        _skip_scaling_list(reader)
    reader.u(1)  # amp_enabled_flag
    sao_enabled = bool(reader.u(1))
    if reader.u(1):  # pcm_enabled_flag
        reader.u(4)
        reader.u(4)
        reader.ue()
        reader.ue()
        reader.u(1)

    num_short_term_rps = reader.ue()
    st_totals: list[int] = []
    st_used: list[int] = []
    for idx in range(num_short_term_rps):
        total, used = _parse_short_term_ref_pic_set(reader, idx, num_short_term_rps, st_totals)
        st_totals.append(total)
        st_used.append(used)

    long_term_present = bool(reader.u(1))
    num_long_term_sps = reader.ue() if long_term_present else 0
    for _ in range(num_long_term_sps):
        reader.u(log2_poc_minus4 + 4)
        reader.u(1)
    temporal_mvp_enabled = bool(reader.u(1))

    ctb_log2 = log2_min_luma_cb_minus3 + 3 + log2_diff_max_min_luma_cb
    ctb_size = 1 << ctb_log2
    pic_width_ctbs = (pic_width + ctb_size - 1) // ctb_size
    pic_height_ctbs = (pic_height + ctb_size - 1) // ctb_size
    return HevcSpsInfo(
        sps_id=sps_id,
        chroma_format_idc=chroma_format_idc,
        separate_colour_plane_flag=separate_colour_plane_flag,
        log2_max_pic_order_cnt_lsb=log2_poc_minus4 + 4,
        sample_adaptive_offset_enabled=sao_enabled,
        num_short_term_ref_pic_sets=num_short_term_rps,
        st_rps_num_delta_pocs=tuple(st_totals),
        st_rps_num_used=tuple(st_used),
        long_term_ref_pics_present=long_term_present,
        num_long_term_ref_pics_sps=num_long_term_sps,
        sps_temporal_mvp_enabled=temporal_mvp_enabled,
        pic_size_in_ctbs_y=max(1, pic_width_ctbs * pic_height_ctbs),
    )


def parse_hevc_pps(nal_body: bytes) -> HevcPpsInfo:
    """Parse an H.265 PPS NAL unit (including its 2-byte NAL header)."""
    if len(nal_body) < 3:
        raise HevcBitstreamError("HEVC PPS NAL too short")
    reader = _BitReader(strip_epb(nal_body[2:]))
    pps_id = reader.ue()
    sps_id = reader.ue()
    dep_slices = bool(reader.u(1))
    out_flag = bool(reader.u(1))
    extra_bits = reader.u(3)
    reader.u(1)  # sign_data_hiding_enabled_flag
    cabac_init_present = bool(reader.u(1))
    l0_default = reader.ue() + 1
    l1_default = reader.ue() + 1
    reader.se()  # init_qp_minus26
    reader.u(1)  # constrained_intra_pred_flag
    reader.u(1)  # transform_skip_enabled_flag
    if reader.u(1):  # cu_qp_delta_enabled_flag
        reader.ue()
    reader.se()  # pps_cb_qp_offset
    reader.se()  # pps_cr_qp_offset
    chroma_qp_offsets = bool(reader.u(1))
    weighted_pred = bool(reader.u(1))
    weighted_bipred = bool(reader.u(1))
    reader.u(1)  # transquant_bypass_enabled_flag
    tiles_enabled = bool(reader.u(1))
    wpp_enabled = bool(reader.u(1))
    if tiles_enabled:
        tile_cols_m1 = reader.ue()
        tile_rows_m1 = reader.ue()
        if not reader.u(1):  # uniform_spacing_flag
            for _ in range(tile_cols_m1):
                reader.ue()
            for _ in range(tile_rows_m1):
                reader.ue()
        reader.u(1)  # loop_filter_across_tiles_enabled_flag
    lf_across_slices = bool(reader.u(1))
    deblocking_ctrl = bool(reader.u(1))
    deb_override = False
    pps_deb_disabled = False
    if deblocking_ctrl:
        deb_override = bool(reader.u(1))
        pps_deb_disabled = bool(reader.u(1))
        if not pps_deb_disabled:
            reader.se()
            reader.se()
    if reader.u(1):  # pps_scaling_list_data_present_flag
        _skip_scaling_list(reader)
    lists_mod = bool(reader.u(1))
    reader.ue()  # log2_parallel_merge_level_minus2
    hdr_ext = bool(reader.u(1))
    return HevcPpsInfo(
        pps_id=pps_id,
        sps_id=sps_id,
        dependent_slice_segments_enabled=dep_slices,
        output_flag_present=out_flag,
        num_extra_slice_header_bits=extra_bits,
        cabac_init_present=cabac_init_present,
        num_ref_idx_l0_default_active=l0_default,
        num_ref_idx_l1_default_active=l1_default,
        pps_slice_chroma_qp_offsets_present=chroma_qp_offsets,
        weighted_pred=weighted_pred,
        weighted_bipred=weighted_bipred,
        tiles_enabled=tiles_enabled,
        entropy_coding_sync_enabled=wpp_enabled,
        pps_loop_filter_across_slices_enabled=lf_across_slices,
        deblocking_filter_override_enabled=deb_override,
        pps_deblocking_filter_disabled=pps_deb_disabled,
        lists_modification_present=lists_mod,
        slice_segment_header_extension_present=hdr_ext,
    )


def parse_hevc_param_sets(hvcc_body: bytes) -> HevcParamSets:
    """Parse ``hvcC`` decoder configuration record into ``HevcParamSets``."""
    if len(hvcc_body) < 23:
        raise HevcBitstreamError(f"hvcC box too short: {len(hvcc_body)}")
    nal_length_size = (hvcc_body[21] & 0x03) + 1
    num_arrays = hvcc_body[22]
    cursor = 23
    params = HevcParamSets(nal_length_size=nal_length_size)
    sps_raw: list[bytes] = []
    pps_raw: list[bytes] = []
    for _ in range(num_arrays):
        if cursor + 3 > len(hvcc_body):
            raise HevcBitstreamError("truncated hvcC array header")
        nal_type = hvcc_body[cursor] & 0x3F
        count = int.from_bytes(hvcc_body[cursor + 1 : cursor + 3], "big")
        cursor += 3
        for _ in range(count):
            if cursor + 2 > len(hvcc_body):
                raise HevcBitstreamError("truncated hvcC NAL unit length")
            unit_len = int.from_bytes(hvcc_body[cursor : cursor + 2], "big")
            cursor += 2
            if cursor + unit_len > len(hvcc_body):
                raise HevcBitstreamError("truncated hvcC NAL unit payload")
            unit = bytes(hvcc_body[cursor : cursor + unit_len])
            cursor += unit_len
            if nal_type == 33:
                sps_raw.append(unit)
            elif nal_type == 34:
                pps_raw.append(unit)
    for unit in sps_raw:
        sps = parse_hevc_sps(unit)
        params.spss[sps.sps_id] = sps
    for unit in pps_raw:
        pps = parse_hevc_pps(unit)
        params.ppss[pps.pps_id] = pps
    return params


def update_hevc_param_sets_from_nal(params: HevcParamSets, nal_body: bytes) -> None:
    """Update ``params`` when an in-band HEVC SPS (33) or PPS (34) NAL arrives."""
    if len(nal_body) < 3:
        return
    nal_type = (nal_body[0] >> 1) & 0x3F
    if nal_type == 33:
        sps = parse_hevc_sps(nal_body)
        params.spss[sps.sps_id] = sps
    elif nal_type == 34:
        pps = parse_hevc_pps(nal_body)
        params.ppss[pps.pps_id] = pps


def _ebsp_slice_prefix_to_rbsp(nal_body: bytes, max_bytes: int = _MAX_SLICE_HEADER_SCAN_BYTES) -> tuple[bytes, list[int]]:
    rbsp = bytearray()
    rbsp_to_ebsp: list[int] = []
    limit = min(len(nal_body), max_bytes)
    idx = 0
    while idx < limit:
        if idx + 2 < len(nal_body) and nal_body[idx] == 0 and nal_body[idx + 1] == 0 and nal_body[idx + 2] == 3:
            rbsp.extend((0, 0))
            rbsp_to_ebsp.extend((idx, idx + 1))
            idx += 3
        else:
            rbsp.append(nal_body[idx])
            rbsp_to_ebsp.append(idx)
            idx += 1
    return bytes(rbsp), rbsp_to_ebsp


def hevc_slice_data_offset(nal_body: bytes, params: HevcParamSets) -> int:
    """Return the EBSP byte offset right after ``slice_segment_header()``."""
    if len(nal_body) < 3:
        raise HevcBitstreamError("HEVC slice NAL too short")
    nal_type = (nal_body[0] >> 1) & 0x3F
    if nal_type >= 32:
        raise HevcBitstreamError(f"not an HEVC VCL slice NAL unit: type {nal_type}")

    rbsp, rbsp_to_ebsp = _ebsp_slice_prefix_to_rbsp(nal_body)
    reader = _BitReader(rbsp[2:])
    first_slice = bool(reader.u(1))
    if 16 <= nal_type <= 23:
        reader.u(1)  # no_output_of_prior_pics_flag
    pps_id = reader.ue()
    pps = params.ppss.get(pps_id)
    if pps is None:
        raise HevcBitstreamError(f"unknown HEVC PPS id {pps_id}")
    sps = params.spss.get(pps.sps_id)
    if sps is None:
        raise HevcBitstreamError(f"unknown HEVC SPS id {pps.sps_id}")

    dep_slice = False
    if not first_slice:
        if pps.dependent_slice_segments_enabled:
            dep_slice = bool(reader.u(1))
        addr_bits = (sps.pic_size_in_ctbs_y - 1).bit_length()
        if addr_bits > 0:
            reader.u(addr_bits)

    if not dep_slice:
        if pps.num_extra_slice_header_bits:
            reader.u(pps.num_extra_slice_header_bits)
        slice_type = reader.ue()  # 0=B, 1=P, 2=I
        if pps.output_flag_present:
            reader.u(1)
        if sps.separate_colour_plane_flag:
            reader.u(2)

        num_poc_total_curr = 0
        if nal_type not in (19, 20):
            reader.u(sps.log2_max_pic_order_cnt_lsb)
            if not reader.u(1):  # short_term_ref_pic_set_sps_flag == 0
                _, num_poc_total_curr = _parse_short_term_ref_pic_set(
                    reader,
                    sps.num_short_term_ref_pic_sets,
                    sps.num_short_term_ref_pic_sets,
                    list(sps.st_rps_num_delta_pocs),
                )
            else:
                rps_idx = 0
                if sps.num_short_term_ref_pic_sets > 1:
                    rps_idx = reader.u((sps.num_short_term_ref_pic_sets - 1).bit_length())
                if rps_idx >= len(sps.st_rps_num_used):
                    raise HevcBitstreamError(f"invalid HEVC ST-RPS index {rps_idx}")
                num_poc_total_curr = sps.st_rps_num_used[rps_idx]

            if sps.long_term_ref_pics_present:
                num_lt_sps = reader.ue() if sps.num_long_term_ref_pics_sps > 0 else 0
                num_lt_pics = reader.ue()
                lt_idx_bits = (sps.num_long_term_ref_pics_sps - 1).bit_length() if sps.num_long_term_ref_pics_sps > 1 else 0
                for j in range(num_lt_sps + num_lt_pics):
                    if j < num_lt_sps:
                        if lt_idx_bits:
                            reader.u(lt_idx_bits)
                    else:
                        reader.u(sps.log2_max_pic_order_cnt_lsb)
                        if reader.u(1):
                            num_poc_total_curr += 1
                    if reader.u(1):  # delta_poc_msb_present_flag
                        reader.ue()
            slice_temporal_mvp = bool(reader.u(1)) if sps.sps_temporal_mvp_enabled else False
        else:
            slice_temporal_mvp = False

        sao_luma = False
        sao_chroma = False
        if sps.sample_adaptive_offset_enabled:
            sao_luma = bool(reader.u(1))
            if sps.chroma_format_idc != 0:
                sao_chroma = bool(reader.u(1))

        if slice_type in (0, 1):
            num_l0 = pps.num_ref_idx_l0_default_active
            num_l1 = pps.num_ref_idx_l1_default_active if slice_type == 0 else 0
            if reader.u(1):  # num_ref_idx_active_override_flag
                num_l0 = reader.ue() + 1
                if slice_type == 0:
                    num_l1 = reader.ue() + 1

            if pps.lists_modification_present and num_poc_total_curr > 1:
                list_bits = (num_poc_total_curr - 1).bit_length()
                if reader.u(1):
                    for _ in range(num_l0):
                        reader.u(list_bits)
                if slice_type == 0 and reader.u(1):
                    for _ in range(num_l1):
                        reader.u(list_bits)

            if slice_type == 0:
                reader.u(1)  # mvd_l1_zero_flag
            if pps.cabac_init_present:
                reader.u(1)
            if slice_temporal_mvp:
                collocated_from_l0 = bool(reader.u(1)) if slice_type == 0 else True
                if (collocated_from_l0 and num_l0 > 1) or (not collocated_from_l0 and num_l1 > 1):
                    reader.ue()

            if (pps.weighted_pred and slice_type == 1) or (pps.weighted_bipred and slice_type == 0):
                reader.ue()  # luma_log2_weight_denom
                if sps.chroma_format_idc != 0:
                    reader.se()  # delta_chroma_log2_weight_denom
                chroma_enabled = sps.chroma_format_idc != 0
                for count in (num_l0,) if slice_type == 1 else (num_l0, num_l1):
                    luma_flags = [reader.u(1) for _ in range(count)]
                    chroma_flags = [reader.u(1) for _ in range(count)] if chroma_enabled else [0] * count
                    for idx in range(count):
                        if luma_flags[idx]:
                            reader.se()
                            reader.se()
                        if chroma_flags[idx]:
                            reader.se()
                            reader.se()
                            reader.se()
                            reader.se()

            reader.ue()  # five_minus_max_num_merge_cand

        reader.se()  # slice_qp_delta
        if pps.pps_slice_chroma_qp_offsets_present:
            reader.se()
            reader.se()

        deb_disabled = pps.pps_deblocking_filter_disabled
        if pps.deblocking_filter_override_enabled and reader.u(1):
            deb_disabled = bool(reader.u(1))
            if not deb_disabled:
                reader.se()
                reader.se()
        if pps.pps_loop_filter_across_slices_enabled and (sao_luma or sao_chroma or not deb_disabled):
            reader.u(1)

    if pps.tiles_enabled or pps.entropy_coding_sync_enabled:
        num_entry_points = reader.ue()
        if num_entry_points > 0:
            offset_len = reader.ue() + 1
            for _ in range(num_entry_points):
                reader.u(offset_len)

    if pps.slice_segment_header_extension_present:
        ext_len = reader.ue()
        for _ in range(ext_len):
            reader.u(8)

    reader.byte_alignment()
    rbsp_byte = 2 + (reader.pos // 8)
    if rbsp_byte >= len(rbsp_to_ebsp):
        return len(nal_body)
    return rbsp_to_ebsp[rbsp_byte]


def iter_hevc_length_prefixed_nals(sample: bytes, nal_length_size: int = 4) -> list[tuple[bytes, bytes]]:
    """Split a length-prefixed MP4 video sample into ``(length_prefix, nal_body)`` pairs."""
    if nal_length_size not in (1, 2, 4):
        raise HevcBitstreamError(f"unsupported HEVC NAL length size {nal_length_size}")
    pos = 0
    total = len(sample)
    units: list[tuple[bytes, bytes]] = []
    while pos < total:
        if pos + nal_length_size > total:
            raise HevcBitstreamError("truncated HEVC NAL length prefix")
        prefix = sample[pos : pos + nal_length_size]
        nal_len = int.from_bytes(prefix, "big")
        pos += nal_length_size
        if nal_len <= 0 or pos + nal_len > total:
            raise HevcBitstreamError(f"invalid HEVC NAL unit length {nal_len}")
        units.append((prefix, sample[pos : pos + nal_len]))
        pos += nal_len
    return units


def looks_like_clear_length_prefixed_hevc(sample: bytes, params: HevcParamSets) -> bool:
    """Return whether ``sample`` preserves clear length prefixes and slice headers."""
    try:
        units = iter_hevc_length_prefixed_nals(sample, params.nal_length_size)
    except HevcBitstreamError:
        return False
    if not units:
        return False
    parsed_vcl = False
    for _prefix, nal_body in units:
        nal_type = (nal_body[0] >> 1) & 0x3F
        if nal_type in (33, 34):
            try:
                update_hevc_param_sets_from_nal(params, nal_body)
            except HevcBitstreamError:
                return False
            continue
        if nal_type >= 32:
            continue
        try:
            offset = hevc_slice_data_offset(nal_body, params)
        except HevcBitstreamError:
            return False
        if not 2 <= offset <= len(nal_body):
            return False
        parsed_vcl = True
    return parsed_vcl


def decrypt_hevc_no_senc_sample(
    sample: bytes,
    key: bytes,
    iv: bytes,
    params: HevcParamSets,
    *,
    crypt_byte_block: int = 1,
    skip_byte_block: int = 9,
) -> bytes:
    """Decrypt an HEVC ``cbcs`` sample with no ``senc`` subsamples using clear slice headers."""
    units = iter_hevc_length_prefixed_nals(sample, params.nal_length_size)
    out = bytearray()
    for prefix, nal_body in units:
        out.extend(prefix)
        nal_type = (nal_body[0] >> 1) & 0x3F
        if nal_type in (33, 34):
            update_hevc_param_sets_from_nal(params, nal_body)
            out.extend(nal_body)
            continue
        if nal_type >= 32:
            out.extend(nal_body)
            continue
        start = hevc_slice_data_offset(nal_body, params)
        if start < len(nal_body):
            decrypted, _ = cbc_decrypt_region(
                key,
                iv,
                nal_body,
                start=start,
                crypt_byte_block=crypt_byte_block,
                skip_byte_block=skip_byte_block,
            )
            out.extend(decrypted)
        else:
            out.extend(nal_body)
    return bytes(out)


__all__ = [
    "HevcBitstreamError",
    "HevcParamSets",
    "HevcPpsInfo",
    "HevcSpsInfo",
    "decrypt_hevc_no_senc_sample",
    "hevc_slice_data_offset",
    "iter_hevc_length_prefixed_nals",
    "looks_like_clear_length_prefixed_hevc",
    "parse_hevc_param_sets",
    "parse_hevc_pps",
    "parse_hevc_sps",
    "update_hevc_param_sets_from_nal",
]
