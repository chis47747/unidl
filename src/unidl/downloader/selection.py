from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from .models import StreamInfo
from .utils import pretty_codec
from .video_range import has_hdr_vivid_signal, is_hdr_vivid


@dataclass(slots=True)
class SelectionOptions:
    video: str | None = None
    audio: str | None = None
    video_lang: str | None = None
    audio_lang: str | None = None
    subtitle_lang: str | None = None
    video_range: str | None = None
    audio_type: str | None = None
    audio_codec: str | None = None
    audio_profile: str | None = None
    audio_quality: str | None = None
    audio_selection: str | None = None
    video_selection: str | None = None
    audio_channels: str | None = None
    subtitle_kind: str | None = None
    subtitle_selection: str | None = None
    dub_subtitles: str | None = None
    dub_subtitle_langs: str | None = None
    select_video: str | None = None
    select_audio: str | None = None
    select_subtitle: str | None = None
    require_video: bool = False
    require_audio: bool = False
    require_subtitles: bool = False
    audio_codec_priority: str | None = None
    subtitle_type_priority: str | None = None
    merge_video: bool = False

    @property
    def has_filters(self) -> bool:
        return any(
            [
                self.video,
                self.audio,
                self.video_lang,
                self.audio_lang,
                self.subtitle_lang,
                self.video_range,
                self.audio_type,
                self.audio_codec,
                self.audio_profile,
                self.audio_quality,
                self.audio_selection,
                self.video_selection,
                self.audio_channels,
                self.subtitle_kind,
                self.subtitle_selection,
                _normalize_dub_subtitles_mode(self.dub_subtitles) != "all",
                self.select_video,
                self.select_audio,
                self.select_subtitle,
                self.require_video,
                self.require_audio,
                self.require_subtitles,
                self.audio_codec_priority,
                self.subtitle_type_priority,
                self.merge_video,
            ]
        )


@dataclass(slots=True)
class SelectionResult:
    """Selected streams plus any hard constraints that matched nothing."""

    selected: list[StreamInfo]
    unmatched: tuple[str, ...] = ()


def select_streams(streams: list[StreamInfo], options: SelectionOptions) -> list[StreamInfo]:
    result = select_streams_detailed(streams, options)
    return [] if result.unmatched else result.selected


def select_streams_detailed(streams: list[StreamInfo], options: SelectionOptions) -> SelectionResult:
    selected: list[StreamInfo] = []
    unmatched: list[str] = []

    video_candidates = [stream for stream in streams if stream.media_type == "video"]
    audio_candidates = [stream for stream in streams if stream.media_type == "audio"]
    subtitle_candidates = [stream for stream in streams if stream.media_type in {"subtitle", "subtitles", "text"}]

    video_selected: list[StreamInfo] = []
    audio_selected: list[StreamInfo] = []
    subtitle_selected: list[StreamInfo] = []

    if options.video or options.video_lang or options.video_range or options.select_video or options.require_video:
        video_selected = _select_video(video_candidates, options)
        selected.extend(video_selected)
        if video_candidates and not video_selected:
            unmatched.append(_video_constraint_text(options))
    audio_selection_attempted = bool(
        options.audio
        or options.audio_lang
        or options.audio_type
        or options.audio_codec
        or options.audio_profile
        or options.audio_quality
        or options.audio_selection
        or options.audio_channels
        or options.select_audio
        or options.require_audio
    )
    if audio_selection_attempted:
        audio_selected = _select_audio(audio_candidates, options)
        selected.extend(audio_selected)
        if audio_candidates and not audio_selected:
            unmatched.append(_audio_constraint_text(options))
    if (
        options.subtitle_lang
        or options.subtitle_kind
        or options.subtitle_selection
        or options.select_subtitle
        or options.require_subtitles
    ):
        subtitle_selected, dub_excluded_all = _select_subtitle_detailed(
            subtitle_candidates,
            options,
            audio_selected=audio_selected,
            audio_candidates=audio_candidates,
            audio_selection_attempted=audio_selection_attempted,
        )
        selected.extend(subtitle_selected)
        if subtitle_candidates and not subtitle_selected:
            if not (dub_excluded_all and selected and not options.require_subtitles):
                unmatched.append(_subtitle_constraint_text(options))

    unmatched.extend(
        _check_strict_requirements(
            options,
            video_selected=video_selected,
            audio_selected=audio_selected,
            subtitle_selected=subtitle_selected,
            already_unmatched=unmatched,
        )
    )

    return SelectionResult(_dedupe(selected), tuple(dict.fromkeys(unmatched)))


def _select_video(candidates: list[StreamInfo], options: SelectionOptions) -> list[StreamInfo]:
    expr = _parse_filter_expr(options.select_video)
    candidates = _apply_common_expr(candidates, expr)
    candidates = _filter_language(candidates, options.video_lang or expr.get("lang"))
    candidates = _filter_codecs(candidates, expr.get("codecs") or expr.get("codec"))
    candidates = _filter_bandwidth(candidates, expr)
    range_value = options.video_range or expr.get("range")
    range_tokens = _tokens(range_value)
    buckets = [_filter_video_range(candidates, item) for item in range_tokens] if range_tokens else [candidates]

    heights = _numbers(options.video or expr.get("res") or expr.get("height"))
    mode = (options.video_selection or _mode(options.video, expr, default="best")).lower()
    if mode == "all":
        if heights:
            picked = _dedupe(
                stream
                for bucket in buckets
                for stream in bucket
                if _height(stream) in heights
            )
        else:
            picked = _dedupe(stream for bucket in buckets for stream in bucket)
        return _expand_merged_video_variants(picked, candidates) if options.merge_video else picked
    if mode.startswith("best") and not heights:
        picked = _dedupe(stream for bucket in buckets for stream in _top_n(bucket, _best_count(mode), key=_video_sort_key))
        return _expand_merged_video_variants(picked, candidates) if options.merge_video else picked
    if heights:
        selected: list[StreamInfo] = []
        for bucket in buckets:
            for height in heights:
                matches = [stream for stream in bucket if _height(stream) == height]
                if matches:
                    selected.extend(_top_n(matches, _best_count(mode), key=_video_sort_key))
        picked = _dedupe(selected)
        return _expand_merged_video_variants(picked, candidates) if options.merge_video else picked
    picked = _dedupe(stream for bucket in buckets for stream in _top_n(bucket, 1, key=_video_sort_key))
    return _expand_merged_video_variants(picked, candidates) if options.merge_video else picked


