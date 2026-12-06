"""Unified Transfer Center (active background downloads + persistent history) & ffprobe Media Info modal."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, OptionList, Static, Tab, Tabs
from textual.widgets.option_list import Option

from ..core.i18n import cell_width, tr
from ..core.scheduler import format_local_time
from ..core.transfer_history import (
    TransferRecord,
    format_elapsed,
    format_media_info_rows,
    format_size_bytes,
    open_in_file_manager,
    probe_media_info,
)
from .bidi import escape_markup, visual_text
from .chrome import Chrome, CloseMark, KeyBar, fit_modal_card
from .clipboard import write_system_clipboard
from .input import ClipboardInput as Input
from .mini_dock import (
    DOCK_STOP_CONFIRM_WINDOW,
    ScheduledDockItem,
    _bar,
    _clip,
    _controller_state,
    _controller_title,
    _dock_item_key,
    _elapsed_for,
    _stage_label,
)
from .terminal_progress import format_speed, parse_frame_metrics

_SPINNER_FRAMES = "⣾⣽⣻⢿⡿⣟⣯⣷"


def _active_option_id(item: Any) -> str:
    kind, ident = _dock_item_key(item)
    return f"{kind}:{ident}"


def _safe(text: object) -> str:
    return escape_markup(str(text or ""))


def _pad_label(label: str, width: int) -> str:
    """Pad a display label by terminal cell width so CJK/wide locales align cleanly."""
    pad = " " * max(1, width - cell_width(label))
    return f"{_safe(label)}{pad}"


def _copy_text(app: Any, text: str) -> bool:
    wrote = write_system_clipboard(text)
    copier = getattr(app, "copy_to_clipboard", None)
    if callable(copier):
        try:
            copier(text)
            return True
        except Exception:
            pass
    return bool(wrote)


class MediaInfoModal(ModalScreen[None]):
    """Read-only ffprobe summary modal for a finished media file."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("ctrl+b", "close", "Close", show=False),
        Binding("c", "copy_info", "Copy", show=False),
        Binding("o", "open_folder", "Open folder", show=False),
    ]

    def __init__(self, path: Path | str, *, title: str = "") -> None:
        super().__init__()
        self.media_path = Path(path)
        self.media_title = title or self.media_path.name
        self._plain_summary = ""
        self._rows: list[tuple[str, str]] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="media-info-card"):
            with Horizontal(classes="modal-head"):
                yield Static(
                    f"[bold $accent]{_safe(tr('media_info.title', default='Media info'))}[/]  "
                    f"[$dim]{_safe(_clip(self.media_title, 48))}[/]",
                    id="media-info-head",
                )
                yield CloseMark()
            with VerticalScroll(id="media-info-scroll"):
                yield Static(
                    f"[$dim]{_safe(tr('media_info.loading', default='Probing media streams with ffprobe…'))}[/]",
                    id="media-info-body",
                )
            with HorizontalScroll(classes="modal-card-actions"):
                yield Button(tr("transfers.open_folder", default="Open folder"), id="media-info-open")
                yield Button(tr("media_info.copy", default="Copy"), id="media-info-copy")
                yield Button(tr("common.close", default="Close"), id="media-info-close")
            yield KeyBar(
                ("o", tr("transfers.open_folder", default="Open folder")),
                ("c", tr("media_info.copy", default="Copy")),
                ("esc", tr("common.close", default="Close")),
            )

    def _fit_card(self) -> None:
        fit_modal_card(self, "#media-info-card", "#media-info-scroll")

    def on_mount(self) -> None:
        self._fit_card()
        self.call_after_refresh(self._fit_card)
        self.run_worker(self._probe_worker, thread=True, exclusive=True)

    def on_resize(self) -> None:
        self._fit_card()
        self.call_after_refresh(self._fit_card)

    def _probe_worker(self) -> None:
        ffprobe_bin: str | None = None
        try:
            helpers = getattr(self.app.config, "helpers", None)
            if isinstance(helpers, dict):
                cand = helpers.get("ffprobe")
                if cand:
                    ffprobe_bin = str(cand)
        except Exception:
            ffprobe_bin = None
        try:
            info = probe_media_info(self.media_path, ffprobe_bin=ffprobe_bin)
            rows = format_media_info_rows(info, file_path=self.media_path)
            self.app.call_from_thread(self._apply_rows, rows, "")
        except Exception as exc:
            self.app.call_from_thread(self._apply_rows, [], str(exc))

    def _apply_rows(self, rows: list[tuple[str, str]], error: str) -> None:
        if not self.is_mounted:
            return
        body = self.query_one("#media-info-body", Static)
        if error:
            body.update(f"[$bad]{_safe(error)}[/]")
            self._plain_summary = f"{self.media_path}\n{error}"
            self._fit_card()
            self.call_after_refresh(self._fit_card)
            return
        self._rows = list(rows)
        if not rows:
            body.update(f"[$dim]{_safe(tr('media_info.empty', default='No media stream metadata found.'))}[/]")
            self._plain_summary = str(self.media_path)
            self._fit_card()
            self.call_after_refresh(self._fit_card)
            return
        label_col = min(22, max(12, *(cell_width(label) for label, _ in rows)) + 2)
        lines: list[str] = []
        plain: list[str] = [str(self.media_path)]
        for label, value in rows:
            lines.append(f"[$muted]{_pad_label(label, label_col)}[/] [$foreground]{_safe(value)}[/]")
            plain.append(f"{label}: {value}")
        body.update("\n".join(lines))
        self._plain_summary = "\n".join(plain)
        self._fit_card()
        self.call_after_refresh(self._fit_card)

    def action_close(self) -> None:
        self.dismiss(None)

    def go_back(self) -> bool:
        self.dismiss(None)
        return True

    def action_copy_info(self) -> None:
        text = self._plain_summary or str(self.media_path)
        if _copy_text(self.app, text):
            self.app.notify(tr("media_info.copied", default="Media info copied."), timeout=2)

    def action_open_folder(self) -> None:
        ok, detail = open_in_file_manager(self.media_path)
        if not ok:
            self.app.notify(detail, severity="warning", timeout=3)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "media-info-open":
            self.action_open_folder()
        elif bid == "media-info-copy":
            self.action_copy_info()
        elif bid == "media-info-close":
            self.action_close()


