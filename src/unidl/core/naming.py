"""Output naming.

One implementation of the convention used by legacy integrations:
``Title.S01E02.Episode.Title`` / ``Title.YEAR``. Previously this was copy-pasted
per script with slight drift.

The name is built in two halves, because the two halves are known at different
times:

* the **title** half, from the :class:`~unidl.core.titles.Title` alone, as soon as
  a service resolves one. That is what pickers, queue rows and logs show.
* the **release** half, from the tracks that were actually chosen, which is not
  known until the manifest has been read and the selection has settled:
  ``.1080p.SERVICE.WEB-DL.DDP5.1.Atmos.DV-GROUP``

Ordering follows the scene convention that unshackle's default template spells
out—quality, platform, source, audio, Atmos and picture range—so a file named here
reads the same way as one named there.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime

from . import template
from .titles import Title, TitleKind

_MULTI_DOT = re.compile(r"\.{2,}")
_TITLE_DASH = re.compile(r"[-\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d]")

#: What the release name says about where the file came from. Always this: every
#: manifest here is a streaming service's own.
SOURCE = "WEB-DL"

#: The kinds that get a release half. A live capture is named for when it was
#: taken and an audio track for its artist and album; neither is a scene release,
#: and bolting the vocabulary onto them would only make the names longer.
RELEASE_KINDS = (TitleKind.MOVIE, TitleKind.EPISODE, TitleKind.EVENT)

#: How UniDL's normalised range names are written into a file name. SDR is
#: deliberately absent: the convention is to say nothing when there is nothing
#: unusual about the picture, and "SDR" on the overwhelming majority of files is
#: noise. Matches unshackle's DYNAMIC_RANGE_MAP.
RANGE_TAGS = {
    "EDR": "EDR",
    "HDR VIVID": "HDRVivid",
    "DV": "DV",
    "HDR10+": "HDR10P",
    "HDR10": "HDR",
    "HDR": "HDR",
    "HLG": "HLG",
}

#: Audio names use release vocabulary rather than the labels drawn by UniDL's
#: track picker. In particular, E-AC-3 is DDP and AC-3 is DD in a file name.
_AUDIO_CODEC_TAGS = {
    "AAC": "AAC",
    "HE-AAC": "AAC",
    "AC-3": "DD",
    "E-AC-3": "DDP",
    "E-AC-3 ATMOS": "DDP",
    "DTS": "DTS",
    "DTS-HD": "DTS-HD",
    "DTS:X": "DTSX",
    "OPUS": "OPUS",
    "FLAC": "FLAC",
    "MP3": "MP3",
    "TRUEHD": "TrueHD",
}

#: Used only to break ties between selected tracks with the same channel layout.
#: The chosen track must come from the user's final selection; this never reaches
#: into the unselected manifest inventory looking for a nicer name.
_AUDIO_CODEC_ORDER = {
    "MP3": 10,
    "AAC": 20,
    "OPUS": 25,
    "DD": 30,
    "DTS": 35,
    "DDP": 40,
    "AC4": 45,
    "DTS-HD": 50,
    "FLAC": 55,
    "TrueHD": 60,
    "MPEGH": 60,
    "DTSX": 65,
}

#: Strongest first. With several video tracks chosen, the file is named for the
#: best thing in it, the same way it is named for the highest resolution.
_RANGE_ORDER = ("DV", "HDR VIVID", "HDR10+", "HDR10", "HDR", "HLG", "EDR", "SDR")

#: Frames that are named for their short edge: the everyday shapes, and the
#: portrait flips of them. Anything else is scope, and gets the treatment below.
_PLAIN_RATIOS = (16 / 9, 4 / 3, 9 / 16, 3 / 4)
_RATIO_TOLERANCE = 0.02

#: What a scope frame's width is rounded to before its release height is worked
#: out. 1620 and 1080 are here because a few services deliver a horizontally
#: scaled master. Same widths and the same tolerance unshackle uses, plus the two
#: DCI widths (4096, 2048) that turn up here and that unshackle's list misses -
#: without them a 2048x858 master is named 1152p, which is not a release anyone
#: names.
_STANDARD_WIDTHS = {
    4096: 3840,
    3840: 3840,
    2560: 2560,
    2048: 1920,
    1920: 1920,
    1620: 1920,
    1280: 1280,
    1080: 1280,
}
_WIDTH_TOLERANCE = 50

#: Heights that are a release in their own right, whatever the frame around them
#: is, and how far off one a height may be and still count as it - encoders pad
#: 1080 to 1088 for macroblock alignment, and that is not a 1088p release.
_STANDARD_HEIGHTS = (2160, 1440, 1080, 720, 576, 480, 360)
_HEIGHT_TOLERANCE = 10


_ASCII_LATIN_MAP: dict[str, str] = {
    "ß": "ss",
    "ẞ": "SS",
    "Æ": "AE",
    "æ": "ae",
    "Œ": "OE",
    "œ": "oe",
    "Ø": "O",
    "ø": "o",
    "Ð": "D",
    "ð": "d",
    "Đ": "D",
    "đ": "d",
    "Ł": "L",
    "ł": "l",
    "Þ": "Th",
    "þ": "th",
    "–": "-",
    "—": "-",
    "―": "-",
    "‘": "'",
    "’": "'",
    "“": '"',
    "”": '"',
    "…": "...",
    "・": ".",
    "·": ".",
    "　": " ",
}


def _transliterate_ascii(text: str) -> str:
    """Fold Latin accents and fullwidth punctuation to ASCII consistently.

    Uses ``anyascii`` or ``unidecode`` if installed. Otherwise folds Latin
    diacritics/ligatures and fullwidth ASCII punctuation while preserving
    non-Latin scripts (including Thai vowel/tone marks and CJK characters)
    intact so mixed titles never drop characters inconsistently or collapse
    to empty filenames.
    """
    if not text:
        return ""
    for mod_name, fn_name in (("anyascii", "anyascii"), ("unidecode", "unidecode")):
        try:
            mod = __import__(mod_name)
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                rendered = str(fn(text))
                if rendered.strip():
                    return rendered
        except ImportError:
            continue

    composed = unicodedata.normalize("NFC", text)
    out: list[str] = []
    for ch in composed:
        if ch.isascii():
            out.append(ch)
            continue
        mapped = _ASCII_LATIN_MAP.get(ch)
        if mapped is not None:
            out.append(mapped)
            continue
        if unicodedata.category(ch) == "Mn" and out and out[-1].isascii() and out[-1].isalpha():
            continue
        decomposed = unicodedata.normalize("NFKD", ch)
        ascii_parts = "".join(part for part in decomposed if part.isascii())
        if ascii_parts:
            out.append(ascii_parts)
        else:
            out.append(ch)
    return "".join(out)


def clean_part(value: object, *, unicode_filenames: bool = True) -> str:
    text = str(value or "")
    if not unicode_filenames:
        text = _transliterate_ascii(text)
    text = text.replace("&", "and")
    text = text.replace("'", "").replace('"', "").replace("’", "")
    text = _TITLE_DASH.sub(".", text)
    for char in (":", " ", "/", "\\", ",", "?", "!", "|", "*", "<", ">"):
        text = text.replace(char, ".")
    text = _MULTI_DOT.sub(".", text)
    return text.strip(".")


def _clean_air_date(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    match = re.search(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", text)
    if match:
        y, m, d = match.groups()
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    return clean_part(text)


def format_title(
    name: str,
    *,
    year: str | None = None,
    season: int | None = None,
    episode: int | None = None,
    episode_name: str | None = None,
    air_date: str | None = None,
    separator: str = ".",
    unicode_filenames: bool = True,
) -> str:
    base = _styled_part(name, separator, unicode_filenames=unicode_filenames)
    has_season = season is not None
    season_number = int(season or 0)
    episode_number = int(episode or 0)
    clean_date = _clean_air_date(air_date)

    if episode_number > 0:
        tag = (
            f"S{season_number:02d}E{episode_number:02d}"
            if has_season
            else f"E{episode_number:02d}"
        )
        if episode_name:
            return separator.join((base, tag, _styled_part(episode_name, separator, unicode_filenames=unicode_filenames)))
        return separator.join((base, tag))
    if clean_date:
        if episode_name:
            return separator.join((base, clean_date, _styled_part(episode_name, separator, unicode_filenames=unicode_filenames)))
        return separator.join((base, clean_date))
    if episode_name:
        combined = separator.join((base, _styled_part(episode_name, separator, unicode_filenames=unicode_filenames)))
        return separator.join((combined, str(year))) if year else combined
    if year:
        return separator.join((base, str(year)))
    return base


#: The shape of each kind of name, as a template the user can change. These are
#: exactly what the code used to do, written down: an episode is
#: ``Show.S01E02.Episode.Title``, a film is ``Film.2024``. The release half lives in
#: its own template below, because it is worked out later - after the tracks are
#: known - and the two halves are appended, not rendered together.
TITLE_TEMPLATES = {
    "episode": "{title}.{season_episode}.{episode_name?}",
    "extra": "{title}.{season_episode?}.{episode_name?}",
    "movie": "{title}.{year?}",
    "sports": "{league?}.{date?}.{title}.{session?}",
    "live": "{channel?}.{title?}.{date}.{time}",
}
#: ``.1080p.SERVICE.WEB-DL.DDP5.1.Atmos.H.265.DV-GROUP``. The order is unshackle's,
#: and the whole reason this is a setting is that the order is a preference:
#: put ``{range?}`` before ``{platform}`` here and every later name follows.
RELEASE_TEMPLATE = (
    "{quality?}.{platform?}.{source}.{audio_full?}.{atmos?}.{video?}.{range?}.{three_d?}-{tag?}"
)

# Common filename layouts. The templates remain editable, but these presets make
# the usual scene, readable-space, and mixed hyphen forms available directly in
# the Files & naming manager.
NAME_STYLES = {
    "dot": {
        "label": "Dots (scene)",
        "word_separator": ".",
        "section_separator": ".",
        "release_separator": ".",
        "release_prefix": ".",
    },
    "space": {
        "label": "Spaces",
        "word_separator": " ",
        "section_separator": " ",
        "release_separator": " ",
        "release_prefix": " ",
    },
    "hyphen": {
        "label": "Hyphens between sections",
        "word_separator": " ",
        "section_separator": "-",
        "release_separator": "-",
        "release_prefix": "-",
    },
}
DEFAULT_NAME_STYLE = "dot"


def name_style_options() -> list[tuple[str, str]]:
    """Return stable values and labels for the filename-style picker."""
    return [(key, str(value["label"])) for key, value in NAME_STYLES.items()]


def _name_style(value: object) -> dict[str, str]:
    return NAME_STYLES.get(str(value or DEFAULT_NAME_STYLE), NAME_STYLES[DEFAULT_NAME_STYLE])


def _styled_template(value: str, separator: str) -> str:
    """Apply a style to literal dot separators in a user template."""
    return str(value or "").replace(".", separator)


def _styled_part(value: object, separator: str, *, unicode_filenames: bool = True) -> str:
    return clean_part(value, unicode_filenames=unicode_filenames).replace(".", separator)

#: What a title template may say. Kept as a set so the settings screen can tell the
#: user what is available instead of letting a typo through to a file name.
TITLE_FIELDS = frozenset(
    {"title", "year", "season", "episode", "season_episode", "episode_name", "air_date", "edition"}
)
SPORTS_FIELDS = frozenset(
    {"league", "date", "year", "title", "session", "round", "season_episode", "edition", "service"}
)
LIVE_FIELDS = frozenset(
    {"channel", "title", "date", "time", "time_sec", "datetime", "mode", "service"}
)
#: and what the release half may say
RELEASE_FIELDS = frozenset(
    {
        "quality",
        "fps",
        "platform",
        "source",
        "audio",
        "audio_channels",
        "audio_full",
        "atmos",
        "video",
        "range",
        "three_d",
        "edition",
        "repack",
        "lang_tag",
        "tag",
    }
)


def title_fields(
    title: Title,
    *,
    separator: str = ".",
    unicode_filenames: bool = True,
) -> dict[str, str]:
    """What a title template can be filled in with."""
    season = int(title.season or 0)
    episode = int(title.episode or 0)
    air_date = _clean_air_date(getattr(title, "air_date", None))
    if episode > 0:
        tag = f"S{season:02d}E{episode:02d}" if title.season is not None else f"E{episode:02d}"
    elif air_date:
        tag = air_date
    else:
        tag = ""
    edition = getattr(title, "edition", None)
    return {
        "title": _styled_part(title.name, separator, unicode_filenames=unicode_filenames),
        "year": str(title.year or ""),
        "season": f"{season:02d}" if title.season is not None else "",
        "episode": f"{episode:02d}" if episode else "",
        "season_episode": tag,
        "air_date": air_date,
        "edition": _styled_part(edition, separator, unicode_filenames=unicode_filenames) if edition else "",
        "episode_name": _styled_part(title.episode_name, separator, unicode_filenames=unicode_filenames) if title.episode_name else "",
    }


def extra_fields(
    title: Title,
    *,
    separator: str = ".",
    unicode_filenames: bool = True,
) -> dict[str, str]:
    """Structured fields for ``TitleKind.EXTRA`` / ``TitleKind.CLIP``."""
    fields = title_fields(title, separator=separator, unicode_filenames=unicode_filenames)
    if not fields["season_episode"] and title.season is not None and int(title.season) > 0:
        fields["season_episode"] = f"S{int(title.season):02d}"
    raw_base = str(title.name or "").strip()
    raw_ep = str(title.episode_name or "").strip()
    if raw_base and raw_ep:
        if raw_ep.casefold() == raw_base.casefold():
            fields["episode_name"] = ""
        elif raw_ep.casefold().startswith(raw_base.casefold()):
            tail = raw_ep[len(raw_base):]
            stripped = re.sub(r"^\s*[:.\-–—|·/\\]+\s*", "", tail)
            if stripped != tail:
                fields["episode_name"] = _styled_part(stripped, separator, unicode_filenames=unicode_filenames)
    return fields


def sports_fields(
    title: Title,
    *,
    separator: str = ".",
    unicode_filenames: bool = True,
) -> dict[str, str]:
    """Structured fields for ``TitleKind.EVENT`` (sports / live-event VOD)."""
    season = int(title.season or 0)
    episode = int(title.episode or 0)
    raw_date = _clean_air_date(getattr(title, "air_date", None))
    if not raw_date and title.starts_at is not None:
        raw_date = title.starts_at.strftime("%Y-%m-%d")
    styled_title = _styled_part(title.name, separator, unicode_filenames=unicode_filenames)
    title_fold = styled_title.casefold()

    raw_league = str(getattr(title, "league", None) or "").strip()
    styled_league = _styled_part(raw_league, separator, unicode_filenames=unicode_filenames) if raw_league else ""
    if styled_league and title_fold.startswith(styled_league.casefold()):
        styled_league = ""

    date_val = raw_date if (raw_date and raw_date not in title.name) else ""
    raw_year = str(title.year or (raw_date[:4] if raw_date else "") or "").strip()
    year_val = raw_year if (raw_year and raw_year not in title.name) else ""

    raw_session = str(title.episode_name or "").strip()
    styled_session = _styled_part(raw_session, separator, unicode_filenames=unicode_filenames) if raw_session else ""
    if styled_session and styled_session.casefold() == title_fold:
        styled_session = ""

    if episode > 0:
        se_tag = f"S{season:02d}E{episode:02d}" if title.season is not None else f"E{episode:02d}"
        round_tag = f"R{episode:02d}"
    elif raw_date:
        se_tag = raw_date
        round_tag = ""
    else:
        se_tag = ""
        round_tag = ""

    edition = getattr(title, "edition", None)
    service = str(title.service or "").strip().upper()
    return {
        "league": styled_league,
        "date": date_val,
        "year": year_val,
        "title": styled_title,
        "session": styled_session,
        "round": round_tag,
        "season_episode": se_tag,
        "edition": _styled_part(edition, separator, unicode_filenames=unicode_filenames) if edition else "",
        "service": _styled_part(service, separator, unicode_filenames=unicode_filenames) if service else "",
    }


def live_fields(
    title: Title,
    *,
    separator: str = ".",
    unicode_filenames: bool = True,
    now: datetime | None = None,
    live_mode: str = "",
) -> dict[str, str]:
    """Structured fields for live channel / program / station recordings."""
    raw_channel = str(title.channel or "").strip()
    if not raw_channel and title.kind in (TitleKind.CHANNEL, TitleKind.STATION):
        raw_channel = str(title.name or "").strip()
    styled_channel = _styled_part(raw_channel, separator, unicode_filenames=unicode_filenames) if raw_channel else ""

    raw_name = str(title.name or "").strip()
    raw_ep = str(title.episode_name or "").strip()
    styled_name = _styled_part(raw_name, separator, unicode_filenames=unicode_filenames) if raw_name else ""
    styled_ep = _styled_part(raw_ep, separator, unicode_filenames=unicode_filenames) if raw_ep else ""
    if styled_channel and styled_name.casefold() == styled_channel.casefold():
        styled_name = ""
    if styled_channel and styled_ep.casefold() == styled_channel.casefold():
        styled_ep = ""
    if styled_name and styled_ep:
        if styled_ep.casefold() == styled_name.casefold():
            styled_title = styled_name
        elif styled_ep.casefold().startswith(styled_name.casefold()):
            styled_title = styled_ep
        else:
            styled_title = separator.join((styled_name, styled_ep))
    else:
        styled_title = styled_name or styled_ep

    when = title.starts_at or now or datetime.now().astimezone()
    data_mode = title.data.get("live_mode") if isinstance(title.data, dict) else ""
    mode_norm = str(live_mode or data_mode or "").strip().lower()
    mode_tag = "DVR" if mode_norm in {"vod", "dvr", "replay", "catchup"} else "LIVE"
    service = str(title.service or "").strip().upper()
    return {
        "channel": styled_channel,
        "title": styled_title,
        "date": when.strftime("%Y-%m-%d"),
        "time": when.strftime("%H-%M"),
        "time_sec": when.strftime("%H-%M-%S"),
        "datetime": when.strftime("%Y%m%d_%H%M%S"),
        "mode": mode_tag,
        "service": _styled_part(service, separator, unicode_filenames=unicode_filenames) if service else "",
    }


def save_name_for(
    title: Title,
    templates: dict[str, str] | None = None,
    *,
    unicode_filenames: bool | None = None,
    now: datetime | None = None,
) -> str:
    """Build the ``--save-name`` UniDL will use."""
    tpl = templates or {}
    if unicode_filenames is None:
        raw_uni = tpl.get("unicode_filenames")
        unicode_filenames = True if raw_uni is None else bool(raw_uni)
    style = _name_style(tpl.get("style"))
    section_separator = style["section_separator"]
    word_separator = style["word_separator"]
    if title.kind in (TitleKind.CHANNEL, TitleKind.PROGRAM, TitleKind.STATION):
        wanted_live = str(tpl.get("live") or "").strip()
        if wanted_live:
            fields = live_fields(
                title,
                separator=word_separator,
                unicode_filenames=unicode_filenames,
                now=now,
                live_mode=str(tpl.get("live_mode") or ""),
            )
            rendered = template.render(_styled_template(wanted_live, section_separator), fields)
            if rendered:
                return rendered
        parts = [_styled_part(title.channel or title.name, word_separator, unicode_filenames=unicode_filenames)]
        if title.kind in (TitleKind.PROGRAM, TitleKind.STATION) and title.episode_name:
            parts.append(_styled_part(title.episode_name, word_separator, unicode_filenames=unicode_filenames))
        if title.starts_at:
            parts.append(title.starts_at.strftime("%Y%m%d_%H%M%S"))
        return section_separator.join(p for p in parts if p)

    if title.kind is TitleKind.TRACK:
        # The release date belongs in audio metadata, not in its file name.  In
        # particular, it is not a film year and audio services often group
        # several distinct episodes under the same date.
        return format_title(
            title.name,
            episode_name=title.episode_name,
            separator=section_separator,
            unicode_filenames=unicode_filenames,
        )

    if title.kind is TitleKind.EVENT:
        fields = sports_fields(title, separator=word_separator, unicode_filenames=unicode_filenames)
        wanted_sports = str(tpl.get("sports") or TITLE_TEMPLATES["sports"]).strip()
        if wanted_sports:
            rendered = template.render(_styled_template(wanted_sports, section_separator), fields)
            if rendered:
                return rendered
        return format_title(
            title.name,
            year=title.year,
            episode_name=title.episode_name,
            air_date=getattr(title, "air_date", None),
            separator=section_separator,
            unicode_filenames=unicode_filenames,
        )

    if title.kind in (TitleKind.EXTRA, TitleKind.CLIP):
        extra = extra_fields(title, separator=word_separator, unicode_filenames=unicode_filenames)
        has_extra_detail = bool(extra["episode_name"] or extra["season_episode"])
        wanted_extra = str(tpl.get("extra") or "").strip()
        if wanted_extra and (has_extra_detail or wanted_extra != TITLE_TEMPLATES["extra"]):
            rendered = template.render(_styled_template(wanted_extra, section_separator), extra)
            if rendered:
                return rendered
        if has_extra_detail:
            rendered = template.render(
                _styled_template(TITLE_TEMPLATES["extra"], section_separator),
                extra,
            )
            if rendered:
                return rendered
        wanted_movie = str(tpl.get("movie") or "").strip()
        if wanted_movie:
            rendered = template.render(_styled_template(wanted_movie, section_separator), extra)
            if rendered:
                return rendered
        return format_title(
            title.name,
            year=title.year,
            separator=section_separator,
            unicode_filenames=unicode_filenames,
        )

    fields = title_fields(title, separator=word_separator, unicode_filenames=unicode_filenames)
    # An episode can legitimately have no supplied number: sport, news and TV
    # specials still need the episode template so their supplied subtitle is not
    # discarded in favour of the film template.
    template_kind = "episode" if title.kind is TitleKind.EPISODE else "movie"
    wanted = tpl.get(template_kind, "")
    if wanted:
        rendered = template.render(_styled_template(wanted, section_separator), fields)
        if rendered:
            return rendered
        # a template that renders to nothing is a template with a mistake in it, and
        # a nameless file is worse than an unfashionable name: fall through
    return format_title(
        title.name,
        year=title.year,
        season=title.season,
        episode=title.episode,
        episode_name=title.episode_name,
        air_date=getattr(title, "air_date", None),
        separator=section_separator,
        unicode_filenames=unicode_filenames,
    )


# --------------------------------------------------------------------- release


def _dimensions(resolution: object) -> tuple[int, int]:
    """``"1920x1080"`` as ``(width, height)``, or ``(0, 0)``."""
    match = re.search(r"(\d{2,5})\s*[x×]\s*(\d{2,5})", str(resolution or ""))
    if not match:
        return 0, 0
    return int(match.group(1)), int(match.group(2))


def _nearest_standard(height: int) -> int:
    """``height`` rounded to a standard one if it is within a hair of it."""
    return next(
        (
            edge
            for edge in _STANDARD_HEIGHTS
            if abs(height - edge) <= _HEIGHT_TOLERANCE
        ),
        height,
    )


def _release_height(width: int, height: int) -> int:
    """Which release a ``width x height`` frame is, in scan lines.

    The short edge for the everyday shapes - 640x480 is a 480p release, and so is
    a vertical 480x640. For scope it is the *width* that says which release this
    is, because a 2.39:1 film is letterboxed into a standard frame and naming it
    800p would describe the letterbox rather than the master.
    """
    if not width or not height:
        return height or width
    ratio = width / height
    if any(abs(ratio - plain) <= _RATIO_TOLERANCE for plain in _PLAIN_RATIOS):
        return _nearest_standard(min(width, height))
    snapped = next(
        (
            value
            for edge, value in _STANDARD_WIDTHS.items()
            if abs(width - edge) <= _WIDTH_TOLERANCE
        ),
        width,
    )
    guess = int(max(snapped, height) * 9 / 16)
    if height in _STANDARD_HEIGHTS or abs(guess - height) <= _HEIGHT_TOLERANCE:
        return height
    return guess


def quality_of(streams: object) -> str:
    """``"1080p"`` for the best video track among ``streams``, or ``""``.

    Always progressive: a manifest does not report scan type, and interlaced
    content does not reach a browser player.
    """
    best = 0
    for stream in streams or ():
        if getattr(stream, "media_type", "") != "video":
            continue
        width, height = _dimensions(getattr(stream, "resolution", ""))
        if not height:
            continue
        best = max(best, _release_height(width, height))
    return f"{best}p" if best else ""


def fps_of(streams: object) -> str:
    """``"50fps"`` / ``"60fps"`` / ``"24fps"`` for the highest-ranked selected video track."""
    best_score = (-1, -1.0, -1)
    best_fps = 0.0
    for stream in streams or ():
        if getattr(stream, "media_type", "") != "video":
            continue
        raw = getattr(stream, "frame_rate", None)
        if not raw:
            extra = getattr(stream, "extra", {})
            if isinstance(extra, dict):
                raw = extra.get("frame_rate") or extra.get("fps")
        try:
            fps = float(raw or 0.0)
        except (TypeError, ValueError):
            continue
        if fps <= 0:
            continue
        width, height = _dimensions(getattr(stream, "resolution", ""))
        score = (_release_height(width, height), fps, int(getattr(stream, "bandwidth", 0) or 0))
        if score > best_score:
            best_score = score
            best_fps = fps
    if best_fps <= 0:
        return ""
    for nominal in (24, 25, 30, 48, 50, 60, 100, 120):
        if abs(best_fps - nominal) <= 0.25:
            return f"{nominal}fps"
    return f"{int(round(best_fps))}fps"


def range_of(streams: object) -> str:
    """Release tag for the selected video ranges, or an empty string.

    Empty for SDR, and empty when the manifest did not say - an absent tag reads
    as "nothing unusual", which is the right answer in both cases.
    """
    found = {
        str(getattr(stream, "video_range", "") or "").strip().upper()
        for stream in streams or ()
        if getattr(stream, "media_type", "") == "video"
    }
    from ..downloader.video_range import is_hdr_vivid

    if any(is_hdr_vivid(value) for value in found):
        found.add("HDR VIVID")
    for name in _RANGE_ORDER:
        if name in found:
            return RANGE_TAGS.get(name, "")
    return ""


def _audio_is_atmos(stream: object) -> bool:
    extra = getattr(stream, "extra", {})
    extra = extra if isinstance(extra, dict) else {}
    explicit = extra.get("audio_atmos")
    if isinstance(explicit, str):
        if explicit.strip().lower() in {"1", "true", "yes", "on"}:
            return True
    elif explicit:
        return True
    text = " ".join(
        str(value or "")
        for value in (
            getattr(stream, "codecs", ""),
            getattr(stream, "name", ""),
            getattr(stream, "group_id", ""),
            getattr(stream, "role", ""),
            extra.get("channels_raw"),
            extra.get("audio_type"),
            extra.get("profile"),
        )
    ).lower()
    return any(marker in text for marker in ("atmos", "joc", "atm3"))


def _audio_codec(stream: object) -> str:
    raw = str(getattr(stream, "codecs", "") or "").strip(" ,")
    if getattr(stream, "media_type", "") == "video":
        # A muxed flag proves audio exists, not what it is encoded as.
        # Inspect individual declared codecs so a video codec or an unknown
        # token cannot become the audio part of the release name.
        for token in raw.split(","):
            codec = _audio_codec_tag(token.strip())
            if codec in _AUDIO_CODEC_ORDER or codec in {"ALAC", "VORBIS", "PCM", "AUDIO.VIVID"}:
                return codec
        return ""
    return _audio_codec_tag(raw)


def _audio_codec_tag(raw: str) -> str:
    from unidl.downloader.utils import pretty_codec

    label = str(pretty_codec(raw, "audio") or raw.split(",", 1)[0] or "").strip()
    upper = label.upper()
    if "TRUEHD" in upper or upper.startswith(("MLP", "MLPA")):
        return "TrueHD"
    if upper.startswith(("MPEG-H", "MPEGH", "MHM1", "MHA1")):
        return "MPEGH"
    if upper.startswith("AC-4"):
        return "AC4"
    return _AUDIO_CODEC_TAGS.get(upper, clean_tag(label).upper())


def _audio_channels(stream: object, *, atmos: bool) -> tuple[str, float]:
    raw = str(getattr(stream, "channels", "") or "").strip()
    extra = getattr(stream, "extra", {})
    extra = extra if isinstance(extra, dict) else {}
    channel_hint = str(extra.get("channels_raw") or "").strip()
    # Some HLS providers use ``16/JOC`` as an Atmos signalling value, not a conventional
    # sixteen-channel bed. The downloadable E-AC-3 core is named as 5.1.
    if atmos and (raw == "16" or channel_hint.upper().startswith("16/JOC")):
        return "5.1", 6.0
    match = re.search(r"\d+(?:\.\d+)?", raw)
    if not match:
        return "", 0.0
    value = match.group(0)
    if "." in value:
        try:
            parts = value.split(".", 1)
            score = float(parts[0]) + (1.0 if int(parts[1] or "0") else 0.0)
        except ValueError:
            score = 0.0
        return value, score
    count = int(value)
    layouts = {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}
    return layouts.get(count, f"{count}.0"), float(count)


def audio_fields_of(streams: object) -> dict[str, str]:
    """Release audio fields for the strongest track in the final selection.

    ``streams`` is deliberately the caller's selected list, not the complete
    manifest. An automatically pre-checked DDP track that the user unticks cannot
    name a file whose selected audio is AAC.
    """
    values = list(streams or ())
    candidates = [stream for stream in values if getattr(stream, "media_type", "") == "audio"]
    if not candidates:
        # A muxed HLS variant can carry audio without a separate audio row.
        candidates = [
            stream
            for stream in values
            if getattr(stream, "media_type", "") == "video"
            and isinstance(getattr(stream, "extra", {}), dict)
            and getattr(stream, "extra", {}).get("muxed_audio")
        ]

    described: list[tuple[tuple[int, float, int, int], str, str, bool]] = []
    for stream in candidates:
        codec = _audio_codec(stream)
        if not codec:
            continue
        atmos = _audio_is_atmos(stream)
        channels, channel_score = _audio_channels(stream, atmos=atmos)
        score = (
            1 if atmos else 0,
            channel_score,
            _AUDIO_CODEC_ORDER.get(codec, 1),
            int(getattr(stream, "bandwidth", 0) or 0),
        )
        described.append((score, codec, channels, atmos))
    if not described:
        return {"audio": "", "audio_channels": "", "audio_full": "", "atmos": ""}

    _score, codec, channels, atmos = max(described, key=lambda item: item[0])
    return {
        "audio": codec,
        "audio_channels": channels,
        "audio_full": f"{codec}{channels}" if channels else codec,
        "atmos": "Atmos" if atmos else "",
    }


def audio_of(streams: object) -> str:
    """``AAC2.0`` or ``DDP5.1.Atmos`` for the final selected tracks."""
    fields = audio_fields_of(streams)
    return ".".join(value for value in (fields["audio_full"], fields["atmos"]) if value)


def video_of(streams: object) -> str:
    """``H.264`` / ``H.265`` / ``VP9`` / ``AV1`` for the selected video."""
    from unidl.downloader.utils import pretty_codec

    best_score = (-1, -1, -1, -1)
    best = ""
    for stream in streams or ():
        if getattr(stream, "media_type", "") != "video":
            continue
        width, height = _dimensions(getattr(stream, "resolution", ""))
        codec = str(pretty_codec(getattr(stream, "codecs", ""), "video") or "").strip()
        if not codec:
            continue
        range_name = str(getattr(stream, "video_range", "") or "").strip().upper()
        try:
            range_score = len(_RANGE_ORDER) - _RANGE_ORDER.index(range_name)
        except ValueError:
            range_score = 0
        score = (
            _release_height(width, height),
            range_score,
            int(getattr(stream, "bandwidth", 0) or 0),
            len(codec),
        )
        if score > best_score:
            best_score = score
            best = codec
    return best


def clean_tag(value: object) -> str:
    """A release group as the user typed it, minus anything a path cannot hold.

    Not :func:`clean_part`: that turns a dash into a dot, which is right for a
    title and wrong here - half the group names in circulation contain one, and
    ``WEB-DL`` is the convention's own word.
    """
    text = str(value or "").strip()
    for char in ('/', "\\", ":", "*", "?", '"', "<", ">", "|", " ", "\t"):
        text = text.replace(char, ".")
    text = _MULTI_DOT.sub(".", text)
    return text.strip(".")


def audio_lang_tag_of(streams: object, *, mode: str = "off") -> str:
    """Compute a release language tag (``DUAL`` / ``MULTI``) from selected audio tracks.

    ``mode="off"`` returns ``""`` (default, preserving historical filenames).
    ``mode="auto"`` returns ``"DUAL"`` when 2 distinct primary audio languages
    are selected, and ``"MULTI"`` when 3 or more distinct audio languages are
    selected.
    """
    normalized = str(mode or "off").strip().lower()
    if normalized in {"", "off", "none", "false", "0"}:
        return ""
    langs: set[str] = set()
    for stream in streams or ():
        if getattr(stream, "media_type", "") != "audio":
            continue
        raw = str(getattr(stream, "language", "") or "").strip().replace("_", "-").lower()
        primary = raw.partition("-")[0]
        if primary and primary not in {"und", "unknown", "mul"}:
            langs.add(primary)
    if normalized in {"auto", "dual_multi", "true", "on", "1"}:
        if len(langs) >= 3:
            return "MULTI"
        if len(langs) == 2:
            return "DUAL"
        return ""
    if normalized == "multi_only":
        return "MULTI" if len(langs) >= 2 else ""
    return ""


def release_suffix(
    *,
    quality: str = "",
    fps: str = "",
    platform: str = "",
    source: str = SOURCE,
    audio: str = "",
    audio_channels: str = "",
    audio_full: str = "",
    atmos: str = "",
    video: str = "",
    dynamic_range: str = "",
    three_d: str = "",
    edition: str = "",
    repack: bool | str = False,
    lang_tag: str = "",
    tag: str = "",
    layout: str = "",
    style: str = DEFAULT_NAME_STYLE,
) -> str:
    """The release half, e.g. ``.1080p.SERVICE.WEB-DL.DDP5.1.Atmos.H.265.DV-GROUP``.

    Anything unknown is left out rather than written as a placeholder, so a service
    that reports no resolution simply produces a shorter name. ``layout`` is the
    template to use; the default is :data:`RELEASE_TEMPLATE`, and changing it is how
    the order of these parts is changed.
    """
    repack_text = "REPACK" if repack is True else clean_part(repack) if repack else ""
    fields = {
        "quality": clean_part(quality),
        "fps": clean_part(fps),
        "platform": clean_part(platform),
        "source": clean_tag(source) or SOURCE,
        "audio": clean_part(audio),
        "audio_channels": clean_part(audio_channels),
        "audio_full": clean_part(audio_full),
        "atmos": clean_part(atmos),
        "video": clean_part(video),
        "range": clean_part(dynamic_range),
        "three_d": clean_part(three_d),
        "edition": clean_part(edition),
        "repack": repack_text,
        "lang_tag": clean_part(lang_tag),
        "tag": clean_tag(tag),
    }
    style_fields = _name_style(style)
    # Persisted copies of the former default should gain new standard badges.
    # Other custom templates retain their layout and can opt in with {three_d?}.
    if layout == RELEASE_TEMPLATE.replace(".{three_d?}", ""):
        layout = RELEASE_TEMPLATE
    effective_layout = layout or RELEASE_TEMPLATE
    # If the user enabled edition/repack/lang_tag without editing the default
    # template, insert them cleanly right before the standard suffix so the
    # toggle works out of the box.
    if effective_layout == RELEASE_TEMPLATE:
        prefix_badges = "".join(
            f"{{{name}?}}."
            for name, present in (("edition", bool(fields["edition"])), ("repack", bool(fields["repack"])), ("lang_tag", bool(fields["lang_tag"])))
            if present and f"{{{name}" not in effective_layout
        )
        if prefix_badges:
            effective_layout = prefix_badges + effective_layout
    body = template.render(
        _styled_template(effective_layout, style_fields["release_separator"]),
        fields,
    )
    return f"{style_fields['release_prefix']}{body}" if body else ""


_QUALITY_PLATFORM_RE = re.compile(
    r"[. -](?:\d{3,5}[pi](?:[. -]\d{2,3}fps)?|\d{2,3}fps)(?:[. -]\w+)?$",
    flags=re.IGNORECASE,
)


def _find_release_marker(
    save_name: str,
    *,
    platform: str = "",
    allow_live_source: bool = True,
) -> re.Match[str] | None:
    """Locate the release-source token (``WEB-DL`` or technical-prefixed ``LIVE``/``DVR``)."""
    web_markers = list(re.finditer(r"[. -]WEB-DL(?=[. -]|$)", save_name))
    if web_markers:
        return web_markers[-1]
    if not allow_live_source:
        return None
    live_markers = list(re.finditer(r"[. -](?:LIVE|DVR)(?=[. -]|$)", save_name))
    for match in reversed(live_markers):
        prefix = save_name[: match.start()]
        if _QUALITY_PLATFORM_RE.search(prefix):
            return match
        if platform and re.search(r"[. -]" + re.escape(platform) + r"$", prefix, flags=re.IGNORECASE):
            return match
    return None


def release_base_name(save_name: str, *, platform: str = "", edition: str = "") -> str:
    """Recover the title half of an older conventional release name.

    New exports retain the exact base separately. Legacy dot/space/hyphen names
    need their quality, prefix badges, and platform removed together with the
    source suffix.
    """
    marker = _find_release_marker(save_name, platform=platform, allow_live_source=True)
    if marker is None:
        return save_name
    prefix = save_name[: marker.start()]
    quality = _QUALITY_PLATFORM_RE.search(prefix)
    if quality:
        prefix = prefix[: quality.start()]
    elif platform:
        service = re.search(r"[. -]" + re.escape(platform) + r"$", prefix, flags=re.IGNORECASE)
        if service:
            prefix = prefix[: service.start()]
    # Strip optional prefix badges added by release_suffix (REPACK / DUAL / MULTI / edition).
    badge_tokens = ["REPACK", "DUAL", "MULTI"]
    clean_ed = clean_part(edition)
    if clean_ed:
        badge_tokens.append(clean_ed)
        badge_tokens.append(clean_ed.replace(".", " "))
    changed = True
    while changed:
        changed = False
        for badge in badge_tokens:
            m = re.search(r"[. -]" + re.escape(badge) + r"$", prefix)
            if m:
                prefix = prefix[: m.start()]
                changed = True
                break
    return prefix


def with_release(
    save_name: str,
    title: Title,
    *,
    streams: object = (),
    platform: str = "",
    tag: str = "",
    layout: str = "",
    style: str = DEFAULT_NAME_STYLE,
    refresh: bool = False,
    base_name: str | None = None,
    edition: str = "",
    repack: bool | str = False,
    lang_tag_mode: str = "off",
    live_release_suffix: bool = False,
    live_mode: str = "",
) -> str:
    """``save_name`` with the release half appended, for the kinds that take one.

    Existing release names stay unchanged unless refreshed. An explicit base
    permits exact regeneration with custom templates, even when the title
    itself contains release vocabulary.
    """
    is_live_kind = title.kind in (TitleKind.CHANNEL, TitleKind.PROGRAM, TitleKind.STATION)
    if not save_name or (title.kind not in RELEASE_KINDS and not (is_live_kind and live_release_suffix)):
        return save_name
    source_tag = (
        ("DVR" if str(live_mode or "").strip().lower() in {"vod", "dvr", "replay", "catchup"} else "LIVE")
        if is_live_kind
        else SOURCE
    )
    resolved_edition = edition or str(getattr(title, "edition", "") or "")
    has_release = _find_release_marker(save_name, platform=platform, allow_live_source=is_live_kind) is not None
    if base_name is not None:
        save_name = base_name
    elif has_release and not refresh:
        # already a release name. A title that genuinely contains ".WEB-DL" is one
        # too, so skipping is the right answer either way.
        return save_name
    elif has_release and refresh:
        save_name = release_base_name(save_name, platform=platform, edition=resolved_edition)
    suffix = release_suffix(
        quality=quality_of(streams),
        fps=fps_of(streams),
        platform=platform,
        source=source_tag,
        **audio_fields_of(streams),
        video=video_of(streams),
        dynamic_range=range_of(streams),
        three_d="3D" if any(
            getattr(stream, "media_type", "") == "video" and getattr(stream, "is_3d", False)
            for stream in streams or ()
        ) else "",
        edition=resolved_edition,
        repack=repack,
        lang_tag=audio_lang_tag_of(streams, mode=lang_tag_mode),
        tag=tag,
        layout=layout,
        style=style,
    )
    return f"{save_name}{suffix}" if suffix else save_name