def _select_audio(candidates: list[StreamInfo], options: SelectionOptions) -> list[StreamInfo]:
    expr = _parse_filter_expr(options.select_audio)
    candidates = _apply_common_expr(candidates, expr)
    candidates = _filter_language(candidates, options.audio_lang or expr.get("lang"))
    codec = options.audio_codec or expr.get("codec") or expr.get("codecs")
    legacy_type = options.audio_type or expr.get("type")
    if codec:
        candidates = _filter_audio_codec(candidates, codec)
    if legacy_type:
        candidates = _filter_audio_type(candidates, legacy_type)
    candidates = _filter_audio_profile(candidates, options.audio_profile or expr.get("profile"))
    candidates = _filter_channels(candidates, options.audio_channels or expr.get("channels"))
    candidates = _filter_bandwidth(candidates, expr)

    targets = _numbers(options.audio or expr.get("bw") or expr.get("bandwidth") or expr.get("bitrate"))
    mode = _mode(options.audio, expr, default="best")
    quality = (options.audio_quality or mode or "best").lower()
    if options.audio_selection == "all" or mode == "all":
        return candidates
    if targets:
        selected: list[StreamInfo] = []
        language_buckets = _language_buckets(candidates, options.audio_lang or expr.get("lang"))
        type_buckets = _audio_type_buckets(candidates, options.audio_type or expr.get("type"))
        buckets = _combine_buckets(candidates, language_buckets, type_buckets)
        for bucket in buckets:
            bucket = _prefer_ordinary_audio(bucket)
            for target in targets:
                closest = min(bucket, key=lambda stream: abs((_audio_kbps(stream) or 0) - target), default=None)
                if closest is not None:
                    selected.append(closest)
        return selected
    codec_priority = _tokens(options.audio_codec_priority)

    def sort_key(stream: StreamInfo):
        return _audio_sort_key(stream, codec_priority)
    if quality.startswith("best"):
        buckets = _language_buckets(candidates, options.audio_lang or expr.get("lang"))
        if not buckets:
            buckets = [candidates]
        selected: list[StreamInfo] = []
        for bucket in buckets:
            bucket = _prefer_ordinary_audio(bucket)
            selected.extend(_top_n(bucket, _best_count(mode), key=sort_key))
        return selected
    if quality.startswith("worst"):
        buckets = _language_buckets(candidates, options.audio_lang or expr.get("lang"))
        if not buckets:
            buckets = [candidates]
        selected = []
        for bucket in buckets:
            bucket = _prefer_ordinary_audio(bucket)
            selected.extend(_bottom_n(bucket, _best_count(mode), key=sort_key))
        return selected
    return _top_n(_prefer_ordinary_audio(candidates), 1, key=sort_key)


def _select_subtitle(
    candidates: list[StreamInfo],
    options: SelectionOptions,
    *,
    audio_selected: list[StreamInfo] | None = None,
    audio_candidates: list[StreamInfo] | None = None,
    audio_selection_attempted: bool = False,
) -> list[StreamInfo]:
    selected, _ = _select_subtitle_detailed(
        candidates,
        options,
        audio_selected=audio_selected,
        audio_candidates=audio_candidates,
        audio_selection_attempted=audio_selection_attempted,
    )
    return selected


def _select_subtitle_detailed(
    candidates: list[StreamInfo],
    options: SelectionOptions,
    *,
    audio_selected: list[StreamInfo] | None = None,
    audio_candidates: list[StreamInfo] | None = None,
    audio_selection_attempted: bool = False,
) -> tuple[list[StreamInfo], bool]:
    expr = _parse_filter_expr(options.select_subtitle)
    candidates = _apply_common_expr(candidates, expr)
    candidates = _filter_language(candidates, options.subtitle_lang or expr.get("lang"))
    candidates = _filter_subtitle_kind(candidates, options.subtitle_kind or expr.get("kind"))

    dub_mode = _normalize_dub_subtitles_mode(options.dub_subtitles or expr.get("dub"))
    had_pre_dub = bool(candidates)
    if dub_mode != "all":
        audio_expr = _parse_filter_expr(options.select_audio)
        requested_audio_langs = (
            options.audio_lang
            or audio_expr.get("lang")
            or options.dub_subtitle_langs
        )
        candidates = _filter_dub_subtitles(
            candidates,
            dub_mode,
            audio_selected=audio_selected or [],
            audio_candidates=audio_candidates or [],
            audio_selection_attempted=audio_selection_attempted,
            requested_audio_langs=requested_audio_langs,
        )
    dub_excluded_all = had_pre_dub and not candidates and dub_mode != "all"

    type_priority = [_normalize_subtitle_kind(tok) for tok in _tokens(options.subtitle_type_priority)]

    def sub_key(stream: StreamInfo):
        return _subtitle_sort_key(stream, type_priority)
    mode = (options.subtitle_selection or _mode(None, expr, default="all")).lower()
    if mode.startswith("best"):
        language_value = options.subtitle_lang or expr.get("lang")
        buckets = _language_buckets(candidates, language_value) if language_value else _language_buckets_by_language(candidates)
        if not buckets:
            buckets = [candidates]
        selected: list[StreamInfo] = []
        for bucket in buckets:
            selected.extend(_top_n(bucket, _best_count(mode), key=sub_key))
        return selected, dub_excluded_all
    return (sorted(candidates, key=sub_key, reverse=True) if type_priority else candidates), dub_excluded_all