class TransfersScreen(Screen[None]):
    """Unified task center for live background downloads and persistent transfer history."""

    BINDINGS = [
        Binding("ctrl+b", "go_back_action", "Back", show=False),
        Binding("b", "back_shortcut", "Back", show=False),
        Binding("escape", "handle_escape", "Quit", show=False, priority=True),
        Binding("1", "switch_tab_key('tab-active')", "Active", show=False),
        Binding("2", "switch_tab_key('tab-history')", "History", show=False),
        Binding("slash", "focus_filter", "Filter", show=False),
        Binding("p", "pause_active_shortcut", "Pause / Resume", show=False),
        Binding("x", "stop_active_shortcut", "Stop", show=False),
        Binding("o", "open_folder_shortcut", "Open folder", show=False),
        Binding("c", "copy_path_shortcut", "Copy path", show=False),
        Binding("m", "media_info_shortcut", "Media info", show=False),
        Binding("d", "delete_history_shortcut", "Delete", show=False),
        Binding("C", "clear_history_shortcut", "Clear history", show=False),
        Binding("enter", "activate_selected", "Open", show=False),
    ]

    def __init__(self, *, initial_tab: str = "tab-active") -> None:
        super().__init__()
        self._initial_tab = initial_tab if initial_tab in {"tab-active", "tab-history"} else "tab-active"
        self._active_tab = self._initial_tab
        self._active_items: list[Any] = []
        self._history_records: list[TransferRecord] = []
        self._selected_active_key: str = ""
        self._selected_record_id: str = ""
        self._stop_armed: tuple[str, float] | None = None
        self._clear_armed_at: float = 0.0
        self._poll_timer = None
        self._last_active_sig: Any = None
        self._last_history_sig: Any = None

    def compose(self) -> ComposeResult:
        yield Chrome(can_go_back=True, show_search=False, show_settings=True)
        yield Static(tr("transfers.title", default="Transfers & history"), id="masthead")
        yield Static("", id="transfers-summary")
        yield Tabs(
            Tab(tr("transfers.tab.active", default="Active"), id="tab-active"),
            Tab(tr("transfers.tab.history", default="History"), id="tab-history"),
            id="transfers-tabs",
        )
        with Vertical(id="transfers-body"):
            with Horizontal(id="transfers-filter-row"):
                yield Input(
                    placeholder=tr("transfers.filter_placeholder", default="Filter history by title, service, or quality…"),
                    id="transfers-filter",
                )
            with Horizontal(id="transfers-split"):
                yield OptionList(id="transfers-list")
                with VerticalScroll(id="transfers-detail-pane"):
                    yield Static("", id="transfers-detail")
            with HorizontalScroll(id="transfers-actions"):
                yield Button(tr("transfers.restore", default="Open / Restore"), variant="primary", id="tr-btn-open")
                yield Button(tr("transfers.pause_resume", default="Pause / Resume"), id="tr-btn-pause")
                yield Button(tr("transfers.stop", default="Stop"), id="tr-btn-stop")
                yield Button(tr("transfers.open_folder", default="Open folder"), variant="primary", id="tr-btn-folder")
                yield Button(tr("transfers.copy_path", default="Copy path"), id="tr-btn-copy")
                yield Button(tr("transfers.media_info", default="Media info"), id="tr-btn-mediainfo")
                yield Button(tr("transfers.delete", default="Delete"), id="tr-btn-delete")
                yield Button(tr("transfers.clear", default="Clear history"), id="tr-btn-clear")
        yield KeyBar()

    def on_mount(self) -> None:
        tabs = self.query_one("#transfers-tabs", Tabs)
        # If Active tab was requested but there are no live background items, land cleanly on History
        items = self._current_dock_items()
        if self._initial_tab == "tab-active" and not items:
            self._active_tab = "tab-history"
        tabs.active = self._active_tab
        self._apply_responsive_layout()
        self._sync_tab_chrome()
        self.refresh_data(force=True)
        self._poll_timer = self.set_interval(1.0, self._poll_active)
        self.query_one("#transfers-list", OptionList).focus()
        self.scroll_y = 0

    def on_resize(self) -> None:
        if self.is_mounted:
            self._apply_responsive_layout()

    def _apply_responsive_layout(self) -> None:
        found = self.query("#transfers-split")
        if not found:
            return
        split = found.first(Horizontal)
        width = self.size.width or getattr(self.app.size, "width", 100)
        height = self.size.height or getattr(self.app.size, "height", 28)
        hide_detail = height < 20 or width < 56
        stacked = (not hide_detail) and width < 92
        split.set_class(hide_detail, "hide-detail")
        split.set_class(stacked, "stacked")

    def on_unmount(self) -> None:
        if self._poll_timer is not None:
            self._poll_timer.stop()
            self._poll_timer = None

    def on_screen_resume(self) -> None:
        self.refresh_data(force=True)

    def _typing(self) -> bool:
        return isinstance(self.focused, Input)

    def _current_dock_items(self) -> list[Any]:
        return list(getattr(self.app, "dock_items", ()) or ())

    def _history_signature(self) -> tuple[Any, ...]:
        store = getattr(self.app, "transfer_store", None)
        if store is None:
            return ()
        query = self.query_one("#transfers-filter", Input).value if self.is_mounted else ""
        records = store.list_records(query=query)
        return (
            query,
            len(records),
            tuple((r.id, r.status, r.finished_at) for r in records[:8]),
        )

    def _poll_active(self) -> None:
        if not self.is_mounted or not self.is_current:
            return
        self._render_summary()
        if self._active_tab == "tab-active":
            self._refresh_active_list(force=False)
        else:
            sig = self._history_signature()
            if sig != self._last_history_sig:
                self._refresh_history_list()

    def _sync_tab_chrome(self) -> None:
        is_active = self._active_tab == "tab-active"
        self.query_one("#transfers-filter-row", Horizontal).display = not is_active
        self.query_one("#tr-btn-open", Button).display = is_active
        self.query_one("#tr-btn-pause", Button).display = is_active
        self.query_one("#tr-btn-stop", Button).display = is_active
        self.query_one("#tr-btn-folder", Button).display = not is_active
        self.query_one("#tr-btn-copy", Button).display = not is_active
        self.query_one("#tr-btn-mediainfo", Button).display = not is_active
        self.query_one("#tr-btn-delete", Button).display = not is_active
        self.query_one("#tr-btn-clear", Button).display = not is_active
        bar = self.query_one(KeyBar)
        if is_active:
            bar.render_pairs(
                ("enter", tr("transfers.restore", default="Open / Restore")),
                ("p", tr("transfers.pause_resume", default="Pause / Resume")),
                ("x", tr("transfers.stop", default="Stop")),
                ("1/2", tr("transfers.switch_tab", default="Tabs")),
                ("^b", "back"),
            )
        else:
            bar.render_pairs(
                ("o", tr("transfers.open_folder", default="Open folder")),
                ("c", tr("transfers.copy_path", default="Copy path")),
                ("m", tr("transfers.media_info", default="Media info")),
                ("/", tr("transfers.filter_short", default="Filter")),
                ("d", tr("transfers.delete", default="Delete")),
                ("^b", "back"),
            )

    def _render_summary(self) -> None:
        items = self._current_dock_items()
        active_running = sum(1 for item in items if _controller_state(item) == "running")
        active_paused = sum(1 for item in items if _controller_state(item) == "paused")
        store = getattr(self.app, "transfer_store", None)
        stats = store.summary() if store is not None else {"total": 0, "done": 0, "failed": 0}
        state_bits: list[str] = []
        if active_running:
            state_bits.append(f"[$ok]{active_running} {_safe(tr('transfers.running_short', default='running'))}[/]")
        if active_paused:
            state_bits.append(f"[$warn]{active_paused} {_safe(tr('transfers.paused_short', default='paused'))}[/]")
        state_note = f" ({', '.join(state_bits)})" if state_bits else ""
        text = (
            f"[$muted]{_safe(tr('transfers.tab.active', default='Active'))}[/] "
            f"[bold $accent]{len(items)}[/]"
            + state_note
            + f"  [$gutter]·[/]  [$muted]{_safe(tr('transfers.tab.history', default='History'))}[/] "
            f"[$fg2]{stats['total']}[/]"
            + (f"  [$ok]✓ {stats['done']}[/]" if stats.get("done") else "")
            + (f"  [$bad]✗ {stats['failed']}[/]" if stats.get("failed") else "")
        )
        self.query_one("#transfers-summary", Static).update(text)

    def refresh_data(self, *, force: bool = False) -> None:
        self._render_summary()
        if self._active_tab == "tab-active":
            self._refresh_active_list(force=force)
        else:
            self._refresh_history_list()

    def _active_item_snapshot(self, item: Any) -> tuple[Any, ...]:
        is_sched = isinstance(item, ScheduledDockItem)
        rows = list(item.rows) if is_sched else (item.frame_snapshot()[1] if hasattr(item, "frame_snapshot") else [])
        pct, speed_bps, _ = parse_frame_metrics(rows, spinner_chars=_SPINNER_FRAMES)
        return (
            _dock_item_key(item),
            _controller_state(item),
            _controller_title(item),
            pct,
            int(speed_bps or 0) // 10_000,
            _elapsed_for(item),
            item.stage if is_sched else "",
        )

    def _refresh_active_list(self, *, force: bool = False) -> None:
        items = self._current_dock_items()
        sig = tuple(self._active_item_snapshot(item) for item in items)
        if not force and sig == self._last_active_sig:
            return
        self._last_active_sig = sig
        self._active_items = items

        opt_list = self.query_one("#transfers-list", OptionList)
        prev_key = self._selected_active_key
        opt_list.clear_options()
        if not items:
            opt_list.add_option(
                Option(f"[$dim]{_safe(tr('transfers.no_active', default='No active background downloads.'))}[/]", id="__empty__", disabled=True)
            )
            self._selected_active_key = ""
            self._render_active_detail(None)
            self._sync_action_buttons()
            return

        target_idx = 0
        for idx, item in enumerate(items):
            key = _active_option_id(item)
            if key == prev_key:
                target_idx = idx
            is_sched = isinstance(item, ScheduledDockItem)
            state = _controller_state(item)
            rows = list(item.rows) if is_sched else (item.frame_snapshot()[1] if hasattr(item, "frame_snapshot") else [])
            pct, speed_bps, _ = parse_frame_metrics(rows, spinner_chars=_SPINNER_FRAMES)
            svc_id = item.service_id if is_sched else str(getattr(getattr(item, "service", None), "ID", "") or "dl")
            title = _clip(_controller_title(item), 34)
            glyph, role = {
                "running": ("▸", "ok"),
                "paused": ("‖", "warn"),
                "waiting": ("●", "warn"),
                "attention": ("⚠", "warn"),
                "done": ("✓", "ok"),
                "failed": ("✗", "bad"),
                "stopped": ("⊘", "muted"),
            }.get(state, ("▸", "accent"))
            prefix = "[$dim]◷[/] " if is_sched else ""
            metric = f"[$accent]{pct}%[/]" if pct is not None else f"[$dim]{_safe(state)}[/]"
            spd = format_speed(speed_bps)
            spd_bit = f"  [$dim]{_safe(spd)}[/]" if spd else ""
            prompt = f"[${role}]{glyph}[/] {prefix}[$accent]{_safe(svc_id)}[/]  [bold $fg2]{_safe(visual_text(title))}[/]  {metric}{spd_bit}"
            opt_list.add_option(Option(prompt, id=key))

        opt_list.highlighted = target_idx
        self._selected_active_key = _active_option_id(items[target_idx])
        self._render_active_detail(items[target_idx])
        self._sync_action_buttons()

    def _refresh_history_list(self) -> None:
        store = getattr(self.app, "transfer_store", None)
        query = self.query_one("#transfers-filter", Input).value if self.is_mounted else ""
        records = store.list_records(query=query) if store is not None else []
        self._history_records = records
        self._last_history_sig = (
            query,
            len(records),
            tuple((r.id, r.status, r.finished_at) for r in records[:8]),
        )

        opt_list = self.query_one("#transfers-list", OptionList)
        prev_id = self._selected_record_id
        opt_list.clear_options()
        if not records:
            msg = (
                tr("transfers.no_matches", default="No matching transfer records.")
                if query.strip()
                else tr("transfers.no_history", default="No transfer history yet.")
            )
            opt_list.add_option(Option(f"[$dim]{_safe(msg)}[/]", id="__empty__", disabled=True))
            self._selected_record_id = ""
            self._render_history_detail(None)
            self._sync_action_buttons()
            return

        target_idx = 0
        for idx, rec in enumerate(records):
            if rec.id == prev_id:
                target_idx = idx
            glyph, role = {
                "done": ("✓", "ok"),
                "failed": ("✗", "bad"),
                "cancelled": ("⊘", "warn"),
            }.get(rec.status, ("·", "muted"))
            src_tag = "[$dim]◷[/] " if rec.source == "scheduled" else ""
            size_str = format_size_bytes(rec.size_bytes)
            tail = " · ".join(bit for bit in (rec.quality_summary, size_str) if bit)
            tail_markup = f"  [$dim]{_safe(_clip(tail, 28))}[/]" if tail else ""
            prompt = (
                f"[${role}]{glyph}[/] {src_tag}[$accent]{_safe(rec.service_id or '?')}[/]  "
                f"[$foreground]{_safe(_clip(visual_text(rec.display_name), 36))}[/]{tail_markup}"
            )
            opt_list.add_option(Option(prompt, id=rec.id))

        opt_list.highlighted = target_idx
        self._selected_record_id = records[target_idx].id
        self._render_history_detail(records[target_idx])
        self._sync_action_buttons()

    def _selected_active_item(self) -> Any | None:
        if self._active_tab != "tab-active" or not self._active_items:
            return None
        for item in self._active_items:
            if _active_option_id(item) == self._selected_active_key:
                return item
        return self._active_items[0]

    def _selected_record(self) -> TransferRecord | None:
        if self._active_tab != "tab-history" or not self._history_records:
            return None
        for rec in self._history_records:
            if rec.id == self._selected_record_id:
                return rec
        return self._history_records[0]

    def _render_active_detail(self, item: Any | None) -> None:
        detail = self.query_one("#transfers-detail", Static)
        if item is None:
            detail.update(
                f"[$dim]{_safe(tr('transfers.active_empty_hint', default='Minimize any download with - / ^d or run a scheduled job to monitor it here.'))}[/]"
            )
            return
        is_sched = isinstance(item, ScheduledDockItem)
        state = _controller_state(item)
        title = _controller_title(item)
        svc = item.service_id if is_sched else str(getattr(getattr(item, "service", None), "NAME", "") or getattr(getattr(item, "service", None), "ID", ""))
        rows = list(item.rows) if is_sched else (item.frame_snapshot()[1] if hasattr(item, "frame_snapshot") else [])
        pct, speed_bps, _ = parse_frame_metrics(rows, spinner_chars=_SPINNER_FRAMES)
        elapsed = _elapsed_for(item)

        lbl_status = tr("transfers.field.status", default="Status")
        lbl_progress = tr("transfers.field.progress", default="Progress")
        lbl_stage = tr("transfers.field.stage", default="Stage")
        lbl_elapsed = tr("transfers.field.elapsed", default="Elapsed")
        col_w = max(10, *(cell_width(s) for s in (lbl_status, lbl_progress, lbl_stage, lbl_elapsed))) + 2

        lines = [
            f"[bold $foreground]{_safe(visual_text(title))}[/]",
            f"[$muted]{_safe(svc)}  ·  {_safe(tr('transfers.kind.scheduled', default='Scheduled') if is_sched else tr('transfers.kind.manual', default='Manual'))}[/]",
            "[$gutter]──────────────────────────[/]",
            f"[$muted]{_pad_label(lbl_status, col_w)}[/] [$accent]{_safe(state)}[/]",
        ]
        if pct is not None:
            spd = format_speed(speed_bps)
            lines.append(
                f"[$muted]{_pad_label(lbl_progress, col_w)}[/] "
                f"[$accent]{_bar(pct, 16)}[/] {pct}%" + (f" · {spd}" if spd else "")
            )
        elif is_sched:
            lines.append(f"[$muted]{_pad_label(lbl_stage, col_w)}[/] [$fg2]{_safe(_stage_label(item.stage))}[/]")
        if elapsed:
            lines.append(f"[$muted]{_pad_label(lbl_elapsed, col_w)}[/] [$fg2]{_safe(elapsed)}[/]")
        if rows:
            lines.append("")
            for row in rows[:5]:
                lines.append(f"[$dim]{_safe(_clip(row, 54))}[/]")
        detail.update("\n".join(lines))

    def _render_history_detail(self, rec: TransferRecord | None) -> None:
        detail = self.query_one("#transfers-detail", Static)
        if rec is None:
            detail.update(
                f"[$dim]{_safe(tr('transfers.history_empty_hint', default='Finished and failed downloads will appear here automatically.'))}[/]"
            )
            return
        status_role = {"done": "ok", "failed": "bad", "cancelled": "warn"}.get(rec.status, "muted")
        lbl_status = tr("transfers.field.status", default="Status")
        lbl_finished = tr("transfers.field.finished", default="Finished")
        lbl_quality = tr("transfers.field.quality", default="Quality")
        lbl_size = tr("transfers.field.size", default="Size")
        lbl_elapsed = tr("transfers.field.elapsed", default="Elapsed")
        col_w = max(10, *(cell_width(s) for s in (lbl_status, lbl_finished, lbl_quality, lbl_size, lbl_elapsed))) + 2
        lines = [
            f"[bold $foreground]{_safe(visual_text(rec.display_name))}[/]",
            f"[$muted]{_safe(rec.service_name or rec.service_id)}  ·  {_safe(rec.source)}[/]",
            "[$gutter]──────────────────────────[/]",
            f"[$muted]{_pad_label(lbl_status, col_w)}[/] [${status_role}]{_safe(rec.status)}[/]",
            f"[$muted]{_pad_label(lbl_finished, col_w)}[/] [$fg2]{_safe(format_local_time(rec.finished_at))}[/]",
        ]
        if rec.quality_summary:
            lines.append(f"[$muted]{_pad_label(lbl_quality, col_w)}[/] [$fg2]{_safe(rec.quality_summary)}[/]")
        size_str = format_size_bytes(rec.size_bytes)
        if size_str:
            lines.append(f"[$muted]{_pad_label(lbl_size, col_w)}[/] [$fg2]{_safe(size_str)}[/]")
        el_str = format_elapsed(rec.elapsed_seconds)
        if el_str:
            lines.append(f"[$muted]{_pad_label(lbl_elapsed, col_w)}[/] [$fg2]{_safe(el_str)}[/]")
        primary = rec.primary_path
        if primary is not None:
            exists_mark = "[$ok]✓[/]" if primary.exists() else "[$warn]✗[/]"
            lines.append("")
            lines.append(f"[$muted]{_safe(tr('transfers.field.path', default='Output'))}[/] {exists_mark}")
            lines.append(f"[$fg2]{_safe(str(primary))}[/]")
        elif rec.status in {"failed", "cancelled"} or not rec.artifacts:
            lines.append("")
            lines.append(
                f"[$dim]{_safe(tr('transfers.no_output_file', default='No output file was created.'))}[/]"
            )
        if len(rec.artifacts) > 1:
            lines.append(f"[$dim]+{len(rec.artifacts) - 1} {_safe(tr('transfers.more_files', default='additional file(s)'))}[/]")
        if rec.error:
            lines.append("")
            lines.append(f"[$bad]{_safe(rec.error)}[/]")
        detail.update("\n".join(lines))

    def _sync_action_buttons(self) -> None:
        if self._active_tab == "tab-active":
            item = self._selected_active_item()
            is_sched = isinstance(item, ScheduledDockItem)
            state = _controller_state(item) if item is not None else ""
            self.query_one("#tr-btn-open", Button).disabled = item is None
            self.query_one("#tr-btn-pause", Button).disabled = item is None or is_sched or state not in {"running", "paused"}
            self.query_one("#tr-btn-stop", Button).disabled = item is None
        else:
            rec = self._selected_record()
            primary = rec.primary_path if rec is not None else None
            has_file = primary is not None and primary.is_file()
            has_path = primary is not None
            self.query_one("#tr-btn-folder", Button).disabled = not has_path
            self.query_one("#tr-btn-copy", Button).disabled = not has_path
            self.query_one("#tr-btn-mediainfo", Button).disabled = not has_file
            self.query_one("#tr-btn-delete", Button).disabled = rec is None
            self.query_one("#tr-btn-clear", Button).disabled = not bool(self._history_records)

    # ------------------------------------------------------------------ events
    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        tab_id = event.tab.id or "tab-active"
        if tab_id in {"tab-active", "tab-history"}:
            self._active_tab = tab_id
            self._sync_tab_chrome()
            self.refresh_data(force=True)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "transfers-filter" and self._active_tab == "tab-history":
            self._refresh_history_list()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "transfers-filter":
            event.stop()
            self.query_one("#transfers-list", OptionList).focus()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        opt_id = str(event.option.id or "")
        if not opt_id or opt_id == "__empty__":
            return
        if self._active_tab == "tab-active":
            self._selected_active_key = opt_id
            self._render_active_detail(self._selected_active_item())
        else:
            self._selected_record_id = opt_id
            self._render_history_detail(self._selected_record())
        self._sync_action_buttons()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        opt_id = str(event.option.id or "")
        if not opt_id or opt_id == "__empty__":
            return
        if self._active_tab == "tab-active":
            self._selected_active_key = opt_id
            self._open_selected_active()
        else:
            self._selected_record_id = opt_id
            self._open_media_info()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "tr-btn-open":
            self._open_selected_active()
        elif bid == "tr-btn-pause":
            self._toggle_pause_selected()
        elif bid == "tr-btn-stop":
            self._stop_selected_active()
        elif bid == "tr-btn-folder":
            self._open_selected_folder()
        elif bid == "tr-btn-copy":
            self._copy_selected_path()
        elif bid == "tr-btn-mediainfo":
            self._open_media_info()
        elif bid == "tr-btn-delete":
            self._delete_selected_history()
        elif bid == "tr-btn-clear":
            self._clear_history()

    # ----------------------------------------------------------------- actions
    def action_switch_tab(self, tab_id: str) -> None:
        if tab_id in {"tab-active", "tab-history"}:
            self._active_tab = tab_id
            self.query_one("#transfers-tabs", Tabs).active = tab_id
            self._sync_tab_chrome()
            self.refresh_data(force=True)

    def action_switch_tab_key(self, tab_id: str) -> None:
        if self._typing():
            return
        self.action_switch_tab(tab_id)

    def action_focus_filter(self) -> None:
        if self._active_tab != "tab-history":
            self.action_switch_tab("tab-history")
        self.query_one("#transfers-filter", Input).focus()

    def action_handle_escape(self) -> None:
        if self._typing():
            inp = self.query_one("#transfers-filter", Input)
            if inp.value:
                inp.value = ""
                self._refresh_history_list()
            self.query_one("#transfers-list", OptionList).focus()
            return
        self.app.action_global_quit()

    def action_activate_selected(self) -> None:
        if self._typing():
            self.query_one("#transfers-list", OptionList).focus()
            return
        if isinstance(self.focused, (Tabs, Tab)):
            self.query_one("#transfers-list", OptionList).focus()
            return
        if isinstance(self.focused, Button):
            return
        if self._active_tab == "tab-active":
            self._open_selected_active()
        else:
            self._open_media_info()

    def action_pause_active_shortcut(self) -> None:
        if not self._typing() and self._active_tab == "tab-active":
            self._toggle_pause_selected()

    def action_stop_active_shortcut(self) -> None:
        if not self._typing() and self._active_tab == "tab-active":
            self._stop_selected_active()

    def action_open_folder_shortcut(self) -> None:
        if not self._typing() and self._active_tab == "tab-history":
            self._open_selected_folder()

    def action_copy_path_shortcut(self) -> None:
        if not self._typing() and self._active_tab == "tab-history":
            self._copy_selected_path()

    def action_media_info_shortcut(self) -> None:
        if not self._typing() and self._active_tab == "tab-history":
            self._open_media_info()

    def action_delete_history_shortcut(self) -> None:
        if not self._typing() and self._active_tab == "tab-history":
            self._delete_selected_history()

    def action_clear_history_shortcut(self) -> None:
        if not self._typing() and self._active_tab == "tab-history":
            self._clear_history()

    def action_back_shortcut(self) -> None:
        if self._typing():
            return
        self.app.action_global_back()

    def action_go_back_action(self) -> None:
        self.app.action_global_back()

    def go_back(self) -> bool:
        if self._typing():
            self.query_one("#transfers-list", OptionList).focus()
            return True
        return False

    # ------------------------------------------------------------ concrete ops
    def _open_selected_active(self) -> None:
        item = self._selected_active_item()
        if item is None:
            return
        if isinstance(item, ScheduledDockItem):
            opener = getattr(self.app, "open_scheduled_dock_item", None)
            if callable(opener):
                opener(item)
        else:
            restore = getattr(self.app, "restore_minimized_session", None)
            if callable(restore):
                restore(item)

    def _toggle_pause_selected(self) -> None:
        item = self._selected_active_item()
        if item is None or isinstance(item, ScheduledDockItem):
            return
        if getattr(item, "batch_paused", False) and not getattr(item, "job_running", False):
            resume = getattr(item, "resume_batch", None)
            if callable(resume):
                resume()
        elif getattr(item, "pause_requested", False):
            resume = getattr(item, "resume_delivery", None)
            if callable(resume):
                resume()
        else:
            pause = getattr(item, "pause_delivery", None)
            if callable(pause):
                pause()
        self.refresh_data(force=True)
        sync = getattr(self.app, "sync_mini_dock", None)
        if callable(sync):
            sync()

    def _stop_selected_active(self) -> None:
        item = self._selected_active_item()
        if item is None:
            return
        state = _controller_state(item)
        is_sched = isinstance(item, ScheduledDockItem)
        if state in {"done", "failed", "stopped"} or (is_sched and state != "running"):
            fn = getattr(
                self.app,
                "dismiss_scheduled_dock_item" if is_sched else "dismiss_minimized_session",
                None,
            )
            if callable(fn):
                fn(item)
            self.refresh_data(force=True)
            return
        key = _active_option_id(item)
        now = time.monotonic()
        if self._stop_armed and self._stop_armed[0] == key and (now - self._stop_armed[1]) <= DOCK_STOP_CONFIRM_WINDOW:
            self._stop_armed = None
            fn = getattr(
                self.app,
                "stop_and_dismiss_scheduled_dock_item" if is_sched else "stop_and_dismiss_minimized_session",
                None,
            )
            if callable(fn):
                fn(item)
            self.refresh_data(force=True)
            return
        self._stop_armed = (key, now)
        name = _clip(_controller_title(item), 32)
        self.app.notify(
            tr("mini_dock.confirm_stop", name=name, default=f"Press stop again within 3s to stop '{name}'."),
            severity="warning",
            timeout=3,
        )

    def _open_selected_folder(self) -> None:
        rec = self._selected_record()
        if rec is None or rec.primary_path is None:
            return
        ok, detail = open_in_file_manager(rec.primary_path)
        if not ok:
            self.app.notify(detail, severity="warning", timeout=3)

    def _copy_selected_path(self) -> None:
        rec = self._selected_record()
        if rec is None or rec.primary_path is None:
            return
        if _copy_text(self.app, str(rec.primary_path)):
            self.app.notify(tr("transfers.path_copied", default="Output path copied."), timeout=2)

    def _open_media_info(self) -> None:
        rec = self._selected_record()
        if rec is None:
            return
        if rec.primary_path is None:
            self.app.notify(
                tr("transfers.no_output_file", default="No output file was created."),
                severity="warning",
                timeout=3,
            )
            return
        if not rec.primary_path.is_file():
            self.app.notify(
                tr("transfers.file_missing", default="Output file is no longer on disk."),
                severity="warning",
                timeout=3,
            )
            return
        self.app.push_screen(MediaInfoModal(rec.primary_path, title=rec.display_name))

    def _delete_selected_history(self) -> None:
        rec = self._selected_record()
        store = getattr(self.app, "transfer_store", None)
        if rec is None or store is None:
            return
        store.delete_record(rec.id)
        self.refresh_data(force=True)

    def _clear_history(self) -> None:
        store = getattr(self.app, "transfer_store", None)
        if store is None or not self._history_records:
            return
        now = time.monotonic()
        if (now - self._clear_armed_at) > 4.0:
            self._clear_armed_at = now
            self.app.notify(
                tr("transfers.confirm_clear", default="Click Clear again within 4s to wipe transfer history."),
                severity="warning",
                timeout=4,
            )
            return
        self._clear_armed_at = 0.0
        store.clear()
        self.refresh_data(force=True)


__all__ = ["MediaInfoModal", "TransfersScreen"]
