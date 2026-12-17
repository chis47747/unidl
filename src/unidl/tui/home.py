"""Main screen: the platform list, and nothing else.

Deliberately austere. This screen answers one question - which platform - so it
shows platform names and a number for each. Account state, feature flags and
helper status belong on the service's own screen, once you have chosen one.
Keeping them out also means the screen does not probe every service to draw
itself.

Three ways to choose, all equal:

* click a name
* type part of a name, then Enter
* type its number, then Enter

Numbers are assigned once, over the whole list, and do not move when the list is
filtered. A number is an address, not a position.

Cells are built once too. Filtering hides and shows them rather than rebuilding
the list, which keeps a keystroke from destroying and recreating every widget.

Picking one clears this screen and opens the service, which presents its own
options. The input sits below the list, where what you type lands.
"""

from __future__ import annotations

import os
import shlex
from pathlib import Path

from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import Screen
from textual.widgets import Static
from textual.worker import get_current_worker

from .. import __version__
from ..core import drm as drm_registry
from ..core import service_catalog
from ..core.cdm import WIDEVINE
from ..core.devreload import ReloadError
from ..core.i18n import cell_width, get_translator, is_rtl_locale, phrase, tr
from ..core.output_paths import finished_download_root
from ..core.service import Service
from ..core.terminal_cells import crop, fit_middle
from . import banner
from .askhost import MODE_LABEL as _MODE_LABEL
from .bidi import escape_markup, visual_markup
from .cells import ServiceCell
from .chrome import Chrome, KeyBar, StatusChip
from .input import ClipboardInput as Input
from .settings_layout import report_save_error

#: target width of one cell: the number, the brand, and the service tag. Wide
#: enough for the longest brand plus a four-character tag, which at every width
#: worth caring about costs no columns compared to leaving the tag out.
CELL_WIDTH = 28
MAX_COLUMNS = 6
SERVICE_VIEWS = ("alphabetical", "country", "type", "drm")
# These labels are also used when a service declares a system that isn't
# registered as a global CDM option in this build.
_DRM_GROUP_LABELS = {
    "widevine": "Widevine (WV)",
    "playready": "PlayReady (PR)",
    "fairplay": "FairPlay (FPS)",
    "nagra": "Nagra PRM",
}

# ``GEOFENCE`` is stored as ISO-3166-1 alpha-2 codes in service declarations.
# The short code keeps grouping deterministic; the readable name makes the
# country view useful without probing a service or loading network metadata.
_COUNTRY_NAMES = {
    "AE": "United Arab Emirates", "AR": "Argentina", "AT": "Austria",
    "AU": "Australia", "BE": "Belgium", "BH": "Bahrain", "BR": "Brazil",
    "CA": "Canada", "CH": "Switzerland", "CL": "Chile", "CN": "China",
    "CO": "Colombia", "CZ": "Czechia", "DE": "Germany", "DK": "Denmark",
    "EG": "Egypt", "ES": "Spain", "FI": "Finland", "FR": "France",
    "GB": "United Kingdom", "HK": "Hong Kong", "HU": "Hungary", "ID": "Indonesia",
    "IE": "Ireland", "IL": "Israel", "IN": "India", "IQ": "Iraq",
    "IT": "Italy", "JO": "Jordan", "JP": "Japan", "KR": "South Korea",
    "KW": "Kuwait", "LB": "Lebanon", "MX": "Mexico", "NL": "Netherlands",
    "NO": "Norway", "NZ": "New Zealand", "OM": "Oman", "PE": "Peru",
    "PH": "Philippines", "PL": "Poland", "PT": "Portugal", "QA": "Qatar",
    "RU": "Russia", "SA": "Saudi Arabia", "SE": "Sweden", "SG": "Singapore",
    "TR": "Türkiye", "TW": "Taiwan", "US": "United States", "VN": "Vietnam",
    "ZA": "South Africa",
}


def _is_number(value: str) -> bool:
    """Whether ``int`` will accept this. ``isdigit`` alone will not do.

    Superscripts and other numeric forms answer True to ``isdigit`` and then raise
    out of ``int``, and this is tested on every keystroke. Platform numbers start
    at 1, so ``0`` stays a filter term rather than a bogus address.
    """
    return value.isascii() and value.isdigit() and int(value) > 0


class RecentServiceChip(Static):
    """Clickable shortcut chip for one recently opened service."""

    ALLOW_SELECT = False

    class Chosen(Message):
        def __init__(self, service: type[Service]) -> None:
            super().__init__()
            self.service = service

    def __init__(self, service: type[Service]) -> None:
        is_remote = bool(getattr(service, "IS_REMOTE", False))
        label = (
            f"{visual_markup(service.NAME)} [$manifest](Remote)[/]"
            if is_remote
            else visual_markup(service.NAME)
        )
        super().__init__(label, classes="recent-chip")
        self.service = service
        suffix = " [Remote]" if is_remote else ""
        self.tooltip = f"{service.NAME}{suffix} ({service.tag()})"

    def on_click(self, event) -> None:
        event.stop()
        self.post_message(self.Chosen(self.service))