def _parse_filter_expr(value: str | None) -> dict[str, str]:
    if not value:
        return {}
    value = value.strip()
    if value.lower() in {"best", "all"} or re.fullmatch(r"best\d+", value.lower()):
        return {"for": value.lower()}
    result: dict[str, str] = {}
    parts = re.split(r":(?=[A-Za-z_][A-Za-z0-9_-]*=)", value)
    for part in parts:
        if "=" not in part:
            result.setdefault("for", part.strip().lower())
            continue
        key, item_value = part.split("=", 1)
        result[key.strip().lower()] = item_value.strip().strip('"').strip("'")
    return result


def _apply_common_expr(candidates: list[StreamInfo], expr: dict[str, str]) -> list[StreamInfo]:
    role = expr.get("role")
    name = expr.get("name")
    group = expr.get("group") or expr.get("groupid")
    if role:
        candidates = [stream for stream in candidates if _regex_match(role, stream.role)]
    if name:
        candidates = [stream for stream in candidates if _regex_match(name, stream.name)]
    if group:
        candidates = [stream for stream in candidates if _regex_match(group, stream.group_id)]
    return candidates


def _filter_language(candidates: list[StreamInfo], value: str | None) -> list[StreamInfo]:
    values = _tokens(value)
    if not values:
        return candidates
    languages = [token for token in values if token != "original"]
    return [
        stream for stream in candidates
        if _language_matches(stream.language, languages)
        or ("original" in values and _original_stream(stream))
    ]


def _original_stream(stream: StreamInfo) -> bool:
    # Share the provider-marker interpretation with mux defaults. Import lazily:
    # those modules also use the language/ranking helpers from this module.
    if stream.media_type == "audio":
        from .mux_audio import original_audio

        return original_audio(stream)
    if stream.media_type in {"subtitle", "subtitles", "text"}:
        from .mux_subtitle import original_subtitle

        return original_subtitle(stream)
    return False


def _filter_video_range(candidates: list[StreamInfo], value: str | None) -> list[StreamInfo]:
    values = _tokens(value)
    if not values:
        return candidates
    return [stream for stream in candidates if any(_range_matches(stream, item) for item in values)]


def _filter_audio_type(candidates: list[StreamInfo], value: str | None) -> list[StreamInfo]:
    values = _tokens(value)
    if not values:
        return candidates
    return [stream for stream in candidates if any(_audio_type_matches(stream, item) for item in values)]


def _filter_audio_codec(candidates: list[StreamInfo], value: str | None) -> list[StreamInfo]:
    values = _tokens(value)
    if not values or "any" in values:
        return candidates
    return [stream for stream in candidates if any(_audio_codec_matches(stream, item) for item in values)]


def _filter_audio_profile(candidates: list[StreamInfo], value: str | None) -> list[StreamInfo]:
    values = _tokens(value)
    if not values or "any" in values:
        return candidates
    return [stream for stream in candidates if any(_audio_profile_matches(stream, item) for item in values)]


def _filter_channels(candidates: list[StreamInfo], value: str | None) -> list[StreamInfo]:
    values = _tokens(value)
    if not values or "any" in values:
        return candidates
    wanted = {_channel_count(number) for token in values for number in re.findall(r"\d+(?:\.\d+)?", token)}
    if not wanted:
        return candidates
    return [stream for stream in candidates if _channel_count(stream.channels) in wanted]


def _normalize_subtitle_kind(value: str) -> str:
    token = str(value or "").strip().lower().replace("-", "_")
    if token in {"dub", "dubbing", "dubtitle", "dubtitles", "dubbed"}:
        return "dub"
    return token


def _normalize_dub_subtitles_mode(value: str | None) -> str:
    token = str(value or "").strip().lower().replace("-", "_")
    if token in {"", "all", "include", "any"}:
        return "all"
    if token in {"audio", "audio_langs", "audio_only", "selected_audio", "match_audio"}:
        return "audio"
    if token in {"none", "exclude", "off", "false", "0"}:
        return "none"
    return "all"


def _language_compatible(left: str | None, right: str | None) -> bool:
    left_tag = _language_tag(left)
    right_tag = _language_tag(right)
    if not left_tag or left_tag == "und" or not right_tag or right_tag == "und":
        return False
    if left_tag == right_tag:
        return True
    if "-" not in left_tag and right_tag.partition("-")[0] == left_tag:
        return True
    if "-" not in right_tag and left_tag.partition("-")[0] == right_tag:
        return True
    return False


def _filter_dub_subtitles(
    candidates: list[StreamInfo],
    mode: str,
    *,
    audio_selected: list[StreamInfo],
    audio_candidates: list[StreamInfo],
    audio_selection_attempted: bool,
    requested_audio_langs: str | None,
) -> list[StreamInfo]:
    if mode == "all" or not candidates:
        return candidates
    if mode == "none":
        return [stream for stream in candidates if "dub" not in _subtitle_kinds(stream)]
    if mode != "audio":
        return candidates

    req_tokens = _tokens(requested_audio_langs)
    if audio_selected:
        # If the user requested a bare primary tag (e.g. "en" in "original,en")
        # and at least one selected audio track matched it (e.g. "en-US"),
        # allow sibling variants like "en-GB" dubbing subtitles while keeping
        # explicit regional requests (e.g. "es-419") strict.
        matched_bare_langs = [
            token
            for token in dict.fromkeys(req_tokens)
            if token not in {"original", "all", "any", "none", "*"}
            and "-" not in _language_tag(token)
            and any(_language_matches(aud.language, [token]) for aud in audio_selected)
        ]

        def _allowed_dub(stream: StreamInfo) -> bool:
            if any(_language_compatible(stream.language, aud.language) for aud in audio_selected):
                return True
            if matched_bare_langs and _language_matches(stream.language, matched_bare_langs):
                return True
            return False
    elif audio_selection_attempted and audio_candidates:
        def _allowed_dub(stream: StreamInfo) -> bool:
            return False
    else:
        if not req_tokens or any(tok in {"*", "all", "any"} for tok in req_tokens):
            return candidates
        explicit_langs = [
            tok for tok in req_tokens if tok not in {"original", "none", "all", "any"}
        ]
        original_audio_langs = [
            aud.language for aud in audio_candidates if _original_stream(aud)
        ]

        def _allowed_dub(stream: StreamInfo) -> bool:
            if explicit_langs and _language_matches(stream.language, explicit_langs):
                return True
            if "original" in req_tokens:
                if _original_stream(stream):
                    return True
                if any(_language_compatible(stream.language, lang) for lang in original_audio_langs):
                    return True
            return False

    return [
        stream
        for stream in candidates
        if "dub" not in _subtitle_kinds(stream) or _allowed_dub(stream)
    ]


