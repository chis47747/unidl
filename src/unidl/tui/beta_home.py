"""Opt-in search-first Home; the classic service-grid Home remains the default."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from rich.text import Text
from textual import events, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Label, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import Worker, WorkerState, get_current_worker

from ..core import exports
from ..core.i18n import (
    cell_width,
    get_translator,
    is_rtl_locale,
    tr,
)
from ..core.service import Service
from ..core.settings import BETA_AUTO_RESULT_TYPES
from ..core.vault import KeyRecord, hex_ids, normalize_hex, split_pair
from .bidi import visual_text
from .chrome import CloseMark, KeyBar, StatusChip
from .filterbox import matches
from .home import HomeScreen
from .input import ClipboardInput
from .search import copy_key_record, local_search_vault_names
from .settings_search import MANAGER_LABELS, SettingHit, find_settings, open_setting_target, setting_index

MODES = (
    "auto", "services", "remote_services", "justwatch", "catalog",
    "url", "open", "exports", "vault", "add_keys", "settings",
)
COMMANDS = {
    "auto": "auto", "service": "services", "services": "services",
    "remote": "remote_services", "remotes": "remote_services", "remote_services": "remote_services",
    "justwatch": "justwatch", "catalog": "catalog", "url": "url", "open": "open",
    "vault": "vault", "settings": "settings",
    "addkeys": "add_keys", "add": "add_keys",
    "exports": "exports", "export": "exports",
}
PAGE_SIZE = 8
AUTO_EXPORT_LIMIT = 3
AUTO_KEY_LIMIT = 3
LOCAL_KEY_LIMIT = 40
MAX_QUERY_CHARS = 64 * 1024
MAX_AUTO_URL_CHARS = 4096


def service_rank(service: type[Service], query: str) -> int:
    names = [service.ID, service.NAME, service.tag(), *service.ALIASES]
    names = [str(name).casefold() for name in names]
    query = query.casefold()
    if query in names:
        return 0
    if any(name.startswith(query) for name in names):
        return 1
    return 2 if matches(query, *names) else 3


def catalog_intents(services: list[type[Service]], query: str) -> list[tuple[type[Service], str]]:
    """Exact service words at either edge suggest a search, never execute it.

    Keep the original keyword slice (including its case and punctuation).
    Longest complete names win at each edge; collisions stay explicit choices.
    """
    query = query.strip()
    if not query or len(query) > MAX_AUTO_URL_CHARS:
        return []
    path = query[1:-1] if len(query) > 1 and query[0] == query[-1] and query[0] in "\"'" else query
    if path.startswith(("/", "~", "\\")) or re.match(r"^[a-zA-Z]:[\\/]", path) or "://" in query:
        return []
    spans = list(re.finditer(r"\S+", query))
    words = tuple(span.group().casefold() for span in spans)
    # Suffix first: "Survivor PMTP"; prefix also accepts "PMTP Survivor".
    edges: tuple[list[tuple[int, type[Service], str]], ...] = ([], [])
    for service in services:
        names = (service.ID, service.NAME, service.tag(), *service.ALIASES)
        for name in dict.fromkeys(names):
            parts = tuple(name.casefold().split())
            count = len(parts)
            if parts == words:
                # A service name by itself still opens that service, not a
                # shorter, overlapping brand's search with the rest as a title.
                return []
            if not service.SUPPORTS_SEARCH or not count or count > len(words):
                continue
            if words[-count:] == parts:
                edges[0].append((count, service, query[:spans[-count].start()].strip()))
            if words[:count] == parts:
                edges[1].append((count, service, query[spans[count - 1].end():].strip()))
    hits: dict[tuple[str, str], tuple[type[Service], str]] = {}
    for edge in edges:
        longest = max((count for count, _service, _query in edge), default=0)
        for count, service, keywords in sorted(edge, key=lambda hit: (hit[1].NAME.casefold(), hit[1].ID, hit[2])):
            if count == longest:
                hits.setdefault((service.ID, keywords), (service, keywords))
    return list(hits.values())


def link_matches(services: list[type[Service]], query: str) -> list[type[Service]]:
    """Only real HTTP(S) links are offered to declared URL-capable services."""
    # Service matchers may be third-party regular expressions. Do not run
    # them on unbounded signed URLs on the UI thread; use explicit routing.
    if len(query) > MAX_AUTO_URL_CHARS:
        return []
    try:
        parsed = urlsplit(query)
    except ValueError:
        return []
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return []
    result = []
    for service in services:
        if not service.SUPPORTS_URL:
            continue
        try:
            if service.matches_url(query):
                result.append(service)
        except (TypeError, ValueError):
            continue
    return result


def preferred_link(services: list[type[Service]], priority: str) -> type[Service] | None:
    """Choose only an unambiguous target. None leaves the choice to the user."""
    if len(services) == 1:
        return services[0]
    local = [s for s in services if not getattr(s, "IS_REMOTE", False)]
    remote = [s for s in services if getattr(s, "IS_REMOTE", False)]
    if local and remote:
        if priority == "local_first" and len(local) == 1:
            return local[0]
        if priority == "remote_first" and len(remote) == 1:
            return remote[0]
    return None


class _ChoicePicker(ModalScreen[object | None]):
    """Small mouse/keyboard picker shared by modes and service scopes."""

    DEFAULT_CSS = """
    _ChoicePicker { align: center middle; background: $base 75%; padding: 2 0; }
    #beta-picker-card {
        width: 64; max-width: 94%; max-height: 100%;
        border: round $rule; background: $recessed; padding: 1 2;
    }
    _ChoicePicker.service-picker #beta-picker-card { width: 52; }
    #beta-picker-head { height: 1; }
    #beta-picker-title { width: 1fr; color: $accent; text-style: bold; }
    #beta-picker-filter { height: 1; min-height: 1; padding: 0 1; margin-top: 1; }
    #beta-picker-list { height: 1fr; min-height: 1; max-height: 14; margin-top: 1; }
    _ChoicePicker.service-picker #beta-picker-list { max-height: 8; }
    """
    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("ctrl+b", "cancel", show=False),
        Binding("up", "cursor(-1)", show=False),
        Binding("down", "cursor(1)", show=False),
    ]

    def __init__(self, title: str, choices: list[tuple[object, str, str]], *, filterable: bool = False):
        super().__init__()
        self.heading = title
        self.choices = choices
        self.filterable = filterable
        self.set_class(filterable, "service-picker")
        self._visible: list[object] = []
        self._query = ""

    def compose(self) -> ComposeResult:
        card = Vertical(id="beta-picker-card")
        # Set the content-sized height before the first layout. Viewport
        # padding and max-height handle resizing without a second fitted frame.
        overhead = 8 if self.filterable else 6
        visible_rows = 8 if self.filterable else 14
        card.styles.height = overhead + min(visible_rows, max(2, len(self.choices)))
        with card:
            with Horizontal(id="beta-picker-head"):
                yield Label(self.heading, id="beta-picker-title")
                yield CloseMark(id="beta-picker-close")
            if self.filterable:
                yield ClipboardInput(placeholder=tr("beta.service_filter"), id="beta-picker-filter")
            yield OptionList(id="beta-picker-list")

    def on_mount(self) -> None:
        signal = getattr(self.app, "theme_changed_signal", None)
        if signal is not None:
            signal.subscribe(self, self._on_theme_changed)
        self.rebuild("")
        self.query_one("#beta-picker-filter" if self.filterable else "#beta-picker-list").focus()

    def on_unmount(self) -> None:
        signal = getattr(self.app, "theme_changed_signal", None)
        if signal is not None:
            signal.unsubscribe(self)

    def _on_theme_changed(self, _theme: object = None) -> None:
        if not self.is_attached or not self.is_mounted:
            return
        options = self.query_one("#beta-picker-list", OptionList)
        highlighted = options.highlighted
        self.rebuild(self._query)
        if highlighted is not None and self._visible:
            options.highlighted = min(highlighted, len(self._visible) - 1)

    def rebuild(self, query: str) -> None:
        self._query = query
        options = self.query_one("#beta-picker-list", OptionList)
        options.clear_options()
        self._visible = []
        for value, label, detail in self.choices:
            if not matches(query, label, detail):
                continue
            self._visible.append(value)
            text = Text(label, no_wrap=True, overflow="ellipsis")
            if detail:
                text.append(f"  {detail}", style=self.app.palette.dim)
            options.add_option(Option(text))
        if self._visible:
            options.highlighted = 0
        else:
            options.add_option(Option(Text(tr("beta.none")), disabled=True))

    def on_input_changed(self, event: ClipboardInput.Changed) -> None:
        event.stop()
        self.rebuild(event.value)

    def on_input_submitted(self, event: ClipboardInput.Submitted) -> None:
        event.stop()
        self.take()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.take()

    def take(self) -> None:
        index = self.query_one("#beta-picker-list", OptionList).highlighted
        if index is not None and index < len(self._visible):
            self.dismiss(self._visible[index])

    def action_cursor(self, delta: int) -> None:
        options = self.query_one("#beta-picker-list", OptionList)
        (options.action_cursor_down if delta > 0 else options.action_cursor_up)()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True


class _SearchInput(ClipboardInput):
    BINDINGS = [
        Binding("ctrl+u", "clear_query", show=False),
        Binding("backspace", "delete_query(-1)", show=False),
        Binding("delete", "delete_query(1)", show=False),
    ]

    def replace(self, text: str, start: int, end: int) -> None:
        start, end = sorted((max(0, start), min(len(self.value), end)))
        if len(self.value) - (end - start) + len(text) > MAX_QUERY_CHARS:
            self.notify(tr("beta.input_too_long", limit=MAX_QUERY_CHARS), severity="warning")
            return
        super().replace(text, start, end)

    def action_clear_query(self) -> None:
        self.value = ""

    def action_delete_query(self, direction: int) -> None:
        # Only a new deletion while already empty clears the mode. Deleting
        # the final character, a selection, or text at a boundary edits normally.
        if not self.value:
            self.post_message(self.ModeResetRequested())
        elif direction < 0:
            self.action_delete_left()
        else:
            self.action_delete_right()

    class ModeResetRequested(Message):
        pass

    class ModesRequested(Message):
        pass

    class MoveResult(Message):
        def __init__(self, delta: int):
            super().__init__()
            self.delta = delta

    class PageResult(Message):
        def __init__(self, delta: int):
            super().__init__()
            self.delta = delta

    def on_key(self, event: events.Key) -> None:
        if event.character == "/" and not self.value:
            event.stop()
            event.prevent_default()
            # Retain a literal slash on cancel, so manually typed absolute paths
            # remain possible. Paste events never go through this handler.
            self.value = "/"
            self.cursor_position = 1
            self.post_message(self.ModesRequested())
        elif event.key in {"up", "down"}:
            event.stop()
            event.prevent_default()
            self.post_message(self.MoveResult(1 if event.key == "down" else -1))
        elif event.key in {"pageup", "pagedown"}:
            event.stop()
            event.prevent_default()
            self.post_message(self.PageResult(1 if event.key == "pagedown" else -1))


@dataclass(frozen=True)
class _ExportHit:
    path: Path
    label: str
    relative: str
    service: str
    count: int
    search_text: str
    readable: bool


@dataclass(frozen=True)
class _Result:
    kind: str
    label: str
    detail: str = ""
    service: type[Service] | None = None
    setting: SettingHit | None = None
    export_path: Path | None = None
    record: KeyRecord | None = None
    search_query: str | None = None

    @property
    def category(self) -> str | None:
        """Shared provenance for Auto visibility checks and result badges."""
        return {
            "service": "services", "remote_service": "remote_services",
            "export": "exports", "exports": "exports",
            "key": "vault", "vault": "vault", "setting": "settings",
            "justwatch": "justwatch", "catalog": "catalog",
            "url": "url", "long_url": "url",
        }.get(self.kind)

    @property
    def identity(self):
        if self.record is not None:
            record = self.record
            return self.kind, record.service, record.kid, record.key, record.title, record.created_at
        identity = (self.search_query if self.search_query is not None else
                    self.setting.identity if self.setting else str(self.export_path) if self.export_path else self.label)
        return self.kind, self.service.ID if self.service else "", identity


def _looks_like_path(query: str) -> bool:
    """True for POSIX, home, UNC or Windows drive paths (including quoted ones)."""
    raw = query.strip()
    if len(raw) > 1 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]
    if not raw:
        return False
    if raw.startswith(("/", "~", "\\")):
        return True
    return len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in "\\/"


class BetaHomeScreen(HomeScreen, inherit_bindings=False):
    USES_SERVICE_GRID = False
    BINDINGS = [
        Binding("tab", "app.focus_next", show=False),
        Binding("shift+tab", "app.focus_previous", show=False),
        Binding("ctrl+c,super+c", "screen.copy_text", show=False),
        Binding("ctrl+b", "app.global_back", show=False),
        Binding("ctrl+s", "app.global_settings", show=False),
        Binding("ctrl+f", "app.global_search", show=False),
        Binding("escape", "app.global_quit", show=False),
        Binding("up", "move_result(-1)", show=False),
        Binding("down", "move_result(1)", show=False),
        Binding("pageup", "page_result(-1)", show=False),
        Binding("pagedown", "page_result(1)", show=False),
        Binding("ctrl+r", "reload_service", show=False),
        Binding("ctrl+e", "toggle_pin_service", "Pin / Unpin", show=False),
        Binding("ctrl+y", "copy_key", show=False),
    ]

    class ExportsIndexed(Message):
        def __init__(self, generation: int, hits: list[_ExportHit], failed: bool):
            super().__init__()
            self.generation, self.hits, self.failed = generation, hits, failed

    class LocalKeysFound(Message):
        def __init__(self, generation: int, records: list[KeyRecord], failed: bool):
            super().__init__()
            self.generation, self.records, self.failed = generation, records, failed

    def __init__(self):
        super().__init__()
        self.search_mode = "auto"
        self.catalog_service: type[Service] | None = None
        self.target_service: type[Service] | None = None
        self._results: list[_Result] = []
        self._result_prompts: list[Text] = []
        self._rendered_locale = ""
        self._index: list[SettingHit] = []
        self._index_signature = None
        self._page_size = PAGE_SIZE
        self._navigated = False
        self._rebuilding_results = False
        self._export_hits: list[_ExportHit] = []
        self._export_folder: Path | None = None
        self._export_generation = 0
        self._exports_loading = False
        self._exports_failed = False
        self._exports_settled = False
        self._local_key_signature = None
        self._local_key_generation = 0
        self._local_key_records: list[KeyRecord] = []
        self._local_keys_loading = False
        self._local_keys_failed = False
        self._local_keys_settled = False

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        with Vertical(id="beta-body"):
            with VerticalScroll(id="setup-notes"):
                yield StatusChip("open_download_location", id="download-setup-note")
                yield StatusChip("pick_cdm", id="setup-note")
                yield StatusChip("app.global_settings", id="service-setup-note")
            with Horizontal(id="beta-content"):
                with Vertical(id="beta-column"):
                    yield Static(tr("beta.title"), id="beta-heading")
                    with Horizontal(id="beta-card"):
                        mode_btn = Button("", id="beta-mode")
                        search_input = _SearchInput(id="filter", max_length=MAX_QUERY_CHARS)
                        clear_btn = Button("×", id="beta-clear", tooltip=tr("beta.clear"))
                        submit_btn = Button(tr("beta.submit"), id="beta-submit")
                        ordered = (
                            (submit_btn, clear_btn, search_input, mode_btn)
                            if is_rtl_locale()
                            else (mode_btn, search_input, clear_btn, submit_btn)
                        )
                        yield from ordered
                    yield Static(tr("beta.hint"), id="beta-hint")
                    yield Horizontal(id="recent-bar")
                    yield Static("", id="beta-summary")
                    yield Static("", id="beta-empty")
                    yield OptionList(id="beta-results")
        yield KeyBar(*self._key_pairs())

    def _key_pairs(self) -> tuple[tuple[str, str], ...]:
        return (
            ("enter", tr("beta.submit")), ("/", tr("beta.commands")),
            ("↑↓", "move"), ("^f", "search"), ("^s", "settings"), ("^p", "commands"),
        ) + (
            (("^r", "look again"),)
            if self.search_mode in {"exports", "vault", "remote_services"}
            else ()
        ) + (
            (("^y", "copy key"),) if self.search_mode in {"auto", "vault"} else ()
        )

    def on_mount(self, event: events.Mount) -> None:
        # Rich prompts carry literal inks, so repaint them on a live theme
        # change as well as on query/locale updates.
        self.app.theme_changed_signal.subscribe(self, lambda _theme: self.rebuild())
        self._rendered_locale = get_translator().locale
        self._render_caption()
        self.refresh_banner()
        self.refresh_env()
        self._fit_beta()
        self._render_mode()
        self.rebuild()
        self.focus_search()
        self.check_updates()

    def on_unmount(self) -> None:
        signal = getattr(self.app, "theme_changed_signal", None)
        if signal is not None:
            signal.unsubscribe(self)

    def on_resize(self, event: events.Resize) -> None:
        self.refresh_banner()
        self._fit_statusline()
        self._fit_beta()
        self._render_setup_note()
        self._refresh_recent_bar(visible=not self._query() and self.search_mode == "auto")

    def _fit_beta(self) -> None:
        self.set_class(self.size.width < 80, "narrow")
        density = getattr(self.app, "density_mode", "auto")
        if density == "compact":
            compact = True
        elif density == "comfortable":
            compact = bool(self.size.height and self.size.height < 26)
        else:
            compact = self.size.height < 32
        self.set_class(compact, "compact")

    def _fit_statusline(self) -> None:
        super()._fit_statusline()
        columns = self.query("#beta-column")
        rows = self.query("#statusline")
        # Readiness/import workers may finish while the screen is unmounting:
        # the header can already be gone even if the body is still attached.
        if not columns or not rows:
            return
        available = max(1, (self.size.width or self.app.size.width) - 4)
        visible = [child for child in rows.first().children if child.display]
        width = available
        if available >= 76 and visible:
            # Match the visible CDM-to-import text span, not the full-width
            # status container. Measure before layout so the first paint fits.
            width = sum(cell_width(child.render().plain) + child.styles.gutter.width
                        + child.styles.margin.width for child in visible)
            width -= visible[0].styles.padding.left + visible[-1].styles.padding.right
            width = min(available, max(72, width))
        columns.first().styles.width = width

    def on_screen_resume(self, event) -> None:
        if self._skip_resume_refresh:
            self._skip_resume_refresh = False
            self.call_later(self.app.refresh_home_interface)
            return
        if self._rendered_locale != get_translator().locale:
            self.relocalize()
        else:
            self.refresh_after_settings()
        self.call_later(self.app.refresh_home_interface)

    def refresh_after_settings(self) -> None:
        self.refresh_env()
        self._render_mode()
        if self.search_mode == "exports" or self.search_mode == "auto" and self._auto_shows("exports") and self._export_folder is not None:
            self._refresh_exports(force=True)
        self._refresh_local_keys(force=True)
        self.rebuild()

    def _sync_card_direction(self) -> None:
        cards = self.query("#beta-card")
        if not cards:
            return
        card = cards.first(Horizontal)
        mode_btn = self.query_one("#beta-mode", Button)
        search_input = self.query_one("#filter", _SearchInput)
        clear_btn = self.query_one("#beta-clear", Button)
        submit_btn = self.query_one("#beta-submit", Button)
        wanted = (
            [submit_btn, clear_btn, search_input, mode_btn]
            if is_rtl_locale()
            else [mode_btn, search_input, clear_btn, submit_btn]
        )
        if list(card.children) == wanted:
            return
        for index, child in enumerate(wanted):
            if child.parent is card:
                card.move_child(child, before=index)

    def relocalize(self) -> None:
        from .chrome import refresh_locale_widgets

        self._rendered_locale = get_translator().locale
        refresh_locale_widgets(self)
        self._sync_card_direction()
        self._render_caption()
        self.refresh_env()
        self.query_one("#beta-heading", Static).update(tr("beta.title"))
        self.query_one("#beta-hint", Static).update(tr("beta.hint"))
        submit = self.query_one("#beta-submit", Button)
        submit.label = tr("beta.submit")
        submit.refresh(layout=True)
        self.query_one("#beta-clear", Button).tooltip = tr("beta.clear")
        self.query_one(KeyBar).render_pairs(*self._key_pairs())
        self._render_mode()
        if self.search_mode == "exports" or self.search_mode == "auto" and self._auto_shows("exports") and self._export_folder is not None:
            self._refresh_exports(force=True)
        self._refresh_local_keys(force=True)
        self.rebuild()

    def _service_scope(self) -> type[Service] | None:
        attribute = {"catalog": "catalog_service", "open": "target_service"}.get(self.search_mode)
        if attribute is None:
            return None
        previous = getattr(self, attribute)
        if previous is None:
            return None
        # A setting change can unregister a service, and a code reload can
        # replace its class. Never keep routing to a stale or disabled scope.
        service = next((item for item in self.app.all_services if item.ID == previous.ID), None)
        supported = service is not None and (
            service.SUPPORTS_URL if self.search_mode == "open" else service.SUPPORTS_SEARCH
        )
        setattr(self, attribute, service if supported else None)
        return getattr(self, attribute)

    def _render_mode(self) -> None:
        label = tr(
            f"beta.mode.{self.search_mode}",
            default="Remote services" if self.search_mode == "remote_services" else self.search_mode,
        )
        caption = label
        service = self._service_scope()
        if service is not None:
            svc_label = (
                f"{service.NAME} ({tr('home.remote.badge', default='Remote')})"
                if getattr(service, "IS_REMOTE", False)
                else service.NAME
            )
            label += f" · {svc_label}"
            # Keep the explicitly chosen service visible in the narrower button.
            caption = f"{tr('keys.open')} · {svc_label}" if self.search_mode == "open" else label
        button = self.query_one("#beta-mode", Button)
        rendered = Text(caption + " ▾")
        # Auto-width controls only need a layout when the caption changes.
        if button.label != rendered:
            button.label = rendered
            button.refresh(layout=True)
        button.tooltip = label
        self.query_one("#filter", _SearchInput).placeholder = tr(
            f"beta.placeholder.{self.search_mode}",
            default="Search remote services…" if self.search_mode == "remote_services" else "",
        )

    def action_focus_search(self) -> None:
        self.focus_search()

    def focus_search(self) -> None:
        self.query_one("#filter", _SearchInput).focus()

    def on__search_input_modes_requested(self, event: _SearchInput.ModesRequested) -> None:
        event.stop()
        self.choose_mode()

    def on__search_input_mode_reset_requested(self, event: _SearchInput.ModeResetRequested) -> None:
        event.stop()
        if self.query_one("#filter", _SearchInput).value or self.search_mode == "auto":
            return
        if self.search_mode == "catalog":
            self.catalog_service = None
        elif self.search_mode == "open":
            self.target_service = None
        self.set_mode("auto")

    def on__search_input_move_result(self, event: _SearchInput.MoveResult) -> None:
        event.stop()
        self.action_move_result(event.delta)

    def on__search_input_page_result(self, event: _SearchInput.PageResult) -> None:
        event.stop()
        self.action_page_result(event.delta)

    def choose_mode(self) -> None:
        def chosen(value):
            if value == "schedule":
                if self.query_one("#filter", _SearchInput).value == "/":
                    self.query_one("#filter", _SearchInput).value = ""
                self.app.action_open_schedule()
                return
            if value == "tasks":
                if self.query_one("#filter", _SearchInput).value == "/":
                    self.query_one("#filter", _SearchInput).value = ""
                self.app.action_open_transfers()
                return
            if value not in MODES:
                self.focus_search()
                return
            if self.query_one("#filter", _SearchInput).value == "/":
                self.query_one("#filter", _SearchInput).value = ""
            self.set_mode(value)

        choices = [
            (
                mode,
                tr(
                    f"beta.mode.{mode}",
                    default="Remote services" if mode == "remote_services" else mode,
                ),
                "/" + {"services": "service", "remote_services": "remote", "add_keys": "addkeys"}.get(mode, mode),
            )
            for mode in MODES
        ]
        choices.append(
            ("schedule", tr("schedule.title", default="Scheduled downloads"), "/schedule")
        )
        choices.append(
            ("tasks", tr("transfers.title", default="Transfers & history"), "/tasks")
        )
        self.app.push_screen(_ChoicePicker(tr("beta.commands"), choices), chosen)

    def set_mode(self, mode: str) -> None:
        self.search_mode = mode
        self._navigated = False
        self._page_size = PAGE_SIZE
        self._render_mode()
        if mode == "exports":
            self._refresh_exports(force=True)
        self.query_one(KeyBar).render_pairs(*self._key_pairs())
        self.rebuild(preserve_selection=False)
        self.focus_search()
        if mode in {"catalog", "open"}:
            self.choose_service(for_open=mode == "open")

    def choose_service(
        self, *, run_query: str | None = None, setting: SettingHit | None = None,
        for_open: bool = False,
    ) -> None:
        pool = self.app.services if setting is not None else self.app.all_services
        candidates = [
            service for service in pool
            if setting is not None or (service.SUPPORTS_URL if for_open else service.SUPPORTS_SEARCH)
        ]

        def chosen(service):
            if service is None:
                self.focus_search()
                return
            if setting is not None:
                self._open_setting(setting, service)
                return
            if for_open:
                self.target_service = service
            else:
                self.catalog_service = service
            self._render_mode()
            self.rebuild()
            self.focus_search()
            if run_query:
                if for_open:
                    self.app.open_service(service, target=run_query)
                else:
                    self.app.open_service(service, search=run_query)

        badge = tr("home.remote.badge", default="Remote")
        self.app.push_screen(_ChoicePicker(
            tr("beta.choose_service"),
            [
                (
                    service,
                    f"{service.NAME} ({badge})" if getattr(service, "IS_REMOTE", False) else service.NAME,
                    service.ID,
                )
                for service in candidates
            ],
            filterable=True,
        ), chosen)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "beta-mode":
            self.choose_mode()
        elif event.button.id == "beta-submit":
            self.submit()
        elif event.button.id == "beta-clear":
            self.query_one("#filter", _SearchInput).action_clear_query()
            self.focus_search()

    def on_input_changed(self, event: _SearchInput.Changed) -> None:
        event.stop()
        event.prevent_default()
        # A burst of paste/edit events can queue stale values. Rebuild only
        # for the current value, without delaying Enter or the clear control.
        if event.value != self.query_one("#filter", _SearchInput).value:
            return
        self._navigated = False
        self._page_size = PAGE_SIZE
        self.rebuild(preserve_selection=False)

    def on_input_submitted(self, event: _SearchInput.Submitted) -> None:
        event.stop()
        event.prevent_default()
        self.submit()

    def _query(self) -> str:
        return self.query_one("#filter", _SearchInput).value.strip()

    @property
    def key_candidate(self) -> str:
        """Only the explicit writer mode may seed manual entry from Home."""
        return self._query() if self.search_mode == "add_keys" and self.is_mounted else ""

    def _setting_hits(self, query: str) -> list[SettingHit]:
        signature = (tuple((service.ID, id(service)) for service in self.app.services),
                     str(self.app.globals.get("interface_locale")))
        if signature != self._index_signature:
            self._index = setting_index(self.app)
            self._index_signature = signature
        return find_settings(self._index, query)

    def _setting_row(self, hit: SettingHit) -> _Result:
        scope = hit.service.NAME if hit.service else tr(
            MANAGER_LABELS[hit.target[0]] if hit.target else
            "beta.shared" if hit.scope == "shared" else "settings.global",
        )
        return _Result("setting", hit.label, f"{scope} · {hit.key}", setting=hit)

    def _key_query(self, query: str) -> bool:
        return bool(normalize_hex(query) or split_pair(query) or hex_ids(query))

    def _auto_shows(self, kind: str) -> bool:
        return kind in (self.app.globals.get("beta_auto_results", BETA_AUTO_RESULT_TYPES) or ())

    def _refresh_local_keys(self, *, force: bool = False) -> None:
        query = self._query()
        eligible = bool(query and query != "/" and (
            self.search_mode == "vault" or self.search_mode == "auto" and self._auto_shows("vault")
            and not _looks_like_path(query)
            and not query[:8].lower().startswith(("http://", "https://"))
        ))
        names = local_search_vault_names(self.app) if eligible else ()
        signature = (query, names, id(self.app.vaults)) if eligible else None
        if not force and signature == self._local_key_signature:
            return
        if signature != self._local_key_signature:
            # A different query/source must never inherit another query's keys.
            # A same-query refresh keeps its snapshot until the replacement is ready.
            self._local_key_records = []
            self._local_keys_settled = False
            self._local_keys_failed = False
        self._local_key_signature = signature
        self._local_key_generation += 1
        self._local_keys_loading = bool(eligible and names != ())
        if self._local_keys_loading:
            self._search_local_keys(query, names, self._local_key_generation)
        else:
            self.workers.cancel_group(self, "beta-local-key-search")

    @work(exclusive=True, group="beta-local-key-search", description="Search selected local vaults")
    async def _search_local_keys(self, query: str, names: tuple[str, ...] | None, generation: int) -> None:
        # Coalesce rapid edits, then perform only local SQLite work off the UI
        # thread. Generation checks discard results from an earlier query/mode.
        await asyncio.sleep(0.1)
        failed = False
        try:
            records = await asyncio.to_thread(
                self.app.vaults.find_local, query, limit=LOCAL_KEY_LIMIT, local_names=names,
            )
        except Exception:  # noqa: BLE001 - a local database error belongs in the UI, not a crash
            records, failed = [], True
        self.post_message(self.LocalKeysFound(generation, records, failed))

    def on_beta_home_screen_local_keys_found(self, event: LocalKeysFound) -> None:
        event.stop()
        if event.generation != self._local_key_generation:
            return
        changed = (not self._local_keys_settled or self._local_key_records != event.records
                   or self._local_keys_failed != event.failed)
        self._local_key_records = event.records
        self._local_keys_loading, self._local_keys_failed = False, event.failed
        self._local_keys_settled = True
        results = self.query("#beta-results")
        if changed and self.search_mode in {"auto", "vault"} and results:
            self.rebuild(preserve_selection=self._navigated or results.first().has_focus)

    def _local_key_rows(self) -> list[_Result]:
        return [_Result("key", record.pair(),
                        " · ".join(part for part in (
                            tr("search.section.local_keys"), record.service,
                            record.title or tr("search.unknown_title"), record.created_at[:10],
                        ) if part), record=record) for record in self._local_key_records]

    def _refresh_exports(self, *, force: bool = False) -> None:
        folder = Path(self.app.config.paths.exports)
        if folder == self._export_folder and not force:
            return
        if folder != self._export_folder:
            self._export_hits = []
            self._exports_settled = False
            self._exports_failed = False
        self._export_folder = folder
        self._export_generation += 1
        self._exports_loading = True
        self._index_exports(folder, self._export_generation)

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if event.state not in {WorkerState.CANCELLED, WorkerState.ERROR}:
            return
        group = event.worker.group
        if group == "beta-export-index":
            active = any(
                worker.group == group and worker.state in {WorkerState.PENDING, WorkerState.RUNNING}
                for worker in self.workers
            )
            if not active:
                self._exports_loading = False
        elif group == "beta-local-key-search":
            active = any(
                worker.group == group and worker.state in {WorkerState.PENDING, WorkerState.RUNNING}
                for worker in self.workers
            )
            if not active:
                self._local_keys_loading = False

    @work(thread=True, exclusive=True, group="beta-export-index")
    def _index_exports(self, folder: Path, generation: int) -> None:
        hits: list[_ExportHit] = []
        failed = False
        worker = get_current_worker()
        try:
            for path, info in exports.scan_index(folder):
                if worker.is_cancelled:
                    return
                relative = str(path.relative_to(folder))
                service = info.service if info else ""
                # Keep only display/search metadata here, never keys, headers,
                # cookies or manifest URLs. Selection re-reads the source file.
                hits.append(_ExportHit(
                    path, info.label if info and info.label else path.stem, relative, service,
                    info.count if info else 0,
                    " ".join((relative, service, info.terms if info else "")),
                    info is not None,
                ))
        except Exception:  # noqa: BLE001 - a failed folder scan must not take down the TUI
            failed = True
        if not worker.is_cancelled:
            self.post_message(self.ExportsIndexed(generation, hits, failed))

    def on_beta_home_screen_exports_indexed(self, event: ExportsIndexed) -> None:
        event.stop()
        if event.generation != self._export_generation:
            return
        changed = (not self._exports_settled or self._export_hits != event.hits
                   or self._exports_failed != event.failed)
        self._export_hits = event.hits
        self._exports_loading, self._exports_failed = False, event.failed
        self._exports_settled = True
        results = self.query("#beta-results")
        if changed and self.search_mode in {"auto", "exports"} and results:
            # A cold Auto scan initially shows fallback search actions. Prefer
            # the new first match unless the user has already chosen a result.
            preserve = self.search_mode == "exports" or self._navigated or results.first().has_focus
            self.rebuild(preserve_selection=preserve)

    def _export_rows(self, query: str) -> list[_Result]:
        return [
            _Result("export", hit.label,
                    " · ".join(part for part in (
                        hit.service, tr("delivery.titles_n", count=hit.count) if hit.readable else tr("import.cannot"),
                        hit.relative,
                    ) if part), export_path=hit.path)
            for hit in self._export_hits if matches(query, hit.search_text)
        ]

    async def action_reload_service(self) -> None:
        if self.search_mode == "remote_services":
            self.app.trigger_remote_services_refresh(manual=True)
            self.rebuild()
        elif self.search_mode == "exports":
            self._refresh_exports(force=True)
            self.rebuild()
        elif self.search_mode == "vault":
            self._refresh_local_keys(force=True)
            self.rebuild()
        else:
            await super().action_reload_service()

    def refresh_remote_services_ui(self, *, rebuild: bool = False) -> None:
        if not self.is_attached or not self.is_mounted:
            return
        if rebuild or self.search_mode in {"remote_services", "auto", "url"}:
            self.rebuild(preserve_selection=True)

    @staticmethod
    def _remote_service_detail(service: type[Service]) -> str:
        desc = getattr(service, "REMOTE_DESCRIPTOR", None)
        source = getattr(service, "REMOTE_SOURCE_NAME", "") or tr(
            "home.remote.badge", default="Remote"
        )
        bits = [source]
        if desc is not None and getattr(desc, "version", ""):
            bits.append(f"v{desc.version}")
        if (
            desc is not None
            and getattr(desc, "min_client_version", "")
            and callable(getattr(desc, "is_client_supported", None))
            and not desc.is_client_supported()
        ):
            bits.append(
                tr(
                    "home.remote.requires_version",
                    default=f"Requires UniDL ≥ {desc.min_client_version}",
                    min_version=desc.min_client_version,
                )
            )
        raw_id = getattr(service, "REMOTE_SERVICE_ID", "") or service.ID
        if raw_id:
            bits.append(raw_id)
        return " · ".join(bits)

    def _remote_service_rows(self, query: str, pinned_pos: dict[str, int]) -> list[_Result]:
        if query:
            matches_list = [svc for svc in self.app.remote_services if service_rank(svc, query) < 3]
        else:
            matches_list = list(self.app.remote_services)
        matches_list.sort(
            key=lambda service: (
                service_rank(service, query) if query else 0,
                0 if service.ID in pinned_pos else 1,
                pinned_pos.get(service.ID, 9999),
                service.NAME.casefold(),
            )
        )
        return [
            _Result(
                "remote_service",
                f"★ {service.NAME}" if service.ID in pinned_pos else service.NAME,
                self._remote_service_detail(service),
                service=service,
            )
            for service in matches_list
        ]

    def action_toggle_pin_service(self) -> None:
        options = self.query_one("#beta-results", OptionList)
        idx = options.highlighted
        if idx is None or not (0 <= idx < len(self._results)):
            return
        row = self._results[idx]
        if row.service is None:
            return
        pinned = self.app.toggle_pin_service(row.service)
        self.rebuild(preserve_selection=True)
        msg = (
            tr("home.notify.pinned", name=row.service.NAME, default=f"Pinned {row.service.NAME}")
            if pinned
            else tr("home.notify.unpinned", name=row.service.NAME, default=f"Unpinned {row.service.NAME}")
        )
        self.notify(msg, timeout=2)

    def rebuild(self, *, preserve_selection: bool = True) -> None:
        found = self.query("#beta-results")
        if not found:
            return
        options = found.first(OptionList)
        field = self.query_one("#filter", _SearchInput)
        self.query_one("#beta-clear", Button).set_class(bool(field.value), "has-query")
        self._refresh_local_keys()
        previous = options.highlighted if preserve_selection else None
        wanted = self._results[previous].identity if previous is not None and previous < len(self._results) else None
        scroll_y = options.scroll_y if preserve_selection else 0
        query = self._query()
        mode = self.search_mode
        self._refresh_recent_bar(visible=not query and mode == "auto")
        rows = []
        if mode == "add_keys":
            rows = [_Result("add_keys", tr("beta.action.add_keys"))]
        elif mode == "exports":
            self._refresh_exports()
            rows = self._export_rows(query)
        elif mode == "remote_services":
            pinned_ids = self.app.pinned_service_ids() if hasattr(self.app, "pinned_service_ids") else ()
            pinned_pos = {sid: pos for pos, sid in enumerate(pinned_ids)}
            slash_rows = self._slash_command_rows(query) if query and query != "/" else []
            if slash_rows:
                rows = slash_rows
            else:
                refresh_label = (
                    f"↻ {tr('home.remote.syncing', default='Syncing…')}"
                    if getattr(self.app, "_remote_services_refreshing", False)
                    else f"↻ {tr('beta.action.refresh_remote', default='Refresh remote services')}"
                )
                refresh_detail = tr(
                    "beta.action.refresh_remote_detail",
                    count=len(self.app.remote_services),
                    default=f"{len(self.app.remote_services)} cached · sync updates from Remote UniDL & custom URSP servers",
                )
                remote_rows = self._remote_service_rows("" if query == "/" else query, pinned_pos)
                rows = [_Result("remote_refresh", refresh_label, refresh_detail), *remote_rows]
        elif query and query != "/":
            slash_rows = self._slash_command_rows(query)
            if slash_rows:
                rows = slash_rows
            elif mode == "url" or mode == "auto" and query[:8].lower().startswith(("http://", "https://")):
                if mode == "auto" and not self._auto_shows("url"):
                    rows = []
                elif len(query) > MAX_AUTO_URL_CHARS and query[:8].lower().startswith(("http://", "https://")):
                    rows = [_Result("long_url", tr("beta.action.open"), tr("beta.long_url"))]
                else:
                    badge = tr("home.remote.badge", default="Remote")
                    rows = [
                        _Result(
                            "url",
                            f"{service.NAME} ({badge})" if getattr(service, "IS_REMOTE", False) else service.NAME,
                            self._remote_service_detail(service) if getattr(service, "IS_REMOTE", False) else service.ID,
                            service=service,
                        )
                        for service in link_matches(self.app.all_services, query)
                    ]
            elif mode == "vault" or (mode == "auto" and self._auto_shows("vault") and self._key_query(query)):
                key_rows = self._local_key_rows()
                if mode == "auto":
                    key_rows = key_rows[:AUTO_KEY_LIMIT]
                rows = [_Result("vault", tr("beta.action.vault")), *key_rows]
            elif mode == "justwatch":
                rows = [_Result("justwatch", tr("beta.action.justwatch"))]
            elif mode in {"catalog", "open"}:
                service = self._service_scope()
                label = service.NAME if service else tr("beta.choose_service")
                rows = [_Result(mode, tr(f"beta.action.{mode}"), label)]
            elif mode == "settings":
                rows = [self._setting_row(hit) for hit in self._setting_hits(query)]
            elif mode in {"auto", "services"}:
                pinned_ids = self.app.pinned_service_ids() if hasattr(self.app, "pinned_service_ids") else ()
                pinned_pos = {sid: pos for pos, sid in enumerate(pinned_ids)}
                services = [service for service in self.app.home_services if service_rank(service, query) < 3
                            and (mode == "services" or self._auto_shows("services"))]
                services.sort(
                    key=lambda service: (
                        service_rank(service, query),
                        0 if service.ID in pinned_pos else 1,
                        pinned_pos.get(service.ID, 9999),
                        service.NAME.casefold(),
                    )
                )
                local_rows = [
                    _Result(
                        "service",
                        f"★ {service.NAME}" if service.ID in pinned_pos else service.NAME,
                        service.ID,
                        service=service,
                    )
                    for service in services
                ]
                remote_rows = (
                    self._remote_service_rows(query, pinned_pos)
                    if mode == "auto" and self._auto_shows("remote_services")
                    else []
                )
                rows = local_rows
                if mode == "auto" and not _looks_like_path(query):
                    badge = tr("home.remote.badge", default="Remote")
                    scoped_searches = [
                        _Result(
                            "catalog",
                            tr(
                                "beta.action.catalog_scoped",
                                query=keywords,
                                service=(
                                    f"{service.NAME} ({badge})"
                                    if getattr(service, "IS_REMOTE", False)
                                    else service.NAME
                                ),
                            ),
                            self._remote_service_detail(service) if getattr(service, "IS_REMOTE", False) else service.ID,
                            service=service,
                            search_query=keywords,
                        )
                        for service, keywords in catalog_intents(self.app.all_services, query)
                    ] if self._auto_shows("catalog") else []
                    key_rows = self._local_key_rows()[:AUTO_KEY_LIMIT] if self._auto_shows("vault") else []
                    svc_cap = 3 if key_rows else 5
                    priority = self.app.config.remote_unidl_config().services_priority
                    if remote_rows and local_rows:
                        if priority == "remote_first":
                            combined_svcs = remote_rows[:3] + local_rows[:3]
                        else:
                            combined_svcs = local_rows[:3] + remote_rows[:3]
                    elif remote_rows:
                        combined_svcs = remote_rows[:svc_cap]
                    else:
                        combined_svcs = local_rows[:svc_cap]
                    rows = scoped_searches + combined_svcs
                    rows.extend(key_rows)
                    if key_rows:
                        rows.append(_Result("vault", tr("beta.action.vault")))
                    if self._auto_shows("exports"):
                        self._refresh_exports()
                        export_rows = self._export_rows(query)
                        rows.extend(export_rows[:AUTO_EXPORT_LIMIT])
                        if len(export_rows) > AUTO_EXPORT_LIMIT:
                            rows.append(_Result("exports", tr("beta.mode.exports"),
                                                tr("beta.results", count=len(export_rows))))
                    if self._auto_shows("settings"):
                        rows.extend(self._setting_row(hit) for hit in self._setting_hits(query)[:3])
                    for kind in ("justwatch", "catalog"):
                        if self._auto_shows(kind):
                            rows.append(_Result(kind, tr(f"beta.action.{kind}")))
        if query and query != "/" and (
            mode in {"url", "exports"}
            or (mode == "auto" and self._auto_shows("exports"))
        ):
            pasted = self._resolve_export_path(query)
            if pasted is not None and not any(
                row.export_path is not None and row.export_path == pasted for row in rows
            ):
                rows.insert(0, _Result("export", pasted.name, str(pasted), export_path=pasted))
        visible = rows[:self._page_size]
        if len(rows) > len(visible):
            visible.append(_Result("more", tr("search.load_more"), str(len(rows) - len(visible))))
        prompts = [self._result_prompt(row) for row in visible]
        self._rebuilding_results = True
        try:
            if visible != self._results or prompts != self._result_prompts:
                options.clear_options()
                options.add_options(Option(prompt) for prompt in prompts)
            self._results, self._result_prompts = visible, prompts
            was_focused = options.has_focus
            options.display = bool(visible)
            if not visible and was_focused:
                self.focus_search()
            empty = self.query_one("#beta-empty", Static)
            empty.display = bool(not visible and (mode == "exports" or query and query != "/"))
            if empty.display:
                message = "beta.none"
                if mode == "exports":
                    if self._exports_loading and not self._exports_settled:
                        message = "beta.exports_loading"
                    elif self._exports_failed:
                        message = "beta.exports_failed"
                    elif not query:
                        message = "import.empty"
                elif mode == "url" and query:
                    message = "beta.no_url_match"
                if empty.content != tr(message):
                    empty.update(tr(message))
            if visible:
                options.highlighted = next((i for i, row in enumerate(visible) if row.identity == wanted), 0)
                options.scroll_to(y=scroll_y, animate=False)
        finally:
            self._rebuilding_results = False
        summary = self.query_one("#beta-summary", Static)
        summary.display = bool(visible or mode == "vault" and query)
        status = tr("beta.results", count=len(rows)) if visible else ""
        if mode == "vault" and query:
            if self._local_keys_loading and not self._local_keys_settled:
                status = tr("beta.local_keys_loading")
            elif self._local_keys_failed:
                status = tr("beta.local_keys_failed")
            elif self._local_key_signature and self._local_key_signature[1] == ():
                status = tr("search.vault_off")
            elif not self._local_key_records:
                status = tr("search.no_key_matches")
        if summary.content != status:
            summary.update(status)

    def _result_prompt(self, row: _Result) -> Text:
        text = Text(no_wrap=True, overflow="ellipsis") if row.kind in {"export", "key"} or row.search_query is not None else Text()
        if self.search_mode == "auto" and row.category is not None:
            cat_label = tr(
                f"beta.category.{row.category}",
                default="Remote" if row.category == "remote_services" else row.category,
            )
            cat_style = getattr(self.app.palette, f"search_{row.category}", self.app.palette.manifest)
            text.append(f"[{cat_label}] ", style=cat_style)
        label_start = len(text)
        # Provider titles and filenames are plain text, never Rich markup.
        label_shown = row.label if row.kind == "key" else visual_text(row.label)
        text.append(label_shown)
        if row.kind == "key" and row.record is not None:
            text.stylize(self.app.palette.accent, label_start + len(row.record.kid) + 1, len(text))
        if row.detail:
            text.append(f"\n  {visual_text(row.detail)}", style=self.app.palette.dim)
        return text

    def build(self) -> None:
        self.rebuild()

    def action_move_result(self, delta: int) -> None:
        options = self.query_one("#beta-results", OptionList)
        if not self._results:
            return
        if options.highlighted is None:
            options.highlighted = 0 if delta > 0 else len(self._results) - 1
        else:
            (options.action_cursor_down if delta > 0 else options.action_cursor_up)()
        self._navigated = True

    def action_page_result(self, delta: int) -> None:
        options = self.query_one("#beta-results", OptionList)
        if not self._results:
            return
        (options.action_page_down if delta > 0 else options.action_page_up)()
        self._navigated = True

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if not self._rebuilding_results and event.option_list.id == "beta-results":
            if event.option_list.has_focus:
                self._navigated = True

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option_index < len(self._results):
            self.activate(self._results[event.option_index])

    def submit(self) -> None:
        query = self._query()
        if query.startswith("/"):
            token, _, rest = query.partition(" ")
            cmd = token[1:].lower()
            if cmd in {"schedule", "schedules", "radar", "upcoming"}:
                self.query_one("#filter", _SearchInput).value = ""
                tab = "tab-radar" if cmd in {"radar", "upcoming"} else "tab-jobs"
                self.app.action_open_schedule(initial_tab=tab)
                return
            if cmd in {"tasks", "transfers", "downloads", "history"}:
                self.query_one("#filter", _SearchInput).value = ""
                tab = "tab-history" if cmd == "history" else "tab-active"
                self.app.action_open_transfers(initial_tab=tab)
                return
            mode = COMMANDS.get(cmd)
            if mode is not None:
                self.query_one("#filter", _SearchInput).value = rest.lstrip()
                self.set_mode(mode)
                return
        if self.search_mode == "add_keys":
            self.activate(_Result("add_keys", ""))
            return
        if self.search_mode in {"exports", "remote_services"}:
            if self._navigated:
                index = self.query_one("#beta-results", OptionList).highlighted
                if index is not None and index < len(self._results):
                    self.activate(self._results[index])
                return
            if self.search_mode == "remote_services" and query:
                exact_remote = [
                    row for row in self._results
                    if row.kind == "remote_service" and row.service is not None and service_rank(row.service, query) == 0
                ]
                if len(exact_remote) == 1:
                    self.activate(exact_remote[0])
                    return
            if self._results:
                self.query_one("#beta-results").focus()
            return
        if not query or query == "/":
            return
        if self.search_mode == "url" or self.search_mode == "auto" and self._auto_shows("exports"):
            raw_path = query[1:-1] if len(query) > 1 and query[0] == query[-1] and query[0] in "\"'" else query
            if self._import_path(raw_path, clear_input=False):
                return
        if self._navigated:
            index = self.query_one("#beta-results", OptionList).highlighted
            if index is not None and index < len(self._results):
                self.activate(self._results[index])
            return
        mode = self.search_mode
        # Match rebuild's URL-first precedence: a signed link can contain a
        # KID, but it must never become a vault query on Enter.
        if mode == "url" or mode == "auto" and query[:8].lower().startswith(("http://", "https://")):
            if mode == "auto" and not self._auto_shows("url"):
                return
            if len(query) > MAX_AUTO_URL_CHARS and query[:8].lower().startswith(("http://", "https://")):
                self.activate(_Result("long_url", ""))
                return
            candidates = [row for row in self._results if row.kind == "url"]
            chosen = preferred_link(
                [r.service for r in candidates if r.service], self.app.config.remote_unidl_config().services_priority
            )
            if chosen is not None:
                self.activate(next(row for row in candidates if row.service is chosen))
            elif not candidates:
                self.notify(tr("beta.no_url_match"), severity="warning")
            else:
                self.query_one("#beta-results").focus()
            return
        if mode == "vault" or (mode == "auto" and self._auto_shows("vault") and self._key_query(query)):
            self.activate(_Result("vault", ""))
            return
        if mode == "justwatch":
            self.activate(_Result("justwatch", ""))
            return
        if mode in {"catalog", "open"}:
            self.activate(_Result(mode, ""))
            return
        exact = [
            row for row in self._results
            if row.kind in {"service", "remote_service"} and row.service is not None and service_rank(row.service, query) == 0
        ]
        if mode in {"auto", "services"} and len(exact) == 1:
            self.activate(exact[0])
            return
        if self._results:
            self.query_one("#beta-results").focus()

    def _slash_command_rows(self, query: str) -> list[_Result]:
        if not query.startswith("/") or " " in query:
            return []
        prefix = query[1:].lower()
        if not prefix or "/" in prefix:
            return []
        specs = [
            (
                "/" + {"services": "service", "remote_services": "remote", "add_keys": "addkeys"}.get(mode, mode),
                tr(
                    f"beta.mode.{mode}",
                    default="Remote services" if mode == "remote_services" else mode,
                ),
            )
            for mode in MODES
        ]
        specs.extend(
            [
                ("/schedule", tr("schedule.title", default="Scheduled downloads")),
                ("/radar", tr("schedule.tab.radar", default="Upcoming radar")),
                ("/tasks", tr("transfers.title", default="Transfers & history")),
                ("/history", tr("transfers.tab.history", default="History")),
            ]
        )
        return [
            _Result("command", cmd, desc)
            for cmd, desc in specs
            if cmd[1:].startswith(prefix)
        ]

    def activate(self, row: _Result) -> None:
        if row.kind == "command":
            self.query_one("#filter", _SearchInput).value = row.label
            self.submit()
            return
        if self.search_mode == "auto":
            if row.category is not None and not self._auto_shows(row.category):
                self.rebuild()
                return
        query = self._query()
        if row.kind == "more":
            first_new = len(self._results) - 1
            self._page_size += PAGE_SIZE
            self.rebuild()
            options = self.query_one("#beta-results", OptionList)
            options.highlighted = first_new
            options.scroll_to_highlight()
        elif row.kind in {"service", "remote_service"}:
            self.app.open_service(row.service)
        elif row.kind == "remote_refresh":
            self.app.trigger_remote_services_refresh(manual=True)
            self.rebuild()
        elif row.kind == "exports":
            self.set_mode("exports")
        elif row.kind == "export" and row.export_path is not None:
            # Reuse the path-import boundary: batches get the existing title
            # picker, single titles enter the existing delivery session.
            if not self._import_path(str(row.export_path), clear_input=False):
                self.notify(tr("import.cannot"), severity="error")
                self._refresh_exports(force=True)
        elif row.kind == "url":
            self.app.open_service(row.service, target=query)
        elif row.kind == "long_url":
            self.choose_service(run_query=query, for_open=True)
        elif row.kind == "justwatch":
            from .justwatch_screen import JustWatchScreen

            self.app.push_screen(JustWatchScreen(query))
        elif row.kind == "vault":
            from .search import GlobalSearchScreen

            self.app.push_screen(GlobalSearchScreen(query, vault_only=True))
        elif row.kind == "key" and row.record is not None:
            copy_key_record(self.app, row.record, self.notify)
        elif row.kind == "add_keys":
            self.app.action_add_keys()
        elif row.kind == "catalog" and row.search_query is not None:
            # Recheck current input and registration in case this row outlived
            # an edit, a settings change or a service-code reload.
            service = next((service for service, keywords in catalog_intents(self.app.all_services, query)
                            if row.service is not None and service.ID == row.service.ID
                            and keywords == row.search_query), None)
            if self.search_mode != "auto" or service is None:
                self.rebuild()
                return
            self.app.open_service(service, search=row.search_query)
        elif row.kind in {"catalog", "open"}:
            service = self._service_scope()
            if service is not None:
                if row.kind == "open":
                    self.app.open_service(service, target=query)
                else:
                    self.app.open_service(service, search=query)
            else:
                self.choose_service(run_query=query, for_open=row.kind == "open")
        elif row.kind == "setting":
            if row.setting.scope == "shared":
                self.choose_service(setting=row.setting)
            else:
                self._open_setting(row.setting, row.setting.service)

    def _open_setting(self, hit: SettingHit, service_cls: type[Service] | None = None) -> None:
        from .settings_screen import SettingsScreen

        if service_cls is None and hit.target is not None:
            open_setting_target(self.app, hit.target)
            return
        service = None
        if service_cls is not None:
            try:
                service = self.app.registry.build(
                    service_cls, self.app.config, self.app.settings_store,
                    globals_scope=self.app.globals,
                )
            except Exception as exc:
                self.notify(str(exc), severity="error")
                return
        self.app.push_screen(SettingsScreen(service, self.app.globals, focus_key=hit.key))

    def _reload_target(self) -> type[Service] | None:
        index = self.query_one("#beta-results", OptionList).highlighted
        if index is not None and index < len(self._results):
            return self._results[index].service or self._service_scope()
        return self._service_scope()

    def action_copy_key(self) -> None:
        if self.search_mode == "auto" and not self._auto_shows("vault"):
            return
        index = self.query_one("#beta-results", OptionList).highlighted
        if index is not None and index < len(self._results):
            row = self._results[index]
            if row.kind == "key" and row.record is not None:
                copy_key_record(self.app, row.record, self.notify)

    async def _rebuild_services(self, needle: str) -> None:
        self._index_signature = None
        self._render_mode()
        self.rebuild()

    def go_back(self) -> bool:
        options = self.query_one("#beta-results", OptionList)
        field = self.query_one("#filter", _SearchInput)
        if options.has_focus:
            self.focus_search()
        elif field.value:
            field.value = ""
        elif self.search_mode != "auto":
            self.set_mode("auto")
        self.focus_search()
        return True
