"""Shared, terminal-cell-aware columns for settings option lists."""

from collections.abc import Iterable
from dataclasses import dataclass

from textual.content import Content
from textual.strip import Strip
from textual.visual import Visual
from textual.widgets import OptionList

from ..core.i18n import is_rtl_locale, option_label, setting_help, setting_label, tr
from .bidi import escape_markup, shape_strip, visual_markup, visual_text


def label_width(labels: Iterable[str]) -> int:
    return max(
        (
            max(Content(str(label or "")).cell_length, Content(visual_text(label)).cell_length)
            for label in labels
        ),
        default=0,
    )


def setting_row(
    options: OptionList,
    label: str,
    value_markup: str,
    longest_label: int,
    *,
    indent: int = 2,
) -> "SettingRow":
    """Create a row that wraps at paint time, once its actual width is known.

    Mounting a new screen gives its OptionList a zero-width region. Eagerly
    wrapping then shows a column of single letters for the first frame; rebuilding
    after refresh only fixes the *next* frame. A Visual also reflows on resize
    without clearing the list or disturbing its highlight and scroll position.
    """
    return SettingRow(
        Content(str(label or "")),
        Content.from_markup(value_markup),
        longest_label,
        indent,
        options.styles.scrollbar_size_vertical,
    )


@dataclass
class SettingRow(Visual):
    label: Content
    value: Content
    longest_label: int
    indent: int = 2
    gutter: int = 1

    def _columns(self, width: int) -> tuple[int, int, int, list[Content], list[Content]]:
        usable_width = max(1, width - self.gutter)
        if usable_width < 5:
            return 0, usable_width, usable_width, self.label.wrap(usable_width), self.value.wrap(usable_width)
        indent = min(self.indent, max(0, usable_width - 5))
        usable = usable_width - indent - 2
        label_col = max(1, min(self.longest_label, usable // 2))
        value_col = max(1, usable - label_col)
        return indent, label_col, value_col, self.label.wrap(label_col), self.value.wrap(value_col)

    def content(self, width: int) -> Content:
        # OptionList has already subtracted option padding from the render width.
        usable_width = max(1, width - self.gutter)
        if usable_width < 5:
            return Content("\n").join([*self.label.wrap(usable_width), *self.value.wrap(usable_width)])
        indent, label_col, value_col, left, right = self._columns(width)
        lines: list[Content] = []
        rtl = is_rtl_locale()
        for index in range(max(len(left), len(right))):
            name = left[index] if index < len(left) else Content("")
            value = right[index] if index < len(right) else Content("")
            if rtl:
                v_pad = max(0, value_col - value.cell_length)
                l_pad = max(0, label_col - name.cell_length)
                lines.append(
                    Content(" " * v_pad) + value + Content("  ") + Content(" " * l_pad) + name + Content(" " * indent)
                )
            else:
                lines.append(
                    Content(" " * indent) + name + Content(" " * (label_col - name.cell_length + 2)) + value
                )
        return Content("\n").join(lines)

    def render_strips(self, width, height, style, options):
        usable_width = max(1, width - self.gutter)
        if usable_width < 5:
            strips = self.content(width).render_strips(width, height, style, options)
            rtl = is_rtl_locale()
            return [shape_strip(strip, rtl_base=rtl, logical=True) for strip in strips]
        indent, label_col, value_col, label_lines, value_lines = self._columns(width)
        rtl = is_rtl_locale()
        rich_style = style.rich_style
        row_count = max(len(label_lines), len(value_lines))
        if height is not None:
            row_count = min(row_count, height)
        strips: list[Strip] = []
        for index in range(row_count):
            name = label_lines[index] if index < len(label_lines) else Content("")
            value = value_lines[index] if index < len(value_lines) else Content("")
            name_rendered = name.render_strips(label_col, 1, style, options) if name else []
            value_rendered = value.render_strips(value_col, 1, style, options) if value else []
            name_strip = shape_strip(
                name_rendered[0] if name_rendered else Strip.blank(0, rich_style),
                rtl_base=rtl,
                logical=True,
                align_right=rtl,
            )
            value_strip = shape_strip(
                value_rendered[0] if value_rendered else Strip.blank(0, rich_style),
                rtl_base=rtl,
                logical=True,
                align_right=rtl,
            )
            if rtl:
                v_pad = max(0, value_col - value_strip.cell_length)
                l_pad = max(0, label_col - name_strip.cell_length)
                row = Strip.join(
                    [
                        Strip.blank(v_pad, rich_style),
                        value_strip,
                        Strip.blank(2, rich_style),
                        Strip.blank(l_pad, rich_style),
                        name_strip,
                        Strip.blank(indent, rich_style),
                    ]
                )
            else:
                gap = max(2, label_col - name_strip.cell_length + 2)
                row = Strip.join(
                    [
                        Strip.blank(indent, rich_style),
                        name_strip,
                        Strip.blank(gap, rich_style),
                        value_strip,
                    ]
                )
            strips.append(row)
        return strips

    def get_height(self, rules, width):
        return self.content(width).get_height(rules, width)

    def get_optimal_width(self, rules, container_width):
        return container_width


@dataclass
class StableHelp(Visual):
    """Help text Visual whose height matches the tallest sibling item's help.

    Prevents ``Tabs`` bars, status lines, and list bodies from jumping
    vertically when switching between tabs or list rows whose descriptions
    wrap to different line counts at the current terminal width or locale.
    """

    active: Content
    peers: tuple[Content, ...]

    def __str__(self) -> str:
        return str(self.active)

    @property
    def plain(self) -> str:
        return self.active.plain

    def render_strips(self, width, height, style, options):
        return self.active.render_strips(width, height, style, options)

    def get_height(self, rules, width):
        return max(
            (
                self.active.get_height(rules, width),
                *(peer.get_height(rules, width) for peer in self.peers),
            )
        )

    def get_optimal_width(self, rules, container_width):
        return container_width


def _as_content(value: str | Content) -> Content:
    return value if isinstance(value, Content) else Content.from_markup(value)


def stable_help(
    active_markup: str | Content,
    peer_markups: Iterable[str | Content],
) -> StableHelp:
    """Build a help Visual with uniform wrapped height across sibling tabs or rows."""
    active = _as_content(active_markup)
    peers = tuple(_as_content(item) for item in peer_markups)
    return StableHelp(active, peers)


_MANAGER_GROUP_KEYS: dict[str, tuple[str, ...]] = {
    "storage": (
        "download_dir",
        "filename_style",
        "name_template_episode",
        "episode_folder_template",
        "name_template_movie",
        "name_template_extra",
        "name_template_sports",
        "sports_folder_template",
        "name_template_live",
        "live_release_suffix",
        "release_template",
        "release_tag",
        "unicode_filenames",
        "repack_tag",
        "audio_lang_tag",
    ),
    "proxy_manager": ("proxy", "proxy_downloads"),
    "justwatch": (
        "justwatch_search_region",
        "justwatch_regions",
        "upcoming_sources",
        "tmdb_api_key",
        "upcoming_installed_only",
    ),
    "resources": (
        "drm_system",
        "cdm_rules",
        "local_vault",
        "remote_vault",
        "remote_vault_home_search",
        "remote_vault_manual_add",
        "remote_vault_auto_lookup",
        "remote_vault_auto_store",
        "vault_read_targets",
        "vault_write_targets",
        "vault_search_targets",
    ),
    "services_manager": (
        "license_action",
        "dolby_vision_hybrid",
        "fetch_chapters",
        "fetch_actual_bitrate",
    ),
}


def report_save_error(app, label: str) -> bool:
    problem = app.settings_store.problem
    if not problem:
        return False
    app.notify(problem, title=tr("settings.not_saved", label=label), severity="error", timeout=10)
    return True


def is_setting_modified(spec, scope) -> bool:
    """Return True when ``spec`` differs from its default/inherited baseline."""
    picker = getattr(spec, "picker", "") or ""
    if picker == "notifications_manager":
        from ..core.notifications import default_notifications_config, load_notifications_config

        return load_notifications_config(scope) != default_notifications_config()
    if picker in {"download_behavior", "interface"}:
        from .settings_group import SETTINGS_GROUPS

        group = SETTINGS_GROUPS.get(picker)
        if group is None:
            return False
        return any(
            is_setting_modified(scope.spec_by_key[key], scope)
            for key in group[2]
            if key in scope.spec_by_key
        )
    if picker in _MANAGER_GROUP_KEYS:
        return any(
            is_setting_modified(scope.spec_by_key[key], scope)
            for key in _MANAGER_GROUP_KEYS[picker]
            if key in scope.spec_by_key
        )
    if getattr(spec, "kind", "") == "action":
        return False

    current = scope.get(spec.key)
    if getattr(spec, "inherit_global", False) and getattr(scope, "parent", None) is not None:
        return bool(scope.has_override(spec.key))
    return current != spec.coerce(spec.default)


def section_header_markup(
    title: str,
    *,
    note: str = "",
    uppercase: bool = True,
    leading_blank: bool = False,
) -> str:
    """Consistent muted section divider heading for settings lists."""
    text = str(title or "")
    heading = visual_markup(text.upper() if uppercase else text)
    suffix = f"  [$gutter]{visual_markup(note)}[/]" if note else ""
    line = f"  [$dim]──[/] [$muted bold]{heading}[/]{suffix}"
    return f"\n{line}" if leading_blank else line


def bool_value_markup(enabled: bool, label: str) -> str:
    """Visual on/off toggle pill using theme semantic colors."""
    safe = escape_markup(label)
    if enabled:
        return f"[$ok]● {safe}[/]"
    return f"[$dim]○ {safe}[/]"


def format_setting_value(
    spec,
    scope,
    raw_value: str,
    *,
    swatch: str = "",
    show_modified_dot: bool = True,
) -> str:
    """Format one setting row's value column with unified toggle and modified cues."""
    if getattr(spec, "kind", "") == "bool":
        body = bool_value_markup(bool(scope.get(spec.key)), raw_value)
    else:
        body = f"[$accent]{escape_markup(raw_value)}[/]"
        if swatch:
            body = f"{swatch}  {body}"
    has_inheritance_badge = bool(
        getattr(spec, "inherit_global", False) and getattr(scope, "parent", None) is not None
    )
    if (
        show_modified_dot
        and not has_inheritance_badge
        and getattr(spec, "kind", "") != "action"
        and is_setting_modified(spec, scope)
    ):
        body += "  [$accent]•[/]"
    return body


def setting_default_text(spec) -> str:
    """Localized display string for ``spec.default`` shown in inspector headers."""
    kind = getattr(spec, "kind", "")
    default = getattr(spec, "default", None)
    if kind == "bool":
        return tr("value.on") if default else tr("value.off")
    if getattr(spec, "inherit_global", False) and default in (None, ""):
        return tr("settings.app_wide", default="app-wide")
    options = getattr(spec, "options", ()) or ()
    if kind == "multi":
        chosen = tuple(default or ())
        labels = [option_label(spec, opt) for opt in options if opt.value in chosen]
        return ", ".join(labels) if labels else tr("value.none")
    for opt in options:
        if opt.value == default:
            return option_label(spec, opt)
    text = str("" if default is None else default).strip()
    return text or tr("value.not_set")


def setting_matches_query(spec, query: str) -> bool:
    """Match a settings filter query against localized label, English label, key, and help."""
    terms = [term for term in str(query or "").casefold().split() if term]
    if not terms:
        return True
    haystack = " ".join(
        (
            setting_label(spec),
            str(getattr(spec, "label", "") or ""),
            str(getattr(spec, "key", "") or ""),
            setting_help(spec),
        )
    ).casefold()
    return all(term in haystack for term in terms)