def _filter_subtitle_kind(candidates: list[StreamInfo], value: str | None) -> list[StreamInfo]:
    raw_tokens = _tokens(value)
    if not raw_tokens:
        return candidates
    include: set[str] = set()
    exclude: set[str] = set()
    include_all = False
    for raw in raw_tokens:
        if raw.startswith(("-", "!")):
            norm = _normalize_subtitle_kind(raw[1:])
            if norm:
                exclude.add(norm)
        else:
            norm = _normalize_subtitle_kind(raw)
            if norm in {"all", "any"}:
                include_all = True
            elif norm:
                include.add(norm)
    if not include and not exclude:
        return candidates
    result: list[StreamInfo] = []
    for stream in candidates:
        kinds = _subtitle_kinds(stream)
        if exclude and (kinds & exclude):
            continue
        if include and not include_all and not (kinds & include):
            continue
        result.append(stream)
    return result


def _filter_codecs(candidates: list[StreamInfo], value: str | None) -> list[StreamInfo]:
    values = _tokens(value)
    if not values:
        return candidates
    return [stream for stream in candidates if any(_codec_matches(stream, item) for item in values)]


def _filter_bandwidth(candidates: list[StreamInfo], expr: dict[str, str]) -> list[StreamInfo]:
    minimum = _first_number(expr.get("bwmin") or expr.get("bandwidthmin"))
    maximum = _first_number(expr.get("bwmax") or expr.get("bandwidthmax"))
    if minimum is None and maximum is None:
        return candidates
    result = []
    for stream in candidates:
        kbps = _stream_kbps(stream)
        if kbps is None:
            continue
        if minimum is not None and kbps < minimum:
            continue
        if maximum is not None and kbps > maximum:
            continue
        result.append(stream)
    return result


def _tokens(value: str | None) -> list[str]:
    if not value:
        return []
    return [token.strip().lower() for token in re.split(r"[,|]", value) if token.strip()]


def _numbers(value: str | None) -> list[int]:
    if not value:
        return []
    lowered = value.lower()
    if lowered in {"best", "all"} or re.fullmatch(r"best\d+", lowered):
        return []
    return [int(match.group(0)) for match in re.finditer(r"\d+", value)]


def _first_number(value: str | None) -> int | None:
    numbers = _numbers(value)
    return numbers[0] if numbers else None


def _mode(raw_value: str | None, expr: dict[str, str], default: str) -> str:
    explicit = (expr.get("for") or "").lower()
    if explicit:
        return explicit
    if raw_value and raw_value.lower() in {"best", "all"}:
        return raw_value.lower()
    if raw_value and re.fullmatch(r"best\d+", raw_value.lower()):
        return raw_value.lower()
    return default


def _best_count(mode: str) -> int:
    match = re.fullmatch(r"best(\d+)", mode)
    return int(match.group(1)) if match else 1


def _top_n(candidates: list[StreamInfo], count: int, key) -> list[StreamInfo]:
    return sorted(candidates, key=key, reverse=True)[:count]


def _bottom_n(candidates: list[StreamInfo], count: int, key) -> list[StreamInfo]:
    return sorted(candidates, key=key)[:count]


def _height(stream: StreamInfo) -> int | None:
    if not stream.resolution or "x" not in stream.resolution:
        return None
    try:
        return int(stream.resolution.lower().split("x", 1)[1])
    except ValueError:
        return None


def _stream_kbps(stream: StreamInfo) -> int | None:
    if stream.bandwidth:
        return round(stream.bandwidth / 1000)
    return _audio_kbps(stream)


def _audio_kbps(stream: StreamInfo) -> int | None:
    if stream.bandwidth:
        return round(stream.bandwidth / 1000)
    blob = _stream_blob(stream)
    matches = [int(match.group(1)) for match in re.finditer(r"(?:audio|stereo|mono|aach|aacl|aac|ac-?3|ec-?3|eac-?3|ddp?|atm\d*)[-_]?(\d{2,4})", blob)]
    if matches:
        return max(matches)
    return None


def _video_sort_key(stream: StreamInfo):
    return (_height(stream) or 0, stream.bandwidth or 0, stream.frame_rate or 0)


def _audio_codec_priority_score(stream: StreamInfo, priority: list[str]) -> int:
    if not priority:
        return 0
    total = len(priority)
    for idx, token in enumerate(priority):
        norm = _normalize_audio_type(token)
        if norm == "atmos":
            if _audio_profile_matches(stream, "atmos"):
                return total - idx
        elif _audio_codec_matches(stream, "eac3" if norm == "ddplus" else "ac3" if norm == "dd" else norm):
            return total - idx
    return 0


def _audio_sort_key(stream: StreamInfo, codec_priority: list[str] | None = None):
    return (_audio_primary_score(stream), *_audio_quality_key(stream, codec_priority))


def _audio_quality_key(stream: StreamInfo, codec_priority: list[str] | None = None):
    """Compare renditions after a language/default policy has been applied."""
    return (
        _audio_codec_priority_score(stream, codec_priority or []),
        _channels(stream),
        _audio_kbps(stream) or 0,
        stream.bandwidth or 0,
    )