class HomeScreen(Screen):
    USES_SERVICE_GRID = True
    BINDINGS = [
        Binding("b", "app.global_back", "Back", show=False),
        Binding("ctrl+b", "app.global_back", "Back", show=False),
        Binding("ctrl+f", "app.global_search", "Search", show=False),
        Binding("ctrl+s", "app.global_settings", "Settings", show=False),
        Binding("escape", "app.global_quit", "Quit", show=False),
        Binding("ctrl+g", "cycle_service_view", "Service view", show=False),
        Binding("ctrl+l", "toggle_service_source", "Local / Remote", show=False),
        Binding("ctrl+e", "toggle_pin_service", "Pin / Unpin", show=False),
        Binding("v", "cycle_service_view", "Service view", show=False),
        Binding("slash", "app.global_search", "Search", show=False),
        Binding("s", "app.global_settings", "Settings", show=False),
        Binding("d", "cycle_mode", "After picking", show=False),
        Binding("ctrl+r", "reload_service", "Dev reload", show=False),
        Binding("up", "move(-1, 0)", "Up", show=False),
        Binding("down", "move(1, 0)", "Down", show=False),
        Binding("left", "move(0, -1)", "Left", show=False),
        Binding("right", "move(0, 1)", "Right", show=False),
        Binding("home", "jump(0)", "First", show=False),
        Binding("end", "jump(-1)", "Last", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._sections: list[list[ServiceCell]] = []
        self._heads: list[Static | None] = []
        self._grids: list[Grid] = []
        self._numbered: dict[int, type[Service]] = {}
        self._built_service_ids: tuple[str, ...] = ()
        self._built_view = ""
        self._service_source: str = "local"
        self._built_source = "local"
        self._no_match: Static | None = None
        self._chip_widths: dict[str, int] = {}
        self._ready_result: tuple[str, int, int] | None = None
        self._ready_generation = 0
        self._import_result: tuple[int, int] | None = None
        self._import_folder: Path | None = None
        self._import_generation = 0
        self._columns = 1
        self._update_info = None
        self._rendered_locale = ""
        self._skip_resume_refresh = False
        self._recent_signature: tuple[str, tuple[str, ...]] | None = None

    # -------------------------------------------------------------- composition
    def compose_header(self) -> ComposeResult:
        yield Chrome(can_go_back=False)
        yield Static("", id="banner")
        with Horizontal(id="caption"):
            yield StatusChip("show_update_info", id="caption-version", classes="caption-link")
            yield Static("·", id="caption-separator", classes="caption-separator")
            yield StatusChip("show_about", id="caption-copyright", classes="caption-link")
        # every item on this row is a control: click the CDM to change it, the
        # DRM system to switch it, the action to cycle it, or schedule to plan runs
        with Horizontal(id="statusline"):
            yield StatusChip("pick_cdm", id="chip-cdm")
            yield Static("[$gutter]·[/]", id="sep-drm", classes="chip-sep")
            yield StatusChip("toggle_drm", id="chip-drm")
            yield Static("[$gutter]·[/]", id="sep-mode", classes="chip-sep")
            yield StatusChip("cycle_mode", id="chip-mode")
            yield Static("[$gutter]·[/]", id="sep-ready", classes="chip-sep")
            yield StatusChip("open_readiness", id="chip-ready")
            yield Static("[$gutter]·[/]", id="sep-import", classes="chip-sep")
            yield StatusChip("open_imports", id="chip-import")
            yield Static("[$gutter]·[/]", id="sep-schedule", classes="chip-sep")
            yield StatusChip("open_schedule", id="chip-schedule")
            yield Static("[$gutter]·[/]", id="sep-tasks", classes="chip-sep")
            yield StatusChip("open_tasks", id="chip-tasks")

    def compose(self) -> ComposeResult:
        yield from self.compose_header()
        with Vertical(id="body"):
            # what is not set up yet, above the list rather than in it: a new
            # install is not a broken one, and the platforms are still all usable
            with VerticalScroll(id="setup-notes"):
                yield StatusChip("open_download_location", id="download-setup-note")
                yield StatusChip("pick_cdm", id="setup-note")
                yield StatusChip("app.global_settings", id="service-setup-note")
            yield Horizontal(id="recent-bar")
            with Horizontal(id="service-list-head", classes="section-head"):
                yield Static("", id="service-list-summary")
                yield StatusChip(
                    "toggle_service_source",
                    id="service-source-chip",
                    classes="service-view",
                )
                yield StatusChip(
                    "refresh_remote_services",
                    id="service-refresh-chip",
                    classes="service-view",
                )
                yield StatusChip(
                    "cycle_service_view",
                    id="service-view",
                    classes="service-view",
                )
            yield VerticalScroll(id="grid-area")
            yield Static("", id="prompt-hint")
            yield Input(
                placeholder=tr("home.filter_placeholder"),
                id="filter",
            )
        yield KeyBar(
            ("enter", "open the highlighted platform"),
            ("↑↓←→", "move"),
            ("d", "after picking"),
            ("^f", "search"),
            ("^s", "settings"),
            ("^g", "service view"),
            ("^r", "dev reload"),
            ("^p", "commands"),
        )

    def on_mount(self) -> None:
        if not self.USES_SERVICE_GRID:
            return
        self._rendered_locale = get_translator().locale
        self._render_caption()
        self.query_one("#prompt-hint", Static).update(
            f"[$dim]{tr('home.prompt_hint')}[/]"
        )
        self.refresh_banner()
        self.refresh_env()
        self.build()
        self.query_one("#filter", Input).focus()
        self.check_updates()

    def refresh_after_settings(self) -> None:
        self.refresh_env()

    def on_screen_resume(self) -> None:
        if self._skip_resume_refresh:
            self._skip_resume_refresh = False
        elif self.USES_SERVICE_GRID:
            if self._rendered_locale != get_translator().locale:
                self.relocalize()
            else:
                self.refresh_env()
            self.rebuild()
        self.call_later(self.app.refresh_home_interface)

    def relocalize(self) -> None:
        self._rendered_locale = get_translator().locale
        for chrome in self.query(Chrome):
            chrome.refresh_locale()
        for bar in self.query(KeyBar):
            bar.render_pairs()
        hint = self.query("#prompt-hint")
        if hint:
            hint.first(Static).update(f"[$dim]{tr('home.prompt_hint')}[/]")
        found = self.query("#filter")
        if found:
            found.first(Input).placeholder = tr("home.filter_placeholder")
        self._render_caption()
        self._render_services_heading(len(self._active_source_services()))
        if self.USES_SERVICE_GRID and self._service_view() != "alphabetical" and self._heads:
            groups = self._groups_for_view(list(self.app.home_services))
            for head, (title, note, _group) in zip(self._heads, groups, strict=False):
                if head is not None:
                    head.update(f"[$muted]{visual_markup(title.upper())}[/]  [$dim]{note}[/]")
        self.refresh_env()
        self._render_setup_note()
        found = self.query("#filter")
        needle = found.first(Input).value.strip() if found else ""
        self._refresh_recent_bar(visible=not needle)

    def _refresh_recent_bar(self, *, visible: bool = True) -> None:
        bars = self.query("#recent-bar")
        if not bars:
            return
        bar = bars.first(Horizontal)
        recent = self.app.recent_services() if visible else []
        if not recent:
            bar.display = False
            return
        width = int(self.size.width or self.app.size.width or 80)
        rtl = is_rtl_locale()
        label_text = tr("home.recent")
        budget = max(20, width - 6 - (cell_width(label_text) + 2))
        fitted: list[type[Service]] = []
        used = 0
        for service in recent:
            chip_cost = cell_width(service.NAME) + 3
            if fitted and used + chip_cost > budget:
                break
            fitted.append(service)
            used += chip_cost
        signature = (get_translator().locale, rtl, tuple(service.ID for service in fitted))
        bar.display = True
        if signature == self._recent_signature:
            return
        self._recent_signature = signature
        for child in list(bar.children):
            child.display = False
        bar.remove_children()
        label = Static(f"[$muted]{label_text}[/]", classes="recent-label")
        chips = [RecentServiceChip(service) for service in fitted]
        ordered = [*reversed(chips), label] if rtl else [label, *chips]
        bar.mount(*ordered)

    def refresh_banner(self) -> None:
        found = self.query("#banner")
        if not found:
            return
        width = self.size.width or self.app.size.width
        height = self.size.height or self.app.size.height or None
        density = getattr(self.app, "density_mode", "auto")
        if density == "compact":
            height = 20
        elif density == "comfortable":
            height = 20 if (height and height < 26) else max(height or 0, 34)
        colour_fn = getattr(self.app, "title_banner_colour", None)
        colour = colour_fn() if callable(colour_fn) else "$accent"
        found.first(Static).update(
            banner.art(width, colour, height=height)
        )

    def _render_caption(self) -> None:
        version, copyright_text = banner.caption_parts("$muted", "$gutter")
        if self._update_info is not None and self._update_info.update_available:
            version = (
                f"[$muted]v{__version__}[/] [$warn]↑ v{self._update_info.latest_version}[/]"
            )
        found = self.query("#caption-version")
        if found:
            found.first(StatusChip).update(version)
            if self._update_info is not None and self._update_info.update_available:
                found.first(StatusChip).tooltip = tr(
                    "home.caption.update_available",
                    version=self._update_info.latest_version,
                )
            else:
                found.first(StatusChip).tooltip = tr("home.caption.version_hint")
        found = self.query("#caption-copyright")
        if found:
            found.first(StatusChip).update(copyright_text)
            found.first(StatusChip).tooltip = tr("home.caption.about_hint")

    # ---------------------------------------------------------- status line
    def refresh_env(self) -> None:
        config = self.app.config
        device = config.device_name_for("") or "none"
        remote = config.remote_cdm(device)
        if device == "none":
            device_source = ""
            device_shown = tr("home.device.none")
        elif remote is not None:
            device_source = tr("home.device.remote")
            device_shown = device
        else:
            device_source = tr("home.device.local")
            device_shown = device
        system = str(self.app.globals.get("drm_system", WIDEVINE))
        # Asked of the registry rather than spelled out: this said "Widevine" for
        # anything that was not PlayReady, so selecting MonaLisa left the chip
        # claiming a system that was not going to run.
        declared = drm_registry.get(system)
        system_label = declared.label if declared else system
        if declared is not None and not declared.requires_device:
            device_source = ""
            device_shown = declared.option_label()
            remote = None
            device = "service-managed"
        # amber when the selected system's library is not installed
        system_colour = "$ok" if (declared and declared.available) else "$warn"
        mode = str(self.app.globals.get("after_resolve", "download"))
        debug = f"  {tr('home.chip.debug')}" if self.app.globals.get("debug") else ""
        cdm_word = tr("home.chip.cdm")
        drm_word = tr("home.chip.drm")
        after_word = tr("home.chip.after_picking")

        source_colour = "$manifest" if remote is not None else "$muted"
        source = f"[{source_colour}]{device_source}[/] " if device_source else ""
        # amber when there is nothing chosen: "none" in the same colour as a device
        # name reads like the name of a device
        name_colour = "$foreground" if device != "none" else "$warn"
        self._set_chip(
            "chip-cdm",
            f"[$muted]{cdm_word}[/] {source}[{name_colour}]{visual_markup(device_shown)}[/]",
            f"{cdm_word} {device_source} {device_shown}".replace("  ", " "),
        )
        self._set_chip(
            "chip-drm",
            f"[$muted]{drm_word}[/] [{system_colour}]{visual_markup(system_label)}[/]",
            f"{drm_word} {system_label}",
        )
        action = phrase(_MODE_LABEL.get(mode, mode))
        self._set_chip(
            "chip-mode",
            f"[$muted]{after_word}[/] [$foreground]{visual_markup(action)}[/]"
            + (f"  [$warn]{tr('home.chip.debug')}[/]" if debug else ""),
            f"{after_word} {action}{debug}",
        )
        self._refresh_ready_chip()
        self._refresh_import_chip()
        self._refresh_schedule_chip()
        self._refresh_tasks_chip()
        self._fit_statusline()
        self._render_setup_note()

    def _refresh_tasks_chip(self) -> bool:
        from .mini_dock import _controller_state

        word = tr("home.chip.tasks", default="tasks")
        items = list(getattr(self.app, "dock_items", ()) or ())
        active = sum(1 for item in items if _controller_state(item) in {"running", "paused", "attention"})
        if active:
            markup = f"[$muted]{word}[/] [$ok]↓ {active}[/]"
            plain = f"{word} {active}"
        elif items:
            markup = f"[$muted]{word}[/] [$accent]{len(items)}[/]"
            plain = f"{word} {len(items)}"
        else:
            markup, plain = f"[$muted]{word}[/]", word
        return self._set_chip("chip-tasks", markup, plain)

    def _refresh_schedule_chip(self) -> bool:
        word = tr("home.chip.schedule", default="schedule")
        store = getattr(self.app, "schedule_store", None)
        info = store.summary() if store is not None else {"pending": 0, "attention": 0, "running": 0, "next_in": ""}
        pending = int(info.get("pending", 0) or 0)
        attention = int(info.get("attention", 0) or 0)
        running = int(info.get("running", 0) or 0)
        next_in = str(info.get("next_in", "") or "")
        if running:
            markup = f"[$muted]{word}[/] [$ok]▸ {running}[/]"
            plain = f"{word} {running}"
        elif attention:
            markup = f"[$muted]{word}[/] [$warn]{attention} ![/]"
            plain = f"{word} {attention} !"
        elif pending:
            suffix = f" · {next_in}" if next_in else ""
            markup = f"[$muted]{word}[/] [$accent]{pending}{escape_markup(suffix)}[/]"
            plain = f"{word} {pending}{suffix}"
        else:
            markup, plain = f"[$muted]{word}[/]", word
        return self._set_chip("chip-schedule", markup, plain)

    def _refresh_import_chip(self) -> None:
        """How many resolved titles are sitting in the exports folder.

        Shown even when it is none, because a chip that only appears once you have
        used the feature is a feature nobody finds. Counted on a worker with the
        readiness survey's reasoning: it reads and parses every file in the folder,
        which is not something the first paint should wait for.
        """
        folder = Path(self.app.config.paths.exports)
        if folder != self._import_folder:
            self._import_folder, self._import_result = folder, None
        # Refresh in the background without dropping a known count. The Beta
        # search column follows this row's width, including on screen resume.
        self._render_import_result()
        self._import_generation += 1
        self.count_imports(folder, self._import_generation)

    @work(thread=True, exclusive=True, group="imports")
    def count_imports(self, folder: Path, generation: int) -> None:
        from ..core import exports

        try:
            found = exports.scan_index(folder)
        except Exception:  # noqa: BLE001 - an unreadable folder is not fatal
            found = []
        readable = [row for row in found if row[1] is not None]
        if not get_current_worker().is_cancelled:
            self.app.call_from_thread(self._accept_import_result, generation, (len(found), len(readable)))

    def _accept_import_result(self, generation: int, result: tuple[int, int]) -> None:
        if generation != self._import_generation:
            return
        self._import_result = result
        if self._render_import_result():
            self._fit_statusline()

    def _render_import_result(self) -> bool:
        word = tr("home.chip.import")
        total, readable = self._import_result or (0, 0)
        if not total:
            markup, plain = f"[$muted]{word}[/]", word
        else:
            colour = "$foreground" if readable else "$warn"
            markup = f"[$muted]{word}[/] [{colour}]{readable}[/]"
            plain = f"{word} {readable}"
        return self._set_chip("chip-import", markup, plain)

    def _refresh_ready_chip(self) -> None:
        """Say whether anything external is missing, without stopping to find out.

        The survey runs version probes - a subprocess per tool - so it happens on a
        worker. Only the first survey shows "checking"; later refreshes retain the
        last complete result until the replacement arrives.
        """
        self._render_ready_result()
        self._ready_generation += 1
        self.survey_environment(self._ready_generation)

    @work(thread=True, exclusive=True, group="readiness")
    def survey_environment(self, generation: int) -> None:
        from ..core import readiness

        try:
            report = readiness.survey(self.app.config, self.app.registry, settings=self.app.globals)
        except Exception:  # noqa: BLE001 - a report that cannot be built is not fatal
            result = ("unknown", 0, 0)
        else:
            result = (report.status, len(report.blocking), len(report.global_missing))
        if not get_current_worker().is_cancelled:
            self.app.call_from_thread(self._accept_ready_result, generation, result)

    def _accept_ready_result(self, generation: int, result: tuple[str, int, int]) -> None:
        if generation != self._ready_generation:
            return
        self._ready_result = result
        if self._render_ready_result():
            self._fit_statusline()

    def _render_ready_result(self) -> bool:
        if self._ready_result is None:
            checking = tr("home.chip.checking")
            return self._set_chip("chip-ready", f"[$muted]{checking}[/]", checking)
        status, blocking, global_missing = self._ready_result
        if status == "missing":
            colour = "$bad"
            summary = tr("home.chip.ready_missing", count=blocking)
        elif status == "global":
            colour = "$warn"
            summary = tr("home.chip.ready_global", count=global_missing)
        elif status == "partial":
            colour = "$manifest"
            summary = tr("home.chip.ready_partial")
        elif status == "unknown":
            colour = "$muted"
            summary = tr("home.chip.ready_unknown")
        else:
            colour = "$ok"
            summary = tr("home.chip.ready")
        return self._set_chip("chip-ready", f"[{colour}]{summary}[/]", summary)

    def _render_setup_note(self) -> None:
        """Say what a new install still needs, where a new install starts.

        The CDM and service catalog are separate setup concerns. Most installs
        include services, but a deliberately minimal distribution may not; that
        case gets an import/register instruction alongside the CDM note.

        A missing CDM is different in kind. Nothing on screen fails until a licence
        is requested, and then it fails deep inside one title's report - by which
        point the user has picked a platform, signed in and chosen an episode. Said
        here, it costs two rows once, and it goes away the moment a device exists.
        """
        compact = self.app.has_class("short")
        avail = max(36, (self.size.width or self.app.size.width or 80) - 8)

        def _fit_line(text: str) -> str:
            if cell_width(text) <= avail:
                return text
            return crop(text, max(1, avail - 1)) + "…"

        download_note = self.query_one("#download-setup-note", StatusChip)
        download_note.display = not self.app.globals.get("download_location_confirmed", False)
        if download_note.display:
            folder = str(finished_download_root(self.app.config, self.app.globals))
            if compact:
                shown = fit_middle(folder, max(16, avail - 24), head_share=0.45)
                line = _fit_line(tr("home.download_location", path=shown))
                download_note.update(f"[$accent]{escape_markup(line)}[/]")
            else:
                download_note.update(
                    f"[$accent]{escape_markup(tr('home.download_location', path=folder))}[/]\n"
                    f"[$dim]{escape_markup(tr('home.download_location_hint'))}[/]"
                )
        found = self.query("#setup-note")
        service_found = self.query("#service-setup-note")
        if not found or not service_found:
            return
        note = found.first(StatusChip)
        service_note = service_found.first(StatusChip)
        if not self.app.registry.all():
            folder = service_catalog.user_service_root(self.app.config.paths.home)
            if compact:
                line = _fit_line(tr("home.setup_services"))
                service_note.update(f"[$warn]{escape_markup(line)}[/]")
            else:
                service_note.update(
                    f"[$warn]{tr('home.setup_services')}[/]\n"
                    f"[$dim]{tr('home.setup_services_hint', folder=f'[$accent]{visual_markup(str(folder))}[/][$dim]')}[/]"
                )
            service_note.display = True
        else:
            service_note.display = False
        if self.app.devices():
            note.display = False
        else:
            folder = self.app.config.paths.cdm
            if compact:
                lead = tr("home.setup_cdm")
                detail = tr("home.setup_cdm_detail")
                joined = _fit_line(f"{lead} · {detail}")
                if joined.startswith(lead) and len(joined) > len(lead):
                    rest = joined[len(lead):]
                    note.update(f"[$warn]{escape_markup(lead)}[/][$muted]{escape_markup(rest)}[/]")
                else:
                    note.update(f"[$warn]{escape_markup(joined)}[/]")
            else:
                note.update(
                    f"[$warn]{tr('home.setup_cdm')}[/] [$muted]· {tr('home.setup_cdm_detail')}[/]\n"
                    f"[$dim]{tr('home.setup_cdm_hint', folder=f'[$accent]{visual_markup(str(folder))}[/][$dim]')}[/]"
                )
            note.display = True

    def _set_chip(self, chip_id: str, markup: str, plain: str) -> bool:
        """Update a chip, remembering how wide its text really is.

        The plain length is tracked by hand because the markup is full of colour
        tags: measuring the widget after the fact would need a layout pass, and
        this row has to decide what fits *before* it is drawn.
        """
        found = self.query(f"#{chip_id}")
        if not found:
            return False
        chip = found.first(StatusChip)
        changed = chip.content != markup
        if changed:
            chip.update(markup)
        self._chip_widths[chip_id] = cell_width(plain)
        return changed

    @staticmethod
    def _fit_order() -> list[str]:
        """The order status items are given up in when the row will not fit.

        Named rather than inlined because it is a policy, not an implementation
        detail: the import count goes first because it is the only item on the row
        that is not about *this* run - everything else is state the next download
        will use, and trading one of those for a folder count is the wrong way
        round. The import screen is still reachable with the row at its narrowest,
        by pasting the file's path into the box below.
        """
        return ["chip-import", "chip-tasks", "chip-schedule", "chip-mode", "chip-ready", "chip-drm"]

    def _fit_statusline(self) -> None:
        """Drop items from the right until the row fits.

        Same rule as the key bar: lose the least important thing whole, rather
        than truncating the most important one mid-word.
        """
        if not self._chip_widths:
            return
        available = max(0, (self.size.width or 80) - 4)
        # least important first, so this is the order they go
        droppable = self._fit_order()
        keep = [
            "chip-cdm", "chip-drm", "chip-mode", "chip-ready", "chip-import", "chip-schedule", "chip-tasks",
        ]

        hidden: set[str] = set()
        while True:
            used = sum(
                self._chip_widths.get(chip, 0) + 4 for chip in keep if chip not in hidden
            )
            if used <= available or not [c for c in droppable if c not in hidden]:
                break
            hidden.add(next(c for c in droppable if c not in hidden))

        for chip in keep:
            found = self.query(f"#{chip}")
            if found:
                found.first().display = chip not in hidden
        # a separator with nothing after it is just a dot
        for chip, sep in (("chip-drm", "sep-drm"), ("chip-mode", "sep-mode"),
                          ("chip-ready", "sep-ready"),
                          ("chip-import", "sep-import"), ("chip-schedule", "sep-schedule"),
                          ("chip-tasks", "sep-tasks")):
            found = self.query(f"#{sep}")
            if found:
                found.first().display = chip not in hidden

    # ------------------------------------------------------------ chip actions
    def action_open_download_location(self) -> None:
        from .storage_manager import StorageManagerScreen

        def finished(_result) -> None:
            self.app.globals.set("download_location_confirmed", True)
            self.refresh_env()

        self.app.push_screen(StorageManagerScreen(self.app.globals), finished)

    def action_open_config(self) -> None:
        self.app.open_config()
        self.refresh_env()

    def action_open_schedule(self) -> None:
        self.app.action_open_schedule()

    def action_open_tasks(self) -> None:
        items = list(getattr(self.app, "dock_items", ()) or ())
        self.app.action_open_transfers(initial_tab="tab-active" if items else "tab-history")

    def action_open_readiness(self) -> None:
        """The whole report, from the chip that summarises it."""
        from .readiness_screen import ReadinessScreen

        def _done(_result) -> None:
            # something may have been installed while it was open
            self._refresh_ready_chip()

        self.app.push_screen(ReadinessScreen(), _done)

    def action_open_imports(self) -> None:
        """The exports folder, from the chip that counts it."""
        from .import_screen import ImportScreen

        def _done(_result) -> None:
            # a file may have been imported, or dropped in, while it was open
            self._refresh_import_chip()

        self.app.push_screen(ImportScreen(), _done)

    def action_cycle_mode(self) -> None:
        """Step through every outcome, in the order the setting offers them.

        All of them, not the three it used to: listing and exporting are outcomes
        like the others, and a chip that cycles past two of the five is a chip that
        cannot say what the setting says.
        """
        order = ["download", "command", "list", "export", "ask"]
        current = str(self.app.globals.get("after_resolve", "download"))
        nxt = order[(order.index(current) + 1) % len(order)] if current in order else order[0]
        self.app.globals.set("after_resolve", nxt)
        self.refresh_env()
        self.notify(
            tr("home.notify.after_picking", action=phrase(_MODE_LABEL[nxt])),
            timeout=3,
        )

    def _service_view(self) -> str:
        value = str(self.app.globals.get("service_list_view", SERVICE_VIEWS[0]) or "")
        return value if value in SERVICE_VIEWS else SERVICE_VIEWS[0]

    def _service_view_content(self) -> tuple[str, str]:
        view_label = tr(f"home.view.{self._service_view()}")
        plain = f"{tr('home.chip.view')} {view_label}"
        return (
            f"[$muted]{tr('home.chip.view')}[/] [$foreground]{view_label}[/]",
            plain,
        )

    def _render_service_view(self) -> None:
        """Render the list view in the Services heading where it belongs."""
        found = self.query("#service-view")
        if not found:
            return
        markup, plain = self._service_view_content()
        chip = found.first(StatusChip)
        chip.update(markup)
        chip.tooltip = plain

    async def action_cycle_service_view(self) -> None:
        """Cycle the home list between name, country, media type and DRM."""
        current = self._service_view()
        view = SERVICE_VIEWS[(SERVICE_VIEWS.index(current) + 1) % len(SERVICE_VIEWS)]
        self.app.globals.set("service_list_view", view)
        if report_save_error(self.app, tr("setting.service_list_view")):
            return
        needle = self.query_one("#filter", Input).value
        await self._rebuild_services(needle)
        self.query_one("#filter", Input).focus()
        self._render_service_view()
        self.notify(
            tr("home.notify.service_view", view=tr(f"home.view.{view}")),
            timeout=3,
        )

    def action_show_about(self) -> None:
        from .about_screen import AboutScreen

        self.app.push_screen(AboutScreen())

    def action_show_update_info(self) -> None:
        from .update_screen import UpdateScreen

        self.app.push_screen(UpdateScreen(self._update_info))

    @work(thread=True, exclusive=True, group="update-check")
    def check_updates(self) -> None:
        """Check public release metadata without delaying the first Home paint."""
        from ..core.update import UpdateInfo, check_for_updates

        try:
            result = check_for_updates()
        except Exception as exc:  # noqa: BLE001 - update discovery must never affect startup
            result = UpdateInfo(
                current_version=__version__,
                checked=False,
                error=str(exc) or "update check failed",
            )
        try:
            self.app.call_from_thread(self._set_update_info, result)
        except (RuntimeError, AttributeError):
            # The app may be closing while the bounded network worker returns.
            pass

    def _set_update_info(self, result) -> None:
        if not self.is_attached:
            return
        self._update_info = result
        self._render_caption()
        screen = self.app.screen
        if screen is not self:
            refresh = getattr(screen, "set_update_info", None)
            if callable(refresh):
                refresh(result)

    def action_toggle_drm(self) -> None:
        """Step to the next registered DRM system, taking the device with it.

        A cycle rather than a toggle now that there are three, and it steps
        through the registry so a fourth joins in without a change here. The
        device follows the system: a ``.wvd`` left selected while PlayReady is
        active would be silently wrong, so the first device of the new kind is
        adopted, or the user is told where to put one.

        This is one of the two global controls. A service that can use more than
        one system also has its own choice, in its own settings, which wins for
        that service.
        """
        systems = [s for s in drm_registry.all_systems() if s.requires_device]
        if not systems:
            return
        current = str(self.app.globals.get("drm_system", WIDEVINE))
        order = [system.id for system in systems]
        position = order.index(current) if current in order else -1
        system = systems[(position + 1) % len(systems)]
        self.app.globals.set("drm_system", system.id)

        if system.requires_device and self.app.active_device_system() != system.id:
            match = next((d for d in self.app.devices() if d.system == system.id), None)
            if match is not None:
                self.app.set_device(match.name)
                self.notify(
                    tr("home.notify.drm_using", system=system.label, device=match.name),
                    timeout=4,
                )
            else:
                folder = self.app.config.paths.cdm / system.id
                self.notify(
                    tr(
                        "home.notify.drm_missing",
                        system=system.label,
                        suffix=system.suffix,
                        folder=folder,
                    ),
                    severity="warning",
                    timeout=8,
                )
        else:
            self.notify(tr("home.notify.drm_system", system=system.label), timeout=3)

        if not system.available:
            self.notify(system.install_hint, severity="warning", timeout=8)
        self.refresh_env()

    def action_pick_cdm(self) -> None:
        """Open the device picker and adopt whatever comes back."""
        from .cdm_screen import CdmScreen

        current = self.app.config.device_name_for("")
        system = str(self.app.globals.get("drm_system", WIDEVINE))

        def _chosen(name: str | None) -> None:
            if not name:
                return
            self.app.set_device(name)
            # the file's extension is the truth about which system it is for
            found = next((d for d in self.app.devices() if d.name == name), None)
            if found is not None and found.system != str(self.app.globals.get("drm_system")):
                self.app.globals.set("drm_system", found.system)
                self.notify(
                    tr("home.notify.cdm_switched", name=name, system=found.system),
                    timeout=5,
                )
            else:
                self.notify(tr("home.notify.cdm_selected", name=name), timeout=3)
            self.refresh_env()

        self.app.push_screen(CdmScreen(current=current, system=system), _chosen)

    # -------------------------------------------------------------- responsive
    def _column_count(self) -> int:
        width = self.query_one("#grid-area").size.width or self.size.width
        return max(1, min(MAX_COLUMNS, (width - 1) // CELL_WIDTH))

    def on_resize(self) -> None:
        if not self.USES_SERVICE_GRID:
            return
        self.refresh_banner()
        self._fit_statusline()
        self._render_setup_note()
        found = self.query("#filter")
        needle = found.first(Input).value.strip() if found else ""
        self._refresh_recent_bar(visible=not needle)
        columns = self._column_count()
        if columns == self._columns:
            return
        self._columns = columns
        for grid in self._grids:
            grid.styles.grid_size_columns = columns

    # ----------------------------------------------------------------- listing
    def build(self) -> None:
        """Create every cell for the current registry snapshot.

        Numbers are handed out here, over the *whole* list, and never change.
        That is the point: a number is a platform's address, so `42` has to mean
        the same thing before and after you type in the filter. Numbering the
        filtered list instead - which is what this used to do - meant the digit
        you were about to press changed meaning as you typed.
        """
        area = self.query_one("#grid-area", VerticalScroll)
        area.remove_children()
        self._populate(area, "")

    def _populate(self, area: VerticalScroll, needle: str) -> None:
        """Mount a fresh registry snapshot after the old cells are gone."""
        self._sections = []
        self._heads = []
        self._grids = []
        self._columns = self._column_count()

        services = list(self._active_source_services())
        self._built_service_ids = tuple(service.ID for service in services)
        self._built_remote_classes = tuple(services) if self._service_source == "remote" else ()
        self._built_view = self._service_view()
        self._built_source = self._service_source
        self._built_pinned_ids = (
            self.app.pinned_service_ids() if hasattr(self.app, "pinned_service_ids") else ()
        )
        self._render_services_heading(len(services))
        groups = self._groups_for_view(services)
        show_group_heading = self._service_view() != "alphabetical" or len(groups) > 1

        # A DRM view may show the same service in several sections (and in
        # Pinned). Assign one address to the service, not to each cell.
        unique_services = dict.fromkeys(service for _, _, group in groups for service in group)
        numbers = {service: number for number, service in enumerate(unique_services, start=1)}
        self._numbered = {number: service for service, number in numbers.items()}
        for title, note, group in groups:
            self._add_section(
                area,
                title,
                note,
                group,
                numbers,
                show_heading=show_group_heading,
            )

        self._no_match = Static("", classes="empty-note")
        self._no_match.display = False
        area.mount(self._no_match)
        if _is_number(needle.strip()):
            # Numeric input addresses a stable service number rather than
            # filtering names; retain that meaning when a view rebuilds.
            self.apply_filter("")
            self._highlight_number(int(needle.strip()))
        else:
            self.apply_filter(needle)

    def _groups_for_view(
        self, services: list[type[Service]]
    ) -> list[tuple[str, str, list[type[Service]]]]:
        """Return deterministic sections for the selected home-list view.

        A service with several geofences is assigned to its first declared
        territory, which is the service's primary/default market. It appears
        once only; the complete tuple remains available in the service metadata.
        Services without a geofence go in the final International section.
        """
        view = self._service_view()

        def alphabetical(group: list[type[Service]]) -> list[type[Service]]:
            return sorted(group, key=lambda service: service.NAME.lower())

        pinned_ids = self.app.pinned_service_ids() if hasattr(self.app, "pinned_service_ids") else ()
        pinned_section: list[tuple[str, str, list[type[Service]]]] = []
        if pinned_ids:
            by_id = {service.ID: service for service in services}
            pinned_list = [by_id[sid] for sid in pinned_ids if sid in by_id]
            if pinned_list:
                if view != "drm":
                    pinned_set = {service.ID for service in pinned_list}
                    services = [service for service in services if service.ID not in pinned_set]
                pinned_section.append(
                    (
                        f"★ {tr('home.section.pinned', default='Pinned')}",
                        tr("home.count_available", count=len(pinned_list)),
                        pinned_list,
                    )
                )

        if view == "alphabetical":
            base = (
                [
                    (
                        tr("home.section.services"),
                        tr("home.count_available", count=len(services)),
                        alphabetical(services),
                    )
                ]
                if services
                else []
            )
            return [*pinned_section, *base]

        if view == "drm":
            return [*pinned_section, *self._drm_groups(alphabetical(services))]

        buckets: dict[str, list[type[Service]]] = {}
        for service in services:
            if view == "country":
                codes = getattr(service, "GEOFENCE", ()) or ()
                code = next(
                    (str(value).strip().upper() for value in codes if str(value).strip()),
                    "INTL",
                )
            else:
                kinds = set(service.media_types())
                code = "audio_video" if kinds == {"audio", "video"} else next(iter(kinds), "video")
            buckets.setdefault(code, []).append(service)

        if view == "country":
            order = sorted(buckets, key=lambda code: (code == "INTL", code))
            return [
                *pinned_section,
                *[
                    (
                        self._country_label(code),
                        tr("home.count_available", count=len(buckets[code])),
                        alphabetical(buckets[code]),
                    )
                    for code in order
                ],
            ]

        order = ("video", "audio", "audio_video")
        labels = {
            "video": tr("home.media.video"),
            "audio": tr("home.media.audio"),
            "audio_video": tr("home.media.audio_video"),
        }
        return [
            *pinned_section,
            *[
                (
                    labels[code],
                    tr("home.count_available", count=len(buckets[code])),
                    alphabetical(buckets[code]),
                )
                for code in order
                if code in buckets
            ],
        ]

    @staticmethod
    def _drm_groups(
        services: list[type[Service]],
    ) -> list[tuple[str, str, list[type[Service]]]]:
        """Group by declared capability, independent of the active DRM or CDM."""
        buckets: dict[str, list[type[Service]]] = {}
        for service in services:
            declared = dict.fromkeys(
                system.strip().lower()
                for system in service.DRM_SYSTEMS
                if isinstance(system, str) and system.strip()
            )
            for system in declared or ("",):
                buckets.setdefault(system, []).append(service)

        registered = {system.id: system.label for system in drm_registry.all_systems()}
        order = [system for system in registered if system in buckets]
        order.extend(sorted(system for system in buckets if system and system not in registered))
        if "" in buckets:
            order.append("")
        groups = []
        for system in order:
            label = (
                _DRM_GROUP_LABELS.get(system, registered.get(system, system))
                if system else tr("home.drm.undeclared")
            )
            group = buckets[system]
            groups.append((label, tr("home.count_available", count=len(group)), group))
        return groups

    async def action_toggle_pin_service(self) -> None:
        """Pin the focused grid service, retaining keyboard focus after regrouping."""
        cell = self.app.focused
        if not self.USES_SERVICE_GRID or not isinstance(cell, ServiceCell) or not cell.display:
            return
        service = cell.service
        pinned = self.app.toggle_pin_service(service)
        if report_save_error(self.app, service.NAME):
            return
        needle = self.query_one("#filter", Input).value
        await self._rebuild_services(needle)
        for section in self._shown():
            match = next((item for item in section if item.service.ID == service.ID), None)
            if match is not None:
                match.focus()
                break
        msg = (
            tr("home.notify.pinned", name=service.NAME, default=f"Pinned {service.NAME}")
            if pinned
            else tr("home.notify.unpinned", name=service.NAME, default=f"Unpinned {service.NAME}")
        )
        self.notify(msg, timeout=2)

    @staticmethod
    def _country_label(code: str) -> str:
        if code == "INTL":
            return tr("home.country.international")
        return f"{_COUNTRY_NAMES.get(code, code)} ({code})"

    async def _rebuild_services(self, needle: str) -> None:
        """Replace cells so none of them retains a pre-reload service class."""
        area = self.query_one("#grid-area", VerticalScroll)
        await area.remove_children()
        self._populate(area, needle)

    def _active_source_services(self) -> list[type[Service]]:
        if self._service_source == "remote":
            return list(getattr(self.app, "remote_services", ()))
        return list(self.app.home_services)

    def _render_service_source_chips(self) -> None:
        local_count = len(self.app.home_services)
        remote_count = len(getattr(self.app, "remote_services", ()))
        source_chips = self.query("#service-source-chip")
        if source_chips:
            chip = source_chips.first(StatusChip)
            local_lbl = tr("home.source.local", default="Local")
            remote_lbl = tr("home.source.remote", default="Remote")
            if self._service_source == "remote":
                markup = (
                    f"[$dim]{local_lbl} ({local_count})[/] [$gutter]·[/] "
                    f"[bold $manifest]{remote_lbl} ({remote_count})[/]"
                )
            else:
                markup = (
                    f"[bold $foreground]{local_lbl} ({local_count})[/] [$gutter]·[/] "
                    f"[$manifest]{remote_lbl} ({remote_count})[/]"
                )
            chip.update(markup)
            chip.tooltip = tr(
                "home.source.tooltip",
                default="Switch between local services and remote services (Ctrl+L)",
            )
        refresh_chips = self.query("#service-refresh-chip")
        if refresh_chips:
            rchip = refresh_chips.first(StatusChip)
            refreshing = bool(getattr(self.app, "_remote_services_refreshing", False))
            has_servers = bool(
                self.app.config.remote_unidl_config().is_active
                or self.app.config.remote_service_servers()
            )
            rchip.display = self._service_source == "remote" or has_servers
            if refreshing:
                rchip.update(f"[$warn]↻ {tr('home.remote.syncing', default='Syncing…')}[/]")
            else:
                rchip.update(f"[$dim]↻ {tr('home.remote.refresh', default='Refresh')}[/]")
            rchip.tooltip = tr(
                "home.remote.refresh_tooltip",
                default="Sync newly added or updated remote services from configured servers",
            )

    def refresh_remote_services_ui(self, *, rebuild: bool = False) -> None:
        if not self.USES_SERVICE_GRID:
            return
        self._render_service_source_chips()
        if rebuild:
            self.rebuild()

    async def action_toggle_service_source(self) -> None:
        """Toggle Classic Home grid between local services and cached remote services."""
        if not self.USES_SERVICE_GRID:
            return
        if self._service_source == "local":
            has_servers = bool(
                self.app.config.remote_unidl_config().is_active
                or self.app.config.remote_service_servers()
            )
            if not has_servers:
                self.notify(
                    tr(
                        "home.remote.not_configured",
                        default="Activate Remote UniDL or add a custom URSP server in Settings first.",
                    ),
                    severity="warning",
                    timeout=5,
                )
                return
            self._service_source = "remote"
            # If never synced yet, trigger a non-blocking background fetch automatically
            mgr = getattr(self.app, "remote_service_manager", None)
            if mgr is not None and not mgr.classes and mgr.last_synced_at == 0:
                self.app.trigger_remote_services_refresh(manual=False)
        else:
            self._service_source = "local"
        needle = self.query_one("#filter", Input).value
        await self._rebuild_services(needle)
        self.query_one("#filter", Input).focus()

    def action_refresh_remote_services(self) -> None:
        """Manually refresh cached remote services in the background."""
        has_servers = bool(
            self.app.config.remote_unidl_config().is_active
            or self.app.config.remote_service_servers()
        )
        if not has_servers:
            self.notify(
                tr(
                    "home.remote.not_configured",
                    default="Activate Remote UniDL or add a custom URSP server in Settings first.",
                ),
                severity="warning",
                timeout=5,
            )
            return
        self.app.trigger_remote_services_refresh(manual=True)

    def _render_services_heading(self, count: int) -> None:
        """Keep the list summary, Local/Remote switcher, Refresh chip, and view control current."""
        summary = self.query_one("#service-list-summary", Static)
        heading_label = (
            tr("home.section.remote_services", default="REMOTE SERVICES").upper()
            if self._service_source == "remote"
            else tr("home.section.services").upper()
        )
        summary.update(
            f"[$muted]{heading_label}[/]  "
            f"[$dim]{tr('home.count_available', count=count)}[/]"
        )
        self._render_service_source_chips()
        self._render_service_view()

    def _add_section(
        self,
        area: VerticalScroll,
        title: str,
        note: str,
        services: list[type[Service]],
        numbers: dict[type[Service], int],
        *,
        show_heading: bool = True,
    ) -> None:
        if not services:
            return
        head: Static | None = None
        if show_heading:
            head = Static(
                f"[$muted]{visual_markup(title.upper())}[/]  [$dim]{note}[/]", classes="section-head"
            )
            area.mount(head)

        grid = Grid(classes="service-grid")
        area.mount(grid)
        grid.styles.grid_size_columns = self._columns

        cells = [
            ServiceCell(service, self._label(service, numbers[service]), index=index)
            for index, service in enumerate(services)
        ]
        grid.mount_all(cells)

        self._sections.append(cells)
        self._heads.append(head)
        self._grids.append(grid)

    def rebuild(self, needle: str | None = None) -> None:
        """Re-apply the filter, or rebuild the grid when home services changed."""
        if needle is None:
            found = self.query("#filter")
            needle = found.first(Input).value if found else ""
        if self.USES_SERVICE_GRID:
            current_ids = tuple(service.ID for service in self._active_source_services())
            current_pinned = (
                self.app.pinned_service_ids() if hasattr(self.app, "pinned_service_ids") else ()
            )
            if (
                current_ids != self._built_service_ids
                or (self._service_source == "remote" and tuple(self.app.remote_services) != getattr(self, "_built_remote_classes", ()))
                or current_pinned != getattr(self, "_built_pinned_ids", ())
                or self._service_view() != self._built_view
                or self._service_source != getattr(self, "_built_source", "local")
            ):
                self.run_worker(
                    self._rebuild_services(needle),
                    exclusive=True,
                    group="home-grid-rebuild",
                )
                return
        if _is_number(needle.strip()):
            self.apply_filter("")
            self._highlight_number(int(needle.strip()))
        else:
            self.apply_filter(needle)

    def apply_filter(self, needle: str) -> None:
        """Show the cells that match, hide the rest.

        Hiding rather than rebuilding: `display: none` drops a cell out of the
        grid layout entirely, so the remaining ones reflow with no holes, and
        Existing widgets do not get destroyed and recreated on every keystroke.
        """
        needle = needle.strip().lower()
        self._refresh_recent_bar(visible=not needle)
        by_url = None
        if needle.startswith(("http://", "https://")):
            active_pool = self._active_source_services()
            for candidate in active_pool:
                if candidate.SUPPORTS_URL and candidate.matches_url(needle):
                    by_url = candidate
                    break
            if by_url is None:
                candidate = self.app.registry.for_url(needle)
                if candidate is not None and candidate in active_pool:
                    by_url = candidate
        visible = 0

        with self.app.batch_update():
            for index, cells in enumerate(self._sections):
                here = 0
                for cell in cells:
                    match = self._matches(cell.service, needle, by_url)
                    cell.display = match
                    cell.remove_class("targeted")
                    here += match
                # an empty section is a heading over nothing
                head = self._heads[index]
                if head is not None:
                    head.display = here > 0
                self._grids[index].display = here > 0
                visible += here

            if needle and visible == 0:
                # say what to do about it, not just that it happened
                # escaped: the needle is whatever was typed, and "[" made the
                # message erase the very thing it was reporting - "[/]" crashed it
                self._no_match.update(
                    f"[$foreground]{tr('home.no_match_title', needle=visual_markup(needle))}[/]\n"
                    f"[$dim]{tr('home.no_match_hint')}[/]"
                )
                self._no_match.display = True
            elif not needle and visible == 0 and self._service_source == "remote":
                self._no_match.update(
                    f"[$foreground]{tr('home.remote.empty_title', default='No remote services cached yet')}[/]\n"
                    f"[$dim]{tr('home.remote.empty_hint', default='Click ↻ Refresh to sync from your active API key or custom URSP server.')}[/]"
                )
                self._no_match.display = True
            else:
                self._no_match.display = False

        # a hidden widget must not keep the focus, or the arrow keys have
        # nowhere to go from
        focused = self.app.focused
        if isinstance(focused, ServiceCell) and not focused.display:
            self.query_one("#filter", Input).focus()

    @staticmethod
    def _matches(service: type[Service], needle: str, by_url: type[Service] | None) -> bool:
        if not needle:
            return True
        if by_url is not None:
            return service is by_url
        return (
            needle in service.NAME.lower()
            or needle in service.ID.lower()
            or needle in service.tag().lower()
            or any(needle in alias.lower() for alias in service.ALIASES)
        )

    @staticmethod
    def _label(service: type[Service], number: int) -> str:
        """Number, brand name, and the service tag.

        The tag is shown because it is what a shared command or a note from
        someone using unshackle will call this platform, and typing it here has
        to find the same thing.
        """
        return f"[$gutter]{number:>3}[/]  {visual_markup(service.NAME)}  [$gutter]{visual_markup(service.tag())}[/]"

    # -------------------------------------------------------------- navigation
    def _shown(self) -> list[list[ServiceCell]]:
        """Sections as they currently look, hidden cells left out.

        Navigation walks this rather than the full lists, so a filtered grid
        moves the way it looks like it should: right from the last visible cell
        in a row goes to the next visible one, not into a hidden gap.
        """
        return [cells for cells in ([c for c in s if c.display] for s in self._sections) if cells]

    def _locate(self, shown: list[list[ServiceCell]]) -> tuple[int, int] | None:
        focused = self.app.focused
        if not isinstance(focused, ServiceCell):
            return None
        for section_index, cells in enumerate(shown):
            if focused in cells:
                return section_index, cells.index(focused)
        return None

    def action_move(self, rows: int, cols: int) -> None:
        shown = self._shown()
        if not shown:
            return
        located = self._locate(shown)
        if located is None:
            if rows < 0:
                shown[-1][-1].focus()
            else:
                shown[0][0].focus()
            return
        section, index = located
        cells = shown[section]

        if cols:
            target = index + cols
            if 0 <= target < len(cells):
                cells[target].focus()
            return

        columns = max(1, self._columns)
        col = index % columns
        current_row = index // columns
        last_row = (len(cells) - 1) // columns
        target = index + rows * columns
        if 0 <= target < len(cells):
            cells[target].focus()
            return

        if rows < 0:
            if section == 0:
                self.query_one("#filter", Input).focus()
            else:
                previous = shown[section - 1]
                prev_last_row_start = ((len(previous) - 1) // columns) * columns
                previous[min(prev_last_row_start + col, len(previous) - 1)].focus()
        elif current_row < last_row:
            # The final row of this section is shorter than ``columns``:
            # land on its last cell instead of skipping the row entirely.
            cells[-1].focus()
        elif section + 1 < len(shown):
            following = shown[section + 1]
            following[min(col, len(following) - 1)].focus()
        else:
            self.query_one("#filter", Input).focus()

    def action_jump(self, where: int) -> None:
        shown = self._shown()
        if not shown:
            return
        (shown[0][0] if where == 0 else shown[-1][-1]).focus()

    def _reload_target(self) -> type[Service] | None:
        """The service explicitly selected by focus, address, or filtering."""
        focused = self.app.focused
        if isinstance(focused, ServiceCell) and focused.display:
            return focused.service

        value = self.query_one("#filter", Input).value.strip()
        if _is_number(value):
            numbered = self._numbered.get(int(value))
            if numbered is not None:
                return numbered
        exact = self.app.registry.get(value) if value else None
        if exact is not None:
            return exact

        shown = {cell.service.ID: cell.service for section in self._shown() for cell in section}
        return next(iter(shown.values())) if len(shown) == 1 else None

    async def action_reload_service(self) -> None:
        """Explicitly reload one service package; never watch or patch sessions."""
        if not bool(self.app.globals.get("debug", False)):
            self.notify(
                tr("home.notify.reload_debug_off"),
                title=tr("home.notify.reload_debug_off_title"),
                severity="warning",
                timeout=6,
            )
            return
        service = self._reload_target()
        if service is None:
            self.notify(
                tr("home.notify.reload_pick"),
                title=tr("home.notify.reload_pick_title"),
                severity="warning",
                timeout=6,
            )
            return

        needle = self.query_one("#filter", Input).value
        try:
            result = self.app.reload_service_code(service)
        except ReloadError as exc:
            self.notify(
                str(exc),
                title=tr("home.notify.reload_fail_title", name=service.NAME),
                severity="error",
                timeout=9,
            )
            return

        await self._rebuild_services(needle)
        self.query_one("#filter", Input).focus()
        self.refresh_env()
        count = len(result.modules)
        self.notify(
            tr(
                "home.notify.reload_done",
                name=service.NAME,
                modules=tr("home.notify.modules", count=count),
                generation=result.generation,
                seconds=f"{result.seconds:.2f}",
            ),
            title=tr("home.notify.reload_done_title"),
            timeout=7,
        )

    # ------------------------------------------------------------------ events
    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        value = event.value.strip()
        if _is_number(value):
            # digits address a platform rather than describe one, so they point
            # at a cell instead of filtering the list
            self.apply_filter("")
            self._highlight_number(int(value))
            return
        self.apply_filter(value)

    def _highlight_number(self, number: int) -> None:
        wanted = self._numbered.get(number)
        first: ServiceCell | None = None
        for cells in self._sections:
            for cell in cells:
                if wanted is not None and cell.service is wanted:
                    cell.add_class("targeted")
                    if first is None:
                        first = cell
                else:
                    cell.remove_class("targeted")
        if first is not None:
            first.scroll_visible(animate=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        value = event.value.strip()
        if self._import_path(value):
            return
        if _is_number(value):
            service = self._numbered.get(int(value))
            if service is not None:
                self._open(service)
            else:
                self.notify(
                    tr("home.notify.no_platform_number", value=value),
                    severity="warning",
                    timeout=3,
                )
            return
        if value.lower().startswith(("http://", "https://")):
            from .beta_home import _ChoicePicker, link_matches, preferred_link

            candidates = link_matches(self.app.all_services, value)
            if candidates:
                priority = self.app.config.remote_unidl_config().services_priority
                chosen = preferred_link(candidates, priority)
                if chosen is not None:
                    self.app.open_service(chosen, target=value)
                else:
                    choices = [
                        (svc, svc.NAME, getattr(svc, "REMOTE_SOURCE_NAME", svc.ID))
                        for svc in candidates
                    ]

                    def open_choice(service) -> None:
                        if service is not None:
                            self.app.open_service(service, target=value)

                    self.app.push_screen(_ChoicePicker(tr("beta.choose_service"), choices), open_choice)
                return
        shown = self._shown()
        if shown:
            self._open(shown[0][0].service)

    @staticmethod
    def _resolve_export_path(value: str) -> Path | None:
        raw = value.strip()
        if len(raw) > 1 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1]
        candidates = [raw]
        if os.name != "nt" and "\\" in raw:
            try:
                parts = shlex.split(value.strip())
            except ValueError:
                parts = []
            if len(parts) == 1 and parts[0] != raw:
                candidates.append(parts[0])
        for candidate in candidates:
            if not candidate.lower().endswith(".json"):
                continue
            try:
                probe = Path(candidate).expanduser()
                if probe.is_file():
                    return probe
            except (OSError, RuntimeError, ValueError):
                # Search text may contain a malformed path or an unknown ~user.
                continue
        return None

    def _import_path(self, value: str, *, clear_input: bool = True) -> bool:
        """An export file pasted into the box. Returns whether it was one.

        The same box already takes a URL and opens the platform that can deal with
        it, so it is the screen's "here is a thing, handle it" field - and a file
        somebody sent you is exactly that. It also means the import route does not
        depend on the status line having room for its chip, and that a file can be
        finished from wherever it landed instead of being moved first.

        Only a path that exists and reads as an export. Anything else falls through
        to filtering the list, because ".json" in a platform name is not a claim
        about the file system.
        """
        from ..core import exports

        path = self._resolve_export_path(value)
        if path is None:
            return False
        try:
            document = exports.read(path)
        except exports.ExportError as exc:
            self.notify(
                f"{path.name}: {exc}",
                title=tr("home.notify.not_export_title"),
                severity="error",
                timeout=8,
            )
            return True
        if clear_input:
            self.query_one("#filter", Input).value = ""
        if len(document.entries) > 1:
            # A path pasted into the home input follows the same explicit batch
            # rule as the export-folder screen: never start the first title merely
            # because it happens to be first in the JSON file.
            from .import_screen import ExportEntryScreen

            self.app.push_screen(ExportEntryScreen(document, source_name=path.name))
            return True
        if self.app.open_import(document):
            self.notify(tr("home.notify.importing", label=document.label()), timeout=4)
        return True

    def on_service_cell_chosen(self, event: ServiceCell.Chosen) -> None:
        event.stop()
        self._open(event.service)

    def on_recent_service_chip_chosen(self, event: RecentServiceChip.Chosen) -> None:
        event.stop()
        self.app.open_service(event.service)

    def on_service_cell_focused(self, event: ServiceCell.Focused) -> None:
        event.stop()
        event.cell.scroll_visible(animate=False)

    def _open(self, service: type[Service]) -> None:
        value = self.query_one("#filter", Input).value.strip()
        target = value if value.lower().startswith(("http://", "https://")) else None
        self.app.open_service(service, target=target)

    # -------------------------------------------------------------- back level
    def go_back(self) -> bool:
        """The bottom of the stack: clear the filter, never pop."""
        filter_input = self.query_one("#filter", Input)
        if filter_input.value:
            filter_input.value = ""
        filter_input.focus()
        return True
