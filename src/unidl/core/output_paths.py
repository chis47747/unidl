"""Safe, title-aware output directory templates."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from . import template
from .titles import Title, TitleKind

EPISODE_FOLDER_FIELDS = frozenset(
    {"series", "season", "season_number", "year", "season_episode", "service"}
)
DEFAULT_EPISODE_FOLDER_TEMPLATE = ""
EPISODE_FOLDER_PRESETS = {
    "": "Flat",
    "{series}": "Series",
    "{series}/{season}": "Series / Season",
}

SPORTS_FOLDER_FIELDS = frozenset({"league", "year", "date", "title", "season", "service"})
DEFAULT_SPORTS_FOLDER_TEMPLATE = ""
SPORTS_FOLDER_PRESETS = {
    "": "Flat",
    "{league}/{year}": "League / Year",
    "{league}/{date} {title}": "League / Date Event",
}

_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")
_INVALID_COMPONENT = re.compile(r'[<>:"\\|?*\x00-\x1f]')
_RESERVED_COMPONENT = re.compile(
    r"(?i)^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$"
)


def finished_download_root(config, settings=None) -> Path:
    """Use the same output root in delivery, settings and diagnostics."""
    override = str((settings.get("download_dir") if settings is not None else "") or "").strip()
    return Path(override).expanduser() if override else config.paths.downloads


def safe_folder_component(value: object, *, fallback: str = "Unknown") -> str:
    """Make one title-derived path component safe on POSIX and Windows."""

    text = str(value or "").strip()
    text = text.replace("/", "_")
    text = _INVALID_COMPONENT.sub("_", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text or text in {".", ".."}:
        text = fallback
    if _RESERVED_COMPONENT.fullmatch(text):
        text = f"_{text}"
    return text[:120].rstrip(" .") or fallback


def episode_folder_fields(title: Title, service: str = "") -> dict[str, str]:
    """Return stable, human-readable variables for an episode directory."""

    season = title.season
    season_number = f"{int(season):02d}" if season is not None else ""
    season_label = f"Season {season_number}" if season_number else "Specials"
    episode = int(title.episode or 0)
    season_episode = (
        f"S{int(season):02d}E{episode:02d}"
        if season is not None and episode
        else (f"E{episode:02d}" if episode else "")
    )
    return {
        "series": safe_folder_component(title.name, fallback="Unknown Series"),
        "season": safe_folder_component(season_label, fallback="Specials"),
        "season_number": season_number,
        # A season can cross a calendar year. Prefer the containing series'
        # premiere/release year so ``{series} ({year})`` remains one root
        # folder; older/service titles fall back to the episode year.
        "year": safe_folder_component(
            title.series_year or title.year, fallback=""
        ) if (title.series_year or title.year) else "",
        "season_episode": season_episode,
        "service": safe_folder_component(service, fallback="unknown"),
    }


def _validate_folder_template(value: str | None, allowed_fields: frozenset[str]) -> list[str]:
    """Validate a relative folder template against ``allowed_fields``."""

    text = str(value or "").strip()
    if not text:
        return []
    problems: list[str] = []
    if "\x00" in text or "\n" in text or "\r" in text:
        problems.append("the folder template must be one line")
    if text.startswith(("/", "\\")) or _WINDOWS_DRIVE.match(text):
        problems.append("the folder template must be relative to the service folder")
    if any(part in {".", ".."} for part in re.split(r"[/\\]", text)):
        problems.append(". and .. path components are not allowed")
    literal = re.sub(r"\{[a-z_][a-z0-9_]*\??\}", "", text)
    bad = sorted(set(_INVALID_COMPONENT.findall(literal)))
    if bad:
        problems.append(f"illegal folder characters: {' '.join(bad)}")
    unknown = [
        name
        for name in template.variables(text)
        if name not in allowed_fields
    ]
    if unknown:
        problems.append(
            f"unknown folder field(s): {', '.join('{' + name + '}' for name in unknown)}; "
            f"available: {', '.join(sorted(allowed_fields))}"
        )
    if "{" in text or "}" in text:
        rendered_fields = set(template.variables(text))
        unmatched = [char for char in ("{", "}") if char in text and not rendered_fields]
        if unmatched:
            problems.append("folder fields must use {name} or {name?} syntax")
    return problems


def validate_episode_folder_template(value: str | None) -> list[str]:
    """Validate a relative episode folder template for the storage manager."""

    return _validate_folder_template(value, EPISODE_FOLDER_FIELDS)


def sports_folder_fields(title: Title, service: str = "") -> dict[str, str]:
    """Return stable, human-readable variables for a sports/event directory."""

    raw_date = str(getattr(title, "air_date", None) or "").strip()
    date_match = re.search(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", raw_date)
    if date_match:
        y, m, d = date_match.groups()
        clean_date = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    elif title.starts_at is not None:
        clean_date = title.starts_at.strftime("%Y-%m-%d")
    else:
        clean_date = ""
    year_val = str(title.year or (clean_date[:4] if clean_date else "") or "").strip()
    season_num = f"{int(title.season):02d}" if title.season is not None else ""
    league_raw = str(getattr(title, "league", None) or "").strip() or (service.upper() if service else "")
    return {
        "league": safe_folder_component(league_raw, fallback="Sports"),
        "year": safe_folder_component(year_val, fallback="") if year_val else "",
        "date": safe_folder_component(clean_date, fallback="") if clean_date else "",
        "title": safe_folder_component(title.name, fallback="Unknown Event"),
        "season": safe_folder_component(f"Season {season_num}", fallback="") if season_num else "",
        "service": safe_folder_component(service or title.service, fallback="unknown"),
    }


def validate_sports_folder_template(value: str | None) -> list[str]:
    """Validate a relative sports/event folder template for the storage manager."""

    return _validate_folder_template(value, SPORTS_FOLDER_FIELDS)


def _render_safe_components(rendered: str) -> tuple[str, ...]:
    components: list[str] = []
    for raw in PurePosixPath(rendered.replace("\\", "/")).parts:
        if raw in {"", ".", "/"}:
            continue
        if raw == "..":
            raise ValueError("rendered folder template escaped the service directory")
        components.append(safe_folder_component(raw))
    return tuple(components)


def render_episode_folder(
    folder_template: str | None,
    title: Title,
    service: str = "",
) -> tuple[str, ...]:
    """Render a validated template as safe relative directory components."""

    text = str(folder_template or "").strip()
    if title.kind != TitleKind.EPISODE or not text:
        return ()
    problems = validate_episode_folder_template(text)
    if problems:
        raise ValueError("; ".join(problems))
    rendered = template.render(text, episode_folder_fields(title, service))
    return _render_safe_components(rendered)


def render_sports_folder(
    folder_template: str | None,
    title: Title,
    service: str = "",
) -> tuple[str, ...]:
    """Render a validated sports/event folder template for ``TitleKind.EVENT``."""

    text = str(folder_template or "").strip()
    if title.kind != TitleKind.EVENT or not text:
        return ()
    problems = validate_sports_folder_template(text)
    if problems:
        raise ValueError("; ".join(problems))
    rendered = template.render(text, sports_folder_fields(title, service))
    return _render_safe_components(rendered)


__all__ = [
    "DEFAULT_EPISODE_FOLDER_TEMPLATE",
    "DEFAULT_SPORTS_FOLDER_TEMPLATE",
    "EPISODE_FOLDER_FIELDS",
    "EPISODE_FOLDER_PRESETS",
    "SPORTS_FOLDER_FIELDS",
    "SPORTS_FOLDER_PRESETS",
    "episode_folder_fields",
    "finished_download_root",
    "render_episode_folder",
    "render_sports_folder",
    "safe_folder_component",
    "sports_folder_fields",
    "validate_episode_folder_template",
    "validate_sports_folder_template",
]