def _audio_primary_score(stream: StreamInfo) -> int:
    text = _stream_blob(stream).replace("_", " ").replace("-", " ")
    if re.search(r"\bsecondary\b", text) or "acont=secondary" in text:
        return 0
    if (
        re.search(r"\bprimary\b", text)
        or re.search(r"\bdefault\b", text)
        or "acont=primary" in text
        or _extra_bool(stream, "is_default")
        or _extra_bool(stream, "isDefault")
        or _extra_bool(stream, "default_track")
        or _extra_bool(stream, "default")
    ):
        return 2
    return 1


def _channels(stream: StreamInfo) -> float:
    if not stream.channels:
        return 0
    match = re.search(r"\d+(?:\.\d+)?", str(stream.channels))
    return float(match.group(0)) if match else 0


def _channel_count(value: str | float | int | None) -> float:
    """Normalize `5.1`/`7.1` layouts and numeric channel counts for matching."""
    if value is None:
        return 0
    try:
        number = float(re.search(r"\d+(?:\.\d+)?", str(value)).group(0))
    except (AttributeError, ValueError):
        return 0
    if number == 5.1:
        return 6
    if number == 7.1:
        return 8
    return number


def _extra_bool(stream: StreamInfo, key: str) -> bool:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    return _flag_is_true(extra.get(key))


