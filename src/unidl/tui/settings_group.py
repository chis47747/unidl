"""Compact managers for the few global settings that form one user decision."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.events import Key
from textual.screen import Screen
from textual.widgets import OptionList, Static, Tab, Tabs
from textual.widgets.option_list import Option

from ..core.i18n import setting_help, setting_label, setting_value, tr
from ..core.settings import Setting, Settings
from .bidi import escape_markup
from .chrome import Chrome, KeyBar
from .input import ClipboardInput as Input
from .settings_layout import (
    SettingRow,
    format_setting_value,
    is_setting_modified,
    label_width,
    section_header_markup,
    setting_default_text,
    setting_matches_query,
    setting_row,
)

SETTINGS_GROUPS = {
    "download_behavior": (
        "settings.group.download", "settings.group.download_help",
        (
            "after_resolve", "live_record", "confirm_batch", "retries", "http_timeout",
            "max_speed", "title_delay", "muxer", "subtitle_output", "segment_downloader", "decrypter", "resume_parts",
            "check_segments_count", "verify_content_keys", "keep_temp",
            "keep_failed_intermediates", "delete_temp_after_done", "auto_subtitle_fix",
            "probe_hdr_metadata", "generate_dv_from_hdr10p", "normalize_vui",
            "write_media_nfo", "save_media_artwork", "disk_warn_gb",
            "post_download_hook", "post_download_hook_on_failure",
            "live_real_time_merge", "live_keep_segments", "live_pipe_mux", "live_mux_format",
        ),
    ),
    "interface": (
        "settings.group.interface", "settings.group.interface_help",
        (
            "theme",
            "accent_color",
            "title_color",
            "layout_density",
            "semantic_colors",
            "completion_alert",
            "poster_preview",
            "interface_locale",
            "service_list_view",
            "beta_interface",
            "beta_auto_results",
            "debug",
        ),
    ),
}


@dataclass(frozen=True)
class _GroupSection:
    title_key: str
    default_title: str
    keys: tuple[str, ...]


@dataclass(frozen=True)
class _GroupTab:
    tab_id: str
    label_key: str
    default_label: str
    sections: tuple[_GroupSection, ...]


SETTINGS_GROUP_LAYOUTS: dict[str, tuple[_GroupTab, ...]] = {
    "download_behavior": (
        _GroupTab(
            "general",
            "settings.tab.general",
            "General",
            (
                _GroupSection(
                    "settings.section.workflow",
                    "Workflow",
                    ("after_resolve", "confirm_batch", "title_delay"),
                ),
                _GroupSection(
                    "settings.section.network_limits",
                    "Network & limits",
                    ("retries", "http_timeout", "max_speed", "disk_warn_gb"),
                ),
            ),
        ),
        _GroupTab(
            "engine",
            "settings.tab.engine",
            "Engine & cache",
            (
                _GroupSection(
                    "settings.section.engines_verify",
                    "Engines & verification",
                    (
                        "segment_downloader",
                        "decrypter",
                        "resume_parts",
                        "check_segments_count",
                        "verify_content_keys",
                    ),
                ),
                _GroupSection(
                    "settings.section.temp_files",
                    "Temporary files",
                    ("keep_temp", "keep_failed_intermediates", "delete_temp_after_done"),
                ),
            ),
        ),
        _GroupTab(
            "mux_hdr",
            "settings.tab.mux_hdr",
            "Mux & HDR",
            (
                _GroupSection(
                    "settings.section.container_subs",
                    "Container & subtitles",
                    ("muxer", "subtitle_output", "auto_subtitle_fix"),
                ),
                _GroupSection(
                    "settings.section.hdr_dv",
                    "HDR & Dolby Vision",
                    ("probe_hdr_metadata", "generate_dv_from_hdr10p", "normalize_vui"),
                ),
            ),
        ),
        _GroupTab(
            "live",
            "settings.tab.live",
            "Live",
            (
                _GroupSection(
                    "settings.section.live_recording",
                    "Live recording",
                    (
                        "live_record",
                        "live_mux_format",
                        "live_pipe_mux",
                        "live_real_time_merge",
                        "live_keep_segments",
                    ),
                ),
            ),
        ),
        _GroupTab(
            "library",
            "settings.tab.library",
            "Library & hooks",
            (
                _GroupSection(
                    "settings.section.media_library",
                    "Media library",
                    ("write_media_nfo", "save_media_artwork"),
                ),
                _GroupSection(
                    "settings.section.hooks",
                    "Post-download hooks",
                    ("post_download_hook", "post_download_hook_on_failure"),
                ),
            ),
        ),
    ),
    "interface": (
        _GroupTab(
            "interface",
            "settings.group.interface",
            "Interface and diagnostics",
            (
                _GroupSection(
                    "settings.section.appearance",
                    "Appearance",
                    (
                        "theme",
                        "accent_color",
                        "title_color",
                        "layout_density",
                        "semantic_colors",
                    ),
                ),
                _GroupSection(
                    "settings.section.preview_alerts",
                    "Preview & alerts",
                    ("poster_preview", "completion_alert"),
                ),
                _GroupSection(
                    "settings.section.language_home",
                    "Language, home & diagnostics",
                    ("interface_locale", "service_list_view", "beta_interface", "beta_auto_results", "debug"),
                ),
            ),
        ),
    ),
}


def _resolve_group_layout(title: str, specs: list[Setting]) -> tuple[_GroupTab, ...]:
    """Infer structured tabs/sections for built-in groups; keep custom subsets flat."""
    group_name = next(
        (name for name, (group_title, _desc, _keys) in SETTINGS_GROUPS.items() if group_title == title),
        "",
    )
    if not group_name or group_name not in SETTINGS_GROUP_LAYOUTS:
        return ()
    expected = set(SETTINGS_GROUPS[group_name][2])
    present = {spec.key for spec in specs}
    if not expected or not expected.issubset(present):
        return ()
    tabs = list(SETTINGS_GROUP_LAYOUTS[group_name])
    covered = {key for tab in tabs for section in tab.sections for key in section.keys}
    extras = tuple(spec.key for spec in specs if spec.key not in covered)
    if extras:
        last = tabs[-1]
        tabs[-1] = _GroupTab(
            last.tab_id,
            last.label_key,
            last.default_label,
            (*last.sections, _GroupSection("settings.section.more", "More", extras)),
        )
    return tuple(tabs)


class SettingsGroupScreen(Screen[None]):
    """Edit a small, named group while keeping each stored setting independent."""

    BINDINGS = [
        Binding("b", "app.global_back", "Back", show=False),
        Binding("ctrl+b", "app.global_back", "Back", show=False),
        Binding("escape", "handle_escape", "Quit", show=False, priority=True),
        Binding("enter", "activate", "Change", show=True),
        Binding("r", "reset", "Reset", show=True),
        Binding("/", "open_filter", "Filter", show=True),
        Binding("m", "toggle_modified", "Modified only", show=True),
        Binding("1", "select_tab_index(0)", "Tab 1", show=False),
        Binding("2", "select_tab_index(1)", "Tab 2", show=False),
        Binding("3", "select_tab_index(2)", "Tab 3", show=False),
        Binding("4", "select_tab_index(3)", "Tab 4", show=False),
        Binding("5", "select_tab_index(4)", "Tab 5", show=False),
    ]

    def __init__(
        self,
        scope: Settings,
        title: str,
        description: str,
        keys: tuple[str, ...],
    ) -> None:
        super().__init__()
        self.scope = scope
        self.title = title
        self.description = description
        self.specs = [scope.spec_by_key[key] for key in keys if key in scope.spec_by_key]
        self._spec_by_key: dict[str, Setting] = {spec.key: spec for spec in self.specs}
        self._tabs: tuple[_GroupTab, ...] = _resolve_group_layout(title, self.specs)
        self._has_tabs: bool = len(self._tabs) > 1
        self._active_tab: str = self._tabs[0].tab_id if self._tabs else ""
        self._rows: list[Setting | None] = []
        self._visible_specs: list[Setting] = list(self.specs)
        self._modified_only = False
        self._filter_query = ""
        self._clearing_filter = False
        self._syncing_tabs = False
        self._label_width = 30
        self._poster_cap_line = ""
        self._rust_crypto_cap_line = ""
        self._help_peers: tuple[Content, ...] = ()

    def compose(self) -> ComposeResult:
        yield Chrome(show_search=False, show_settings=False)
        yield Static(tr(self.title, default=self.title), id="masthead")
        if self._has_tabs:
            yield Tabs(
                *(
                    Tab(
                        tr(tab.label_key, default=tab.default_label),
                        id=f"settings-group-tab-{tab.tab_id}",
                    )
                    for tab in self._tabs
                ),
                id="settings-group-tabs",
            )
        with VerticalScroll(id="settings-group-help-scroll", can_focus=False):
            yield Static(tr(self.description, default=self.description), id="settings-group-help")
        with Vertical(id="body"):
            yield Input(
                placeholder=tr("settings.filter.placeholder", default="Filter settings..."),
                id="settings-group-filter",
            )
            yield OptionList(id="settings-group-list")
        yield KeyBar(
            ("enter", "change"),
            ("r", "reset"),
            ("/", tr("keys.filter", default="filter")),
            ("m", tr("settings.modified_only")),
            ("^b", "back"),
            ("esc", "quit"),
        )

    def on_mount(self) -> None:
        if self._has_tabs and self._active_tab:
            self._sync_tabs_widget()
        self.rebuild()
        self._fit_help()
        self.query_one("#settings-group-list", OptionList).focus()

    def _sync_tabs_widget(self) -> None:
        if not self._has_tabs or not self._active_tab:
            return
        found = self.query("#settings-group-tabs")
        if not found:
            return
        tabs = found.first(Tabs)
        target_id = f"settings-group-tab-{self._active_tab}"
        if tabs.active != target_id:
            self._syncing_tabs = True
            try:
                tabs.active = target_id
            finally:
                self._syncing_tabs = False

    def _specs_for_tab(self, tab: _GroupTab) -> list[Setting]:
        return [
            self._spec_by_key[key]
            for section in tab.sections
            for key in section.keys
            if key in self._spec_by_key
        ]

    def _tab_for_key(self, key: str) -> str | None:
        for tab in self._tabs:
            for section in tab.sections:
                if key in section.keys:
                    return tab.tab_id
        return None

    def row_index(self, key: str) -> int | None:
        """Return the current OptionList index for ``key``, or None if not shown."""
        return next(
            (i for i, row in enumerate(self._rows) if row is not None and row.key == key),
            None,
        )

    def _clear_filter(self, *, rebuild: bool = True) -> bool:
        found = self.query("#settings-group-filter")
        had_filter = bool(self._filter_query)
        was_visible = bool(found and found.first(Input).has_class("visible"))
        if not had_filter and not was_visible:
            return False
        self._filter_query = ""
        if found:
            inp = found.first(Input)
            self._clearing_filter = True
            try:
                inp.value = ""
            finally:
                self._clearing_filter = False
            inp.remove_class("visible")
        if rebuild:
            self.rebuild()
        return True

    def action_open_filter(self) -> None:
        if isinstance(self.focused, Input):
            return
        inp = self.query_one("#settings-group-filter", Input)
        inp.add_class("visible")
        inp.focus()
        inp.cursor_position = len(inp.value)

    def action_handle_escape(self) -> None:
        if self._clear_filter(rebuild=True):
            self.query_one("#settings-group-list", OptionList).focus()
            return
        self.app.action_global_quit()

    def action_toggle_modified(self) -> None:
        if isinstance(self.focused, Input):
            return
        self._modified_only = not self._modified_only
        self.rebuild()

    def action_select_tab_index(self, index: int) -> None:
        if not self._has_tabs or isinstance(self.focused, Input):
            return
        if index < 0 or index >= len(self._tabs):
            return
        self._active_tab = self._tabs[index].tab_id
        self._modified_only = False
        self._clear_filter(rebuild=False)
        self._sync_tabs_widget()
        self.rebuild()
        self.query_one("#settings-group-list", OptionList).focus()

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        event.stop()
        if self._syncing_tabs or not self._has_tabs:
            return
        tab_id = str(event.tab.id or "").removeprefix("settings-group-tab-")
        if not tab_id or tab_id == self._active_tab:
            return
        self._active_tab = tab_id
        self._modified_only = False
        self._clear_filter(rebuild=False)
        self.rebuild()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "settings-group-filter":
            return
        event.stop()
        if self._clearing_filter:
            return
        self._filter_query = event.value.strip()
        self.rebuild()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "settings-group-filter":
            return
        event.stop()
        self.query_one("#settings-group-list", OptionList).focus()

    def on_key(self, event: Key) -> None:
        if (
            event.key == "down"
            and isinstance(self.focused, Input)
            and self.focused.id == "settings-group-filter"
        ):
            event.stop()
            event.prevent_default()
            self.query_one("#settings-group-list", OptionList).focus()

    def focus_setting(self, key: str) -> None:
        changed = False
        if self._has_tabs:
            tab_id = self._tab_for_key(key)
            if tab_id and tab_id != self._active_tab:
                self._active_tab = tab_id
                self._sync_tabs_widget()
                changed = True
        if self._filter_query and self.row_index(key) is None:
            self._clear_filter(rebuild=False)
            changed = True
        if self._modified_only and all(spec.key != key for spec in self._visible_specs):
            self._modified_only = False
            changed = True
        if changed or self.row_index(key) is None:
            self.rebuild()
        options = self.query_one("#settings-group-list", OptionList)
        index = self.row_index(key)
        if index is not None:
            options.highlighted = index
            options.scroll_to_highlight()
            self._show_help(self._rows[index])
        options.focus()

    def on_resize(self) -> None:
        self._fit_help()

    def _fit_help(self) -> None:
        """Keep the top inspector card compact while allowing long notes to scroll."""
        found = self.query("#settings-group-help-scroll")
        if not found:
            return
        height = self.size.height or self.app.size.height
        target = 2 if height < 18 else 3
        scroller = found.first(VerticalScroll)
        scroller.styles.height = target
        scroller.styles.max_height = target

    def relocalize(self) -> None:
        for chrome in self.query(Chrome):
            chrome.refresh_locale()
        for bar in self.query(KeyBar):
            bar.render_pairs()
        found = self.query("#settings-group-filter")
        if found:
            found.first(Input).placeholder = tr(
                "settings.filter.placeholder",
                default="Filter settings...",
            )
        self.rebuild()

    def refresh_after_settings(self) -> None:
        self.rebuild()

    def _update_tab_labels(self) -> None:
        if not self._has_tabs:
            return
        for tab in self._tabs:
            found = self.query(f"#settings-group-tab-{tab.tab_id}")
            if not found:
                continue
            label = tr(tab.label_key, default=tab.default_label)
            count = sum(
                1 for spec in self._specs_for_tab(tab) if is_setting_modified(spec, self.scope)
            )
            found.first(Tab).label = f"{label} · {count}" if count > 0 else label

    def _matches_filters(self, spec: Setting) -> bool:
        if self._modified_only and not is_setting_modified(spec, self.scope):
            return False
        if self._filter_query and not setting_matches_query(spec, self._filter_query):
            return False
        return True

    def rebuild(self) -> None:
        options = self.query_one("#settings-group-list", OptionList)
        previous_spec = self._selected()
        wanted_key = previous_spec.key if previous_spec is not None else ""
        options.clear_options()
        self._rows = []
        self._visible_specs = []
        modified_count = sum(1 for spec in self.specs if is_setting_modified(spec, self.scope))
        self._label_width = label_width(setting_label(spec) for spec in self.specs)
        self._refresh_help_peers()
        self._update_tab_labels()

        cross_view = self._modified_only or bool(self._filter_query)
        if self._tabs and cross_view:
            for tab in self._tabs:
                tab_note = (
                    tr(tab.label_key, default=tab.default_label) if self._has_tabs else ""
                )
                for section in tab.sections:
                    matched = [
                        self._spec_by_key[key]
                        for key in section.keys
                        if key in self._spec_by_key and self._matches_filters(self._spec_by_key[key])
                    ]
                    if not matched:
                        continue
                    heading = tr(section.title_key, default=section.default_title)
                    options.add_option(
                        Option(
                            section_header_markup(
                                heading,
                                note=tab_note,
                                leading_blank=bool(self._rows),
                            ),
                            disabled=True,
                        )
                    )
                    self._rows.append(None)
                    for spec in matched:
                        options.add_option(Option(self._row_markup(spec), id=spec.key))
                        self._rows.append(spec)
                        self._visible_specs.append(spec)
        elif self._tabs:
            active_tab = next(
                (tab for tab in self._tabs if tab.tab_id == self._active_tab),
                self._tabs[0],
            )
            for section in active_tab.sections:
                section_specs = [
                    self._spec_by_key[key]
                    for key in section.keys
                    if key in self._spec_by_key
                ]
                if not section_specs:
                    continue
                heading = tr(section.title_key, default=section.default_title)
                options.add_option(
                    Option(
                        section_header_markup(heading, leading_blank=bool(self._rows)),
                        disabled=True,
                    )
                )
                self._rows.append(None)
                for spec in section_specs:
                    options.add_option(Option(self._row_markup(spec), id=spec.key))
                    self._rows.append(spec)
                    self._visible_specs.append(spec)
        else:
            for spec in self.specs:
                if not self._matches_filters(spec):
                    continue
                options.add_option(Option(self._row_markup(spec), id=spec.key))
                self._rows.append(spec)
                self._visible_specs.append(spec)

        first_interactive = next((i for i, row in enumerate(self._rows) if row is not None), None)
        if first_interactive is not None:
            target = self.row_index(wanted_key)
            if target is None:
                target = first_interactive
            options.highlighted = target
            if target == first_interactive:
                options.scroll_home(animate=False)
            self._show_help(self._rows[target])
        else:
            if self._filter_query:
                empty_msg = tr(
                    "settings.filter.empty",
                    query=self._filter_query,
                    default=f"No settings match '{self._filter_query}' — press Esc to clear.",
                )
            elif self._modified_only:
                empty_msg = tr("settings.modified_empty")
            else:
                empty_msg = tr("settings.group.empty", default="No settings in this group")
            options.add_option(Option(f"  [$dim]{escape_markup(empty_msg)}[/]", disabled=True))
            self._rows.append(None)
            self._show_help(None)

        masthead = self.query("#masthead")
        if masthead:
            title = tr(self.title, default=self.title)
            if self._modified_only:
                title += f"  [$accent]{tr('settings.modified_filter_on', count=modified_count)}[/]"
            if self._filter_query:
                title += f"  [$accent]/{escape_markup(self._filter_query)}[/]"
            masthead.first(Static).update(title)

        for bar in self.query(KeyBar):
            mod_label = (
                tr("settings.show_all")
                if self._modified_only
                else (
                    tr("settings.modified_count", count=modified_count)
                    if modified_count > 0
                    else tr("settings.modified_only")
                )
            )
            pairs: list[tuple[str, str]] = [
                ("enter", "change"),
                ("r", "reset"),
                ("/", tr("keys.filter", default="filter")),
                ("m", mod_label),
            ]
            if self._has_tabs:
                pairs.append(("1-5", tr("keys.tabs", default="tabs")))
            pairs.extend([("^b", "back"), ("esc", "quit")])
            bar.render_pairs(*pairs)

    def _row_markup(self, spec: Setting) -> SettingRow:
        from .settings_screen import APPEARANCE_SETTING_KEYS, appearance_swatch_markup

        value = setting_value(spec, self.scope)
        label = setting_label(spec)
        swatch = ""
        if spec.key in APPEARANCE_SETTING_KEYS:
            palette = getattr(self.app, "palette", None)
            dark = True if palette is None else palette.dark
            accent = getattr(self.app, "accent_mode", "default")
            swatch = appearance_swatch_markup(
                spec.key,
                self.scope.get(spec.key),
                dark=dark,
                accent=accent,
                theme_mode=getattr(self.app, "theme_mode", ""),
            )
        value_markup = format_setting_value(spec, self.scope, value, swatch=swatch)
        return setting_row(
            self.query_one("#settings-group-list", OptionList),
            label,
            value_markup,
            self._label_width,
        )

    def _selected(self) -> Setting | None:
        index = self.query_one("#settings-group-list", OptionList).highlighted
        if index is None or index < 0 or index >= len(self._rows):
            return None
        return self._rows[index]

    def _help_markup(self, spec: Setting | None) -> str:
        fallback = tr(self.description, default=self.description)
        if spec is None:
            return f"[$muted]{escape_markup(fallback)}[/]"
        label = setting_label(spec)
        default_lbl = tr("settings.inspector.default", default="default")
        default_val = setting_default_text(spec)
        header = (
            f"[$foreground bold]{escape_markup(label)}[/]"
            f"  [$dim]·  {escape_markup(default_lbl)}: {escape_markup(default_val)}[/]"
        )
        text = setting_help(spec) or fallback
        cap_line = ""
        if spec.key == "poster_preview" and self._poster_cap_line:
            cap_line = self._poster_cap_line
        elif spec.key == "decrypter" and self._rust_crypto_cap_line:
            cap_line = self._rust_crypto_cap_line
        if cap_line:
            return (
                f"{header}\n"
                f"[$accent]{escape_markup(cap_line)}[/]\n"
                f"[$muted]{escape_markup(text)}[/]"
            )
        return f"{header}\n[$muted]{escape_markup(text)}[/]"

    def _refresh_help_peers(self) -> None:
        if any(spec.key == "poster_preview" for spec in self.specs):
            from .poster import poster_capability_summary

            self._poster_cap_line = poster_capability_summary()
        else:
            self._poster_cap_line = ""
        if any(spec.key == "decrypter" for spec in self.specs):
            from ..downloader.crypto_backend import inspect_rust_crypto

            rust = inspect_rust_crypto()
            if rust.available:
                hw = (
                    tr("setting.decrypter.rust_hw", default="AES-HW")
                    if rust.aes_hw
                    else tr("setting.decrypter.rust_sw", default="portable AES")
                )
                self._rust_crypto_cap_line = tr(
                    "setting.decrypter.rust_ready",
                    version=rust.version or "0.1.0",
                    threads=rust.threads,
                    hw=hw,
                    default=f"Rust kernel: ready (v{rust.version or '0.1.0'}, {rust.threads} threads, {hw})",
                )
            else:
                self._rust_crypto_cap_line = tr(
                    "setting.decrypter.rust_missing",
                    default="Rust kernel: not built (build in Readiness → Tools & setup)",
                )
        else:
            self._rust_crypto_cap_line = ""
        self._help_peers = tuple(
            Content.from_markup(self._help_markup(item))
            for item in (None, *self.specs)
        )

    def _show_help(self, spec: Setting | None) -> None:
        help_widget = self.query_one("#settings-group-help", Static)
        help_widget.update(Content.from_markup(self._help_markup(spec)))
        scrollers = self.query("#settings-group-help-scroll")
        if scrollers:
            scrollers.first(VerticalScroll).scroll_home(animate=False)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        self._show_help(self._selected())

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.action_activate()

    def action_activate(self) -> None:
        if isinstance(self.focused, Input):
            return
        if isinstance(self.focused, (Tabs, Tab)):
            self.query_one("#settings-group-list", OptionList).focus()
            return
        spec = self._selected()
        if spec is None:
            return
        if spec.kind == "bool":
            self._apply(spec, not bool(self.scope.get(spec.key)))
            return

        # Reuse the established editors so choice rows keep the same keyboard and
        # focus semantics as the ordinary Settings screen.
        from .settings_screen import (
            APPEARANCE_SETTING_KEYS,
            _AppearanceChoiceEditor,
            _ChoiceEditor,
            _DefaultAudioEditor,
            _DefaultSubtitleEditor,
            _MultiChoiceEditor,
            _TextEditor,
            _TitleDelayEditor,
        )

        if spec.key == "title_delay":
            editor = _TitleDelayEditor(spec, self.scope.get(spec.key))
        elif spec.key == "default_audio":
            editor = _DefaultAudioEditor(spec, self.scope.get(spec.key))
        elif spec.key == "default_subtitle":
            editor = _DefaultSubtitleEditor(spec, self.scope.get(spec.key))
        elif spec.key in APPEARANCE_SETTING_KEYS and spec.options:
            editor = _AppearanceChoiceEditor(spec, self.scope.get(spec.key))
        elif spec.kind == "multi":
            editor = _MultiChoiceEditor(spec, self.scope.get(spec.key))
        elif spec.kind == "choice":
            editor = _ChoiceEditor(spec, self.scope.get(spec.key))
        else:
            editor = _TextEditor(spec, self.scope.get(spec.key))
        self.app.push_screen(editor, lambda value: self._apply(spec, value) if value is not None else None)

    def _apply(self, spec: Setting, value: Any) -> None:
        from .settings_screen import APPEARANCE_SETTING_KEYS, validate_setting_value

        problems = validate_setting_value(spec, value)
        if problems:
            if spec.key in APPEARANCE_SETTING_KEYS:
                clear_fn = getattr(self.app, "clear_appearance_preview", None)
                if callable(clear_fn):
                    clear_fn()
            self.notify(
                "  ·  ".join(problems),
                title=tr("settings.not_saved", label=setting_label(spec)),
                severity="error",
                timeout=10,
            )
            return
        self.scope.set(spec.key, value)
        store_problem = getattr(self.scope._store, "problem", "")
        if store_problem:
            if spec.key in APPEARANCE_SETTING_KEYS:
                clear_fn = getattr(self.app, "clear_appearance_preview", None)
                if callable(clear_fn):
                    clear_fn()
            self.notify(
                store_problem,
                title=tr("settings.not_saved", label=setting_label(spec)),
                severity="error",
                timeout=10,
            )
            self.rebuild()
            return
        if spec.key in APPEARANCE_SETTING_KEYS:
            clear_fn = getattr(self.app, "clear_appearance_preview", None)
            if callable(clear_fn):
                clear_fn(apply=False)
            self.app.apply_theme()
            density_fn = getattr(self.app, "apply_layout_density", None)
            if callable(density_fn):
                density_fn()
        if spec.key == "interface_locale":
            self.app.apply_locale()
        self.rebuild()
        value_label = setting_value(spec, self.scope)
        self.notify(
            tr(
                "settings.changed",
                label=setting_label(spec),
                value=value_label,
            ),
            timeout=4,
        )

    def action_reset(self) -> None:
        if isinstance(self.focused, Input):
            return
        spec = self._selected()
        if spec is not None:
            self._apply(spec, spec.default)

    def go_back(self) -> bool:
        self.dismiss(None)
        return True