def _flag_is_true(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def _language_matches(language: str | None, values: list[str]) -> bool:
    actual = _language_tag(language)
    primary = actual.partition("-")[0]
    # Only a primary-language request may accept variants. An explicit region,
    # script or provider suffix must not collapse to the shared primary tag.
    return any(
        target == "*" or actual == target or ("-" not in target and primary == target)
        for target in (_language_tag(value) for value in values)
    )


_LANGUAGE_ALIASES = {
    "eng": "en",
    "spa": "es",
    "esl": "es",
    "fra": "fr",
    "fre": "fr",
    "deu": "de",
    "ger": "de",
    "ita": "it",
    "por": "pt",
    "zho": "zh",
    "chi": "zh",
    "jpn": "ja",
    "kor": "ko",
    "rus": "ru",
    "ara": "ar",
    "hin": "hi",
}


def _language_tag(value: str | None) -> str:
    """Normalize aliases while preserving the complete language variant."""
    raw = str(value or "und").strip().replace("_", "-").casefold()
    primary, separator, suffix = raw.partition("-")
    return _LANGUAGE_ALIASES.get(primary, primary) + (separator + suffix if separator else "")


def _range_matches(stream: StreamInfo, value: str) -> bool:
    vivid = has_hdr_vivid_signal(stream.video_range)
    if is_hdr_vivid(value):
        return vivid
    value = value.lower().replace("_", "").replace("-", "")
    if vivid and value in {"hdr", "hdr10", "hdr10plus", "hdr10p", "hlg", "sdr"}:
        return value == "hdr"
    text = " ".join(filter(None, [stream.video_range, stream.codecs, stream.name, stream.group_id])).lower()
    normalized_text = text.replace("hdr10+", "hdr10plus").replace("_", "").replace("-", "")
    if value == "hdr":
        return any(item in normalized_text for item in ["hdr", "hdr10", "hdr10plus", "pq", "hlg", "dv", "dovi", "dolbyvision", "dvhe", "dvh1"])
    if value == "hdr10":
        return "hdr10" in normalized_text and "hdr10plus" not in normalized_text
    if value in {"hdr10plus", "hdr10p"}:
        return "hdr10plus" in normalized_text or "hdr10p" in normalized_text
    if value == "hlg":
        return "hlg" in normalized_text
    if value in {"dv", "dovi", "dolbyvision"}:
        return any(item in normalized_text for item in ["dv", "dovi", "dolbyvision", "dvhe", "dvh1"])
    if value == "sdr":
        return "sdr" in normalized_text or not any(item in normalized_text for item in ["hdr", "pq", "hlg", "dv", "dovi", "dolbyvision", "dvhe", "dvh1"])
    return value in normalized_text


def _audio_type_matches(stream: StreamInfo, value: str) -> bool:
    value = _normalize_audio_type(value)
    if value == "atmos":
        return _audio_profile_matches(stream, value)
    if value in {"aac", "ac3", "ac4", "dd", "ddplus", "eac3", "opus", "vorbis", "flac", "alac", "mp3"}:
        codec = "eac3" if value == "ddplus" else "ac3" if value in {"dd", "ac3"} else value
        return _audio_codec_matches(stream, codec)
    text = _stream_blob(stream)
    codec = (pretty_codec(stream.codecs, "audio") or stream.codecs or "").lower()
    if value == "atmos":
        return any(item in text for item in ["atmos", "joc"])
    if value in {"ddplus", "eac3"}:
        return any(item in text for item in ["ec-3", "eac3", "e-ac-3", "ddplus", "ddp"]) or codec == "e-ac-3"
    if value in {"dd", "ac3"}:
        return any(item in text for item in ["ac-3", "ac3", "dolby"]) or codec == "ac-3"
    if value == "aac":
        return "aac" in codec or "mp4a" in text or "aac" in text
    if value == "opus":
        return "opus" in text or "opus" in codec
    return value in text or value in codec


def _audio_codec_matches(stream: StreamInfo, value: str) -> bool:
    value = value.lower().replace("-", "").replace("_", "")
    codec = (pretty_codec(stream.codecs, "audio") or stream.codecs or "").lower().replace("-", "")
    text = " ".join(
        str(item or "").lower()
        for item in (stream.codecs, stream.name, stream.id, stream.group_id, stream.extra.get("audio_codec"))
    )
    aliases = {
        "aac": ("aac", "mp4a"),
        "ac3": ("ac3", "ac-3"),
        "ac4": ("ac4", "ac-4", "dac4"),
        "eac3": ("eac3", "ec3", "e-ac-3"),
        "opus": ("opus",),
        "vorbis": ("vorbis",),
        "flac": ("flac",),
        "alac": ("alac",),
        "mp3": ("mp3", "mpa"),
    }
    if value == "atmos":
        return False
    return value in codec or any(alias in text for alias in aliases.get(value, (value,)))


def _audio_profile_matches(stream: StreamInfo, value: str) -> bool:
    value = value.lower().replace("-", "").replace("_", "").replace(" ", "")
    if value in {"any", ""}:
        return True
    if value == "atmos":
        return _extra_bool(stream, "audio_atmos") or any(
            marker in _stream_blob(stream) for marker in ("atmos", "joc", "dolbydigitalplusatmos")
        )
    if value in {"original", "source"}:
        return _audio_variant(stream) == "original"
    if value in {"drc", "stablevolume", "stablevol"}:
        return _audio_variant(stream) == "drc"
    if value in {"voiceboost", "vb"}:
        return _audio_variant(stream) == "voiceboost"
    kinds = _audio_role_tokens(stream)
    # "Boosted Dialog" is an alternate mix, not ordinary Dialog/Main. Feature
    # filters such as Atmos remain independent of the audio role.
    if value in {"dialog", "dialogue", "main", "primary"} and not _ordinary_audio(stream):
        return False
    aliases = {
        "main": {"main", "primary", "default"},
        "primary": {"main", "primary", "default"},
        "description": {"audiodescription", "descriptive", "description"},
        "audiodescription": {"audiodescription", "descriptive", "description"},
        "commentary": {"commentary"},
        "dialog": {"dialog", "dialogue"},
        "dialogue": {"dialog", "dialogue"},
    }
    return bool(kinds & aliases.get(value, {value}))


def _audio_role_tokens(stream: StreamInfo) -> set[str]:
    text = _audio_role_text(stream).replace("-", " ").replace("_", " ")
    tokens = set(re.findall(r"[a-z0-9]+", text))
    compact = re.sub(r"[^a-z0-9]+", "", text)
    if "description" in compact or "descriptive" in compact or "audiodescription" in compact:
        tokens.add("audiodescription")
    if "commentary" in compact:
        tokens.add("commentary")
    if "dialog" in compact or "dialogue" in compact:
        tokens.add("dialog")
    if "primary" in tokens or "default" in tokens:
        tokens.add("main")
    return tokens


def _audio_role_text(stream: StreamInfo) -> str:
    # Use track metadata, not signed URL query strings or unrelated codecs.
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    fields = (
        "audio_role", "audio_profile", "audioTrackSubtype", "audio_track_subtype",
        "audioSubtype", "audioTrackType", "audioTrackId", "audio_variant",
    )
    values = [stream.role, stream.name, stream.group_id, stream.id]
    values.extend(extra.get(field) for field in fields)
    raw = extra.get("raw")
    if isinstance(raw, dict):
        values.extend(raw.get(field) for field in (*fields, "role", "name", "group_id"))
    return " ".join(str(value) for value in values if value).lower()


def _boosted_dialog_audio(stream: StreamInfo) -> bool:
    compact = re.sub(r"[^a-z0-9]+", "", _audio_role_text(stream))
    return any(marker in compact for marker in (
        "boosteddialog", "enhanceddialog", "dialogboost", "dialogueboost",
        "voiceboost", "speechboost", "enhancedspeechintelligibility",
        "enhancesspeechintelligibility",
    ))


def _audio_variant(stream: StreamInfo) -> str:
    """Classify direct metadata and exported raw flags with identical semantics."""
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    raw = extra.get("raw")
    layers = (extra, raw) if isinstance(raw, dict) else (extra,)
    compact = re.sub(r"[^a-z0-9]+", "", _audio_role_text(stream))
    if "voiceboost" in compact or any(_flag_is_true(layer.get(k)) for layer in layers for k in ("isVb", "is_voice_boosted")):
        return "voiceboost"
    if "stablevolume" in compact or "drc" in compact or any(
        _flag_is_true(layer.get(k)) for layer in layers for k in ("isDrc", "is_drc")
    ):
        return "drc"
    return "original"


def _processed_audio(stream: StreamInfo) -> bool:
    """Return True when ``stream`` is a DRC / Stable Volume / Voice Boost variant."""
    return _audio_variant(stream) != "original"


def _ordinary_audio(stream: StreamInfo) -> bool:
    roles = _audio_role_tokens(stream)
    return not (
        _boosted_dialog_audio(stream)
        or _processed_audio(stream)
        or roles & {"audiodescription", "commentary", "secondary"}
        or _audio_primary_score(stream) == 0
        or any(_extra_bool(stream, key) for key in ("descriptive", "description", "commentary", "audio_description"))
    )


def _prefer_ordinary_audio(candidates: list[StreamInfo]) -> list[StreamInfo]:
    # This is only a ranking preference, after hard filters and language
    # bucketing. Explicit alternate-role filters still work when no ordinary
    # mix remains. All matching returns earlier without this preference.
    ordinary = [stream for stream in candidates if _ordinary_audio(stream)]
    return ordinary or candidates


_DUB_SUBTITLE_RE = re.compile(
    r"\b(?:dubtitle|dubtitles|dubbing|dubbed)\b|\(\s*dub\s*\)|\[\s*dub\s*\]",
    re.IGNORECASE,
)


def _is_dub_subtitle(stream: StreamInfo) -> bool:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    raw = extra.get("raw")
    if _extra_bool(stream, "dub") or _extra_bool(stream, "dubtitle"):
        return True
    if isinstance(raw, dict) and (_flag_is_true(raw.get("dub")) or _flag_is_true(raw.get("dubtitle"))):
        return True
    declared_kind = _normalize_subtitle_kind(str(extra.get("subtitle_kind") or ""))
    if declared_kind == "dub":
        return True
    # Inspect descriptive metadata only (never stream.url, which can contain
    # CDN location codes like dub001 for Dublin).
    meta_text = " ".join(
        str(item or "")
        for item in (stream.id, stream.name, stream.role, stream.group_id, extra.get("characteristics"))
    ).replace("-", " ").replace("_", " ")
    return bool(_DUB_SUBTITLE_RE.search(meta_text))


def _subtitle_kinds(stream: StreamInfo) -> set[str]:
    extra = stream.extra if isinstance(stream.extra, dict) else {}
    text = _stream_blob(stream).replace("-", " ").replace("_", " ")
    compact = re.sub(r"[^a-z0-9]+", "", text)
    declared_kind = _normalize_subtitle_kind(str(extra.get("subtitle_kind") or ""))
    kinds: set[str] = set()
    if (
        _extra_bool(stream, "forced")
        or _extra_bool(stream, "forced_track")
        or declared_kind == "forced"
        or "forced" in compact
    ):
        kinds.add("forced")
    if (
        _extra_bool(stream, "sdh")
        or _extra_bool(stream, "cc")
        or _extra_bool(stream, "closed_captions")
        or declared_kind in {"sdh", "cc"}
        or (
            extra.get("sdh") is not False
            and (
                any(marker in compact for marker in ("sdh", "closedcaption", "hearingimpaired", "describesmusicandsound", "transcribesspokendialog"))
                or "accessibility" in str(extra.get("characteristics") or "").lower()
            )
        )
    ):
        kinds.add("sdh")
    if _is_dub_subtitle(stream):
        kinds.add("dub")
    if _extra_bool(stream, "commentary") or declared_kind == "commentary" or "commentary" in compact:
        kinds.add("commentary")
    if "audiodescription" in compact or "descriptive" in compact or declared_kind == "audio_description":
        kinds.add("audio_description")
    if not kinds:
        kinds.add("normal")
    return kinds


def _subtitle_sort_key(stream: StreamInfo, type_priority: list[str] | None = None):
    kinds = _subtitle_kinds(stream)
    if type_priority:
        total = len(type_priority)
        priority = max(
            (total - idx for idx, item in enumerate(type_priority) if item in kinds),
            default=0,
        )
    else:
        # Prefer a normal full subtitle when the user asks for one best track, then
        # forced, SDH/CC, dubbing and service-specific alternatives.
        priority = (
            5 if "normal" in kinds
            else 4 if "forced" in kinds
            else 3 if "sdh" in kinds
            else 2 if "dub" in kinds
            else 1
        )
    return (priority, _extra_bool(stream, "default"), stream.name or "")


def _video_merge_group(stream: StreamInfo) -> tuple[int, str, str]:
    height = _height(stream) or 0
    vrange = str(stream.video_range or "sdr").strip().lower()
    codec = (pretty_codec(stream.codecs, "video") or stream.codecs or "").strip().lower()
    return (height, vrange, codec)


def _expand_merged_video_variants(
    picked: list[StreamInfo],
    pool: list[StreamInfo],
) -> list[StreamInfo]:
    """Include distinct-language video variants sharing (resolution, range, codec)."""
    if not picked:
        return picked
    expanded: list[StreamInfo] = list(picked)
    for base in picked:
        group = _video_merge_group(base)
        base_lang = _language_tag(base.language)
        if not base_lang or base_lang == "und":
            continue
        by_lang: dict[str, list[StreamInfo]] = {}
        for cand in pool:
            if _video_merge_group(cand) != group:
                continue
            cand_lang = _language_tag(cand.language)
            if not cand_lang or cand_lang == "und" or cand_lang == base_lang:
                continue
            by_lang.setdefault(cand_lang, []).append(cand)
        for _lang, group_cands in sorted(by_lang.items()):
            best = max(group_cands, key=_video_sort_key)
            expanded.append(best)
    return _dedupe(expanded)


def _missing_required_languages(selected: list[StreamInfo], lang_expr: str | None) -> list[str]:
    tokens = _tokens(lang_expr)
    if not tokens:
        return []
    missing: list[str] = []
    for token in dict.fromkeys(tokens):
        if token in {"*", "all", "any", "none"}:
            continue
        if token == "original":
            if not any(_original_stream(stream) for stream in selected):
                missing.append("original")
        elif not any(_language_matches(stream.language, [token]) for stream in selected):
            missing.append(token)
    return missing


def _check_strict_requirements(
    options: SelectionOptions,
    *,
    video_selected: list[StreamInfo],
    audio_selected: list[StreamInfo],
    subtitle_selected: list[StreamInfo],
    already_unmatched: list[str],
) -> list[str]:
    missing: list[str] = []
    if options.require_video:
        if not video_selected and not any(item.startswith("video") for item in already_unmatched):
            missing.append(_video_constraint_text(options))
        else:
            v_expr = _parse_filter_expr(options.select_video)
            v_langs = _missing_required_languages(video_selected, options.video_lang or v_expr.get("lang"))
            if v_langs:
                missing.append(f"video (missing required language: {', '.join(v_langs)})")
    if options.require_audio:
        if not audio_selected and not any(item.startswith("audio") for item in already_unmatched):
            missing.append(_audio_constraint_text(options))
        else:
            a_expr = _parse_filter_expr(options.select_audio)
            a_langs = _missing_required_languages(audio_selected, options.audio_lang or a_expr.get("lang"))
            if a_langs:
                missing.append(f"audio (missing required language: {', '.join(a_langs)})")
    if options.require_subtitles:
        if not subtitle_selected and not any(item.startswith("subtitle") for item in already_unmatched):
            missing.append(_subtitle_constraint_text(options))
        else:
            s_expr = _parse_filter_expr(options.select_subtitle)
            s_langs = _missing_required_languages(subtitle_selected, options.subtitle_lang or s_expr.get("lang"))
            if s_langs:
                missing.append(f"subtitle (missing required language: {', '.join(s_langs)})")
    return missing


def _video_constraint_text(options: SelectionOptions) -> str:
    expr = _parse_filter_expr(options.select_video)
    bits = []
    quality = options.video or expr.get("res") or expr.get("height") or expr.get("for")
    language = options.video_lang or expr.get("lang")
    range_value = options.video_range or expr.get("range")
    if quality:
        bits.append(f"quality={quality}")
    if language:
        bits.append(f"language={language}")
    if range_value:
        bits.append(f"range={range_value}")
    return "video (" + ", ".join(bits or ["requested selection"]) + ")"


def _audio_constraint_text(options: SelectionOptions) -> str:
    expr = _parse_filter_expr(options.select_audio)
    bits = []
    language = options.audio_lang or expr.get("lang")
    codec = options.audio_codec or expr.get("codec") or expr.get("codecs") or options.audio_type or expr.get("type")
    profile = options.audio_profile or expr.get("profile")
    channels = options.audio_channels or expr.get("channels")
    if language:
        bits.append(f"language={language}")
    if codec:
        bits.append(f"codec={codec}")
    if profile:
        bits.append(f"profile={profile}")
    if channels:
        bits.append(f"channels={channels}")
    return "audio (" + ", ".join(bits or ["requested selection"]) + ")"


def _subtitle_constraint_text(options: SelectionOptions) -> str:
    expr = _parse_filter_expr(options.select_subtitle)
    bits = []
    language = options.subtitle_lang or expr.get("lang")
    kind = options.subtitle_kind or expr.get("kind")
    dub = _normalize_dub_subtitles_mode(options.dub_subtitles or expr.get("dub"))
    if language:
        bits.append(f"language={language}")
    if kind:
        bits.append(f"kind={kind}")
    if dub != "all":
        bits.append(f"dub={dub}")
    return "subtitle (" + ", ".join(bits or ["requested selection"]) + ")"


def _codec_matches(stream: StreamInfo, value: str) -> bool:
    value = value.lower()
    text = _stream_blob(stream)
    pretty = (pretty_codec(stream.codecs, stream.media_type) or "").lower()
    aliases = {
        "h264": ["h.264", "avc", "avc1", "avc3", "dva1", "dvav"],
        "avc": ["h.264", "avc", "avc1", "avc3", "dva1", "dvav"],
        "h265": ["h.265", "hevc", "hvc1", "hev1", "dvh1", "dvhe"],
        "hevc": ["h.265", "hevc", "hvc1", "hev1", "dvh1", "dvhe"],
        "av1": ["av1", "av01"],
        "vp9": ["vp9", "vp09"],
        "vp8": ["vp8", "vp08"],
        "h266": ["h.266", "h266", "vvc", "vvc1", "vvi1"],
        "vvc": ["h.266", "h266", "vvc", "vvc1", "vvi1"],
        "dv": ["dolby vision", "dvh1", "dvhe"],
    }
    return value in text or value in pretty or any(alias in text or alias in pretty for alias in aliases.get(value, []))


def _normalize_audio_type(value: str) -> str:
    value = value.lower().replace("-", "").replace("_", "")
    aliases = {
        "atoms": "atmos",
        "atmos": "atmos",
        "dd+": "ddplus",
        "ddp": "ddplus",
        "eac3": "eac3",
        "ec3": "eac3",
        "ddplus": "ddplus",
        "ac3": "ac3",
        "dd": "dd",
    }
    return aliases.get(value, value)


def _regex_match(pattern: str, value: str | None) -> bool:
    if value is None:
        return False
    try:
        return re.search(pattern, value, flags=re.IGNORECASE) is not None
    except re.error:
        return pattern.lower() in value.lower()


def _stream_blob(stream: StreamInfo) -> str:
    return " ".join(
        str(item)
        for item in [
            stream.id,
            stream.group_id,
            stream.name,
            stream.language,
            stream.role,
            stream.codecs,
            stream.channels,
            stream.extension,
            stream.video_range,
            stream.url,
        ]
        if item
    ).lower()


def _language_buckets(candidates: list[StreamInfo], value: str | None) -> list[list[StreamInfo]]:
    values = _tokens(value)
    if not values:
        return [candidates] if candidates else []
    languages = [token for token in values if token != "original"]
    buckets: list[list[StreamInfo]] = []
    for language in dict.fromkeys(values):
        if language == "original":
            # An explicit language already covers its original tracks. Rank
            # that union once, rather than selecting a second, weaker rendition.
            originals = [
                stream for stream in candidates
                if _original_stream(stream) and not _language_matches(stream.language, languages)
            ]
            buckets.extend(_language_buckets_by_language(originals))
            continue
        bucket = [stream for stream in candidates if _language_matches(stream.language, [language])]
        if bucket:
            buckets.append(bucket)
    return buckets


def _language_buckets_by_language(candidates: list[StreamInfo]) -> list[list[StreamInfo]]:
    buckets: dict[str, list[StreamInfo]] = {}
    for stream in candidates:
        key = _language_tag(stream.language)
        buckets.setdefault(key, []).append(stream)
    return list(buckets.values())


def _audio_type_buckets(candidates: list[StreamInfo], value: str | None) -> list[list[StreamInfo]]:
    values = _tokens(value)
    if not values:
        return [candidates] if candidates else []
    buckets: list[list[StreamInfo]] = []
    for audio_type in values:
        bucket = [stream for stream in candidates if _audio_type_matches(stream, audio_type)]
        if bucket:
            buckets.append(bucket)
    return buckets


def _combine_buckets(candidates: list[StreamInfo], *bucket_groups: list[list[StreamInfo]]) -> list[list[StreamInfo]]:
    active = [group for group in bucket_groups if group]
    if not active:
        return [candidates] if candidates else []
    buckets = active[0]
    for group in active[1:]:
        next_buckets: list[list[StreamInfo]] = []
        for left in buckets:
            left_ids = {id(stream) for stream in left}
            for right in group:
                intersection = [stream for stream in right if id(stream) in left_ids]
                if intersection:
                    next_buckets.append(intersection)
        buckets = next_buckets
    return buckets


def _dedupe(streams: Iterable[StreamInfo]) -> list[StreamInfo]:
    result: list[StreamInfo] = []
    seen: set[tuple[str, str]] = set()
    for stream in streams:
        # One muxed source can expose independent video and audio projections.
        key = (stream.media_type, stream.url or f"{stream.id}:{stream.group_id}:{stream.language}:{stream.bandwidth}")
        if key in seen:
            continue
        seen.add(key)
        result.append(stream)
    return result
