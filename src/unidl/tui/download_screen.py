"""Screen 4: UniDL downloading.

One purpose, and it is in the name: this screen exists because something is being
fetched. It is pushed at the moment the download starts and it carries UniDL's
own output and the queue behind it.  Back returns to the page that launched the
delivery; an active transfer is cancelled as part of that navigation.

It used to be "delivery" in a wider sense - either downloading, or showing the
command we would have run instead - so it was opened for every job and headed
"nothing will be downloaded" when there was nothing to download. A saved command
is not a download, and it now stays on the screen the flow is running on, in a
card, next to everything else that run reported. See
:meth:`SessionController._show_command`.

The header is plain bold text, same as screen 3 - the hierarchy of block letters
stops at the service screen.
"""

from __future__ import annotations

import re
import time
from bisect import bisect_left
from collections import Counter, deque
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Static

from ..core.i18n import localize_progress_line, tr
from ..core.playback import inspectable_key_rows
from ..core.terminal_cells import cell_width, fit_middle
from .askhost import AskHost
from .audio import AudioPreview, AudioPreviewWidget
from .bidi import visual_text
from .chrome import Chrome, ChromeButton, StatusChip
from .job_details import JobDetailsScreen
from .logline import safe_terminal_text
from .scroll_tail import TailVerticalScroll
from .session import (
    CANCELLED,
    DONE,
    FAILED,
    QUEUED,
    RUNNING,
    SKIPPED,
    _track_highlights,
)
from .terminal_progress import (
    PROGRESS_ERROR,
    PROGRESS_HIDDEN,
    PROGRESS_INDETERMINATE,
    PROGRESS_NORMAL,
    PROGRESS_PAUSED,
    format_speed,
    format_terminal_title,
    parse_frame_metrics,
    render_sparkline,
)

if TYPE_CHECKING:
    from ..core.engine import TrackSet
    from ..core.playback import Playback

#: state -> (glyph, palette role). A glyph as well as a colour, so the states are
#: still distinguishable where colour is not.
STATE_MARK = {
    QUEUED: ("○", "dim"),
    RUNNING: ("▸", "accent"),
    DONE: ("✓", "ok"),
    FAILED: ("✗", "error"),
    SKIPPED: ("·", "warn"),
    CANCELLED: ("⊘", "muted"),
}

BAR_WIDTH = 12

# Download progress is state, not a high-frame-rate animation. Five paints per
# second keeps counters current while coalescing bursts from VOD workers and live
# recorders. This also leaves enough UI time for resize and input events.
FRAME_SECONDS = 0.2
SPINNER_FRAMES = "⣾⣽⣻⢿⡿⣟⣯⣷"


def _elapsed_text(seconds: float) -> str:
    """Format the whole delivery clock without tying it to a mux status row."""
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _styled_track_text(stream: object, palette) -> Text:
    """A default-colour row with colour applied only to format badges."""
    format_line = getattr(stream, "format_line", None)
    value = visual_text(str(format_line() if callable(format_line) else stream))
    result = Text(value, style=palette.fg)
    occupied: list[tuple[int, int]] = []
    for term, role in sorted(
        _track_highlights(stream), key=lambda item: len(item[0]), reverse=True
    ):
        pattern = (
            rf"(?<![A-Za-z0-9_-]){re.escape(term)}"
            rf"(?![A-Za-z0-9_-])"
        )
        for match in re.finditer(pattern, value, flags=re.IGNORECASE):
            span = match.span()
            if any(span[0] < end and start < span[1] for start, end in occupied):
                continue
            colour = getattr(palette, role.replace("-", "_"), palette.fg)
            result.stylize(f"bold {colour}", *span)
            occupied.append(span)
    return result


def _styled_progress_text(
    rows: list[str], palette, *, spinner_frame: str | None = None
) -> Text:
    """Render progress bars with theme-aware filled and empty segments.

    The native progress contract intentionally contains plain text, so Core does
    not know about Rich or Textual colours.  At this presentation boundary the
    bar glyphs are unambiguous: active work is the manifest colour, completed
    work is green, and the remaining rail is a quiet structural grey.
    """
    rendered: list[Text] = []
    for row in rows:
        clean = safe_terminal_text(row)
        if spinner_frame:
            clean = "".join(
                spinner_frame if character in SPINNER_FRAMES else character
                for character in clean
            )
        # Completion belongs to the state token, not arbitrary provider text.
        # A save name such as ``Done.100%.mkv`` must not paint an active bar green.
        is_done = bool(
            re.search(
                r"(?<![A-Za-z0-9_])(?:Done|Downloaded|Recorded)(?=\s*(?:✓)?$)",
                clean,
            )
        )
        if not is_done and ("━" in clean or "─" in clean):
            is_done = bool(re.search(r"━+\s+100%(?!\d)", clean)) and not bool(
                re.search(
                    r"(?<![A-Za-z0-9_])(?:Downloading|Failed|Stopped|Paused|Muxing|Decrypting|Converting)(?![A-Za-z0-9_])",
                    clean,
                )
            )
        clean = localize_progress_line(clean)
        line = Text(clean, style=palette.fg)
        filled_style = palette.ok if is_done else palette.manifest
        for match in re.finditer(r"━+", clean):
            line.stylize(f"bold {filled_style}", *match.span())
        for match in re.finditer(r"─+", clean):
            line.stylize(palette.gutter, *match.span())
        rendered.append(line)
    result = Text("\n").join(rendered)
    # The sampler's layout key is the row count. Translation or a narrow
    # viewport must not turn one logical row into two physical rows.
    result.no_wrap = True
    result.overflow = "crop"
    return result


class QueueRow(Static):
    """One queue row: every status opens its own read-only history.

    Clickable rather than focusable: the queue is a report, and giving it focus
    would put a second cursor on a screen that already has one in the log and one
    in whatever is being asked. A row that can be acted on says so on the row.
    """

    ALLOW_SELECT = False

    def __init__(self, line, *, job, index: int) -> None:
        super().__init__(line, classes="queue-row" + (" retryable" if job.retryable else ""))
        self.job = job
        self.index = index
        self.render_key = None

    def on_click(self, event) -> None:
        event.stop()
        inspect = getattr(self.screen, "show_job_details", None)
        if callable(inspect):
            inspect(self.job)


def _order_queue_rows(target: VerticalScroll, current: list[QueueRow], wanted: list[QueueRow]) -> None:
    if current == wanted:
        return
    # Leave the longest already-ordered subsequence mounted in place. A
    # swap at opposite ends of a long queue should move just two DOM nodes.
    rank = {row: i for i, row in enumerate(current)}
    tails: list[int] = []
    ends: list[int] = []
    previous = [-1] * len(wanted)
    for i, row in enumerate(wanted):
        value = rank[row]
        slot = bisect_left(tails, value)
        if slot:
            previous[i] = ends[slot - 1]
        if slot == len(tails):
            tails.append(value)
            ends.append(i)
        else:
            tails[slot], ends[slot] = value, i
    stable = ends[-1]
    for i in range(len(wanted) - 1, -1, -1):
        if i == stable:
            stable = previous[i]
        elif i + 1 < len(wanted):
            target.move_child(wanted[i], before=wanted[i + 1])
        else:
            target.move_child(wanted[i], after=-1)


#: How much of a shortened name is worth keeping at the front. The rest of the
#: room goes to the tail, because that is where the release half lives - the
#: resolution and the range are the two things this header is glanced at for, and
#: they are the part a plain end-truncation would throw away.
_HEAD_SHARE = 0.6


def fit(name: str, room: int) -> str:
    """``name`` shortened from the middle to at most ``room`` columns.

    A save name is one unbreakable word, so a header that cannot fit it wraps it
    to a second line - and this header is one line tall, which means the name
    disappears entirely. Rather than let that happen, or give the header a second
    row it only needs on a narrow terminal, drop the middle: both ends stay
    readable and the full name is still on the log line below.
    """
    return fit_middle(name, room, head_share=_HEAD_SHARE)


def _bar(done: int, total: int) -> str:
    """A fixed-width progress bar, because a percentage alone reads as noise."""
    if total <= 0:
        return "░" * BAR_WIDTH
    filled = max(0, min(BAR_WIDTH, round(BAR_WIDTH * done / total)))
    return "█" * filled + "░" * (BAR_WIDTH - filled)


class DownloadScreen(AskHost):
    """What UniDL is doing, while it is doing it."""

    BINDINGS = [
        *AskHost.BINDINGS,
        Binding("p", "pause_shortcut", "Pause / Resume", show=False),
        Binding("minus", "minimize_shortcut", "Minimize", show=False),
        Binding("ctrl+d", "minimize", "Minimize", show=False),
        Binding("L", "cycle_speed_limit", "Speed limit", show=False),
        Binding("P", "pick_track_preset", "Track preset", show=False),
        Binding("R", "retry_all_shortcut", "Retry failed", show=False),
        Binding("o", "open_output_folder", "Open folder", show=False),
    ]

    #: the log is visible here, but its compact default still leaves progress
    #: and the resolved stream details readable while work is active
    LOG_CLASSES = "delivery"
    #: the delivery header and the status row already say what is happening, so
    #: a third note in the middle of the screen would just be repetition
    WAITING_TEXT = ""
    def __init__(self, controller) -> None:
        super().__init__(controller)
        #: what the header is currently about, kept so a resize can re-shorten the
        #: name for the new width. Cleared once the run is over, because from then
        #: on the header says how it went rather than what is being fetched.
        self._described: Playback | None = None
        self._described_tracks: TrackSet | None = None
        #: Kept for the detail chips and result overlays while the finished
        #: screen is being inspected.
        self._chapter_playback: Playback | None = None
        #: Version sampled from SessionController's latest-frame slot. Idle
        #: timer ticks compare this before parsing ANSI or touching a widget.
        self._shown_frame_version = -1
        self._frame_rows = 0
        #: The elapsed clock belongs to the delivery screen, not the transient
        #: mux/decrypt status row. It is reset for each title and frozen on done.
        self._download_started_at: float | None = None
        self._download_finished_at: float | None = None
        self._paused_total = 0.0
        self._pause_started_at: float | None = None
        self._shown_elapsed = ""
        self._animation_frame = 0
        self._speed_samples: deque[float] = deque(maxlen=16)
        self._peak_speed_bps = 0.0
        self._last_speed_bps: float | None = None
        self._last_percent: int | None = None
        self._last_spinning = False
        self._terminal_finished = False
        self._done_announced = False

    def compose_identity(self) -> ComposeResult:
        yield from self.compose_service_identity()
        yield Static("", id="param-line")
        with Horizontal(id="delivery-head-row"):
            yield Static("", id="delivery-head")
            yield StatusChip(
                "show_chapters", id="delivery-chapters", classes="chapter-chip"
            )
            yield StatusChip(
                "show_lyrics", id="delivery-lyrics", classes="chapter-chip"
            )
            yield StatusChip(
                "show_attachments", id="delivery-attachments", classes="chapter-chip"
            )
        with Horizontal(id="delivery-done-actions"):
            yield StatusChip("open_output_folder", id="delivery-open-folder", classes="chapter-chip")
            yield StatusChip("copy_output_path", id="delivery-copy-path", classes="chapter-chip")
            yield StatusChip("show_media_info", id="delivery-media-info", classes="chapter-chip")
        yield Static("", id="delivery-elapsed")
        with Horizontal(id="queue-summary-row"):
            yield Static("", id="queue-summary")
            yield StatusChip(
                "retry_failed", id="queue-retry-all", classes="chapter-chip"
            )
        yield Static("", id="status-line")

    def chrome_widget(self) -> Chrome:
        """Make minimizing and pausing visible controls, not hidden behind Back."""
        return Chrome(
            can_go_back=self.CAN_GO_BACK,
            left_actions=(
                ("⌄", "Minimize", "screen.minimize", "chrome-minimize"),
                ("‖", "Pause", "screen.stop_resume", "chrome-stop"),
            ),
        )

    def compose_content(self) -> ComposeResult:
        with Horizontal(id="delivery-main"):
            with Vertical(id="delivery-audio-side"):
                yield AudioPreviewWidget(id="delivery-audio-preview")
            with Vertical(id="delivery-main-left"):
                # The resolved download contract is the main body of this screen.
                # It owns the flexible space above the live progress card, and
                # gives that space back when the log is explicitly expanded.
                with TailVerticalScroll(id="delivery-details"):
                    yield Static("", id="delivery-details-body")
                yield Static("", id="delivery-frame")
                yield TailVerticalScroll(id="queue-list")
                yield from self.compose_ask_area()

    @property
    def can_minimize_now(self) -> bool:
        """Single guard shared by minimize shortcuts, chrome buttons, and dock restores."""
        return (
            not self.waiting
            and getattr(self, "_current_ask", None) is None
            and bool(getattr(self.controller, "can_minimize", False))
        )

    def key_hints(self) -> list[tuple[str, str]]:
        """Show Back as navigation; stopping is a side effect while a job runs.

        Back always means one page up.  If a native transfer is still active the
        controller receives a cancellation signal before this screen is popped,
        but the key itself is not repurposed as a second stop/confirm action.

        The two queue keys are only offered when there is something for them to do:
        skipping while nothing runs, or retrying with nothing failed, would be keys
        that answer nothing.
        """
        batch_paused = getattr(self.controller, "batch_paused", False)
        stopping = self.controller.cancel_requested and (not batch_paused or self.controller.job_running)
        back = "stopping..." if stopping else "back"
        log_action = {
            "normal": "expand the log",
            "tall": "collapse the log",
            "collapsed": "show the log",
        }.get(self._log_state, "toggle the log")
        pause_hint: list[tuple[str, str]] = []
        if getattr(self, "_current_ask", None) is None:
            if batch_paused and not self.controller.job_running:
                if getattr(self.controller, "can_resume_batch", False):
                    pause_hint = [("p", "resume")]
            elif (
                self.controller.job_running
                or getattr(self.controller, "title_delay_active", False)
            ) and not (
                self.controller.cancel_requested
                or getattr(self.controller, "recording_stop_requested", False)
            ):
                pause_hint = [("p", "resume" if self.controller.pause_requested else "pause")]
        minimize_hint: list[tuple[str, str]] = (
            [("-", "minimize")]
            if self.can_minimize_now
            else []
        )
        speed_hint: list[tuple[str, str]] = []
        if self.controller.job_running and self._current_ask is None:
            cur_bps = getattr(
                getattr(getattr(self.controller, "engine", None), "downloader", None),
                "live_speed_limit_bps",
                None,
            )
            if cur_bps:
                speed_hint = [("L", tr("delivery.limit_active", speed=format_speed(cur_bps), default=f"limit {format_speed(cur_bps)}"))]
            else:
                speed_hint = [("L", tr("delivery.limit_hint", default="speed limit"))]
        done_hints: list[tuple[str, str]] = []
        if self._showing_output_actions():
            done_hints = [
                ("o", tr("transfers.open_folder", default="open folder")),
                ("c", tr("transfers.copy_path", default="copy path")),
                ("m", tr("transfers.media_info", default="media info")),
            ]
        return [
            ("^b", back),
            *minimize_hint,
            *pause_hint,
            *speed_hint,
            *done_hints,
            *self.queue_hints(),
            *([] if done_hints else self.chapter_hints()),
            *self.lyrics_hints(),
            *([] if done_hints else self.attachments_hints()),
            ("^l", log_action),
            ("drag", "select text to copy it"),
            ("^s", "settings"),
        ]

    def refresh_keys(self) -> None:
        super().refresh_keys()
        self._refresh_queue_retry_chip()
        min_found = self.query("#chrome-minimize")
        if min_found:
            min_found.first(ChromeButton).set_enabled(self.can_minimize_now)
        found = self.query("#chrome-stop")
        if not found:
            return
        button = found.first(ChromeButton)
        if getattr(self.controller, "batch_paused", False) and not self.controller.job_running:
            ready = getattr(self.controller, "can_resume_batch", False)
            button.set_label("▶" if ready else "…", "Resume" if ready else "Starting")
            button.set_enabled(ready)
            return
        if self.controller.job_running or getattr(self.controller, "title_delay_active", False):
            if self.controller.cancel_requested or getattr(self.controller, "recording_stop_requested", False):
                button.set_label("…", "Stopping")
                button.set_enabled(False)
            elif self.controller.pause_requested:
                button.set_label("▶", "Resume")
                button.set_enabled(True)
            else:
                button.set_label("‖", "Pause")
                button.set_enabled(True)
            return
        if self.controller._retry_pending or getattr(self.controller, "batch_busy", False):
            button.set_label("…", "Starting")
            button.set_enabled(False)
            return
        retryable = any(job.retryable for job in self.controller.jobs)
        button.set_label("▶" if retryable else "✓", "Resume" if retryable else "Done")
        button.set_enabled(retryable)

    def action_pause_shortcut(self) -> None:
        """Keyboard pause/resume only when no prompt owns the keyboard."""
        if self._current_ask is not None:
            return
        self.action_stop_resume()

    def action_minimize_shortcut(self) -> None:
        """Keyboard minimize ('m') only when no prompt owns the keyboard."""
        if self._current_ask is not None:
            return
        self.action_minimize()

    def action_minimize(self) -> None:
        """Minimize this active download into the floating background mini-window."""
        if not self.can_minimize_now:
            return
        minimizer = getattr(self.app, "minimize_session", None)
        if callable(minimizer):
            minimizer(self.controller, self)

    def action_retry_all_shortcut(self) -> None:
        """One-key retry of all failed/stopped rows when no prompt owns the keyboard."""
        if self._current_ask is not None:
            return
        self.action_retry_failed()

    def _refresh_queue_retry_chip(self) -> None:
        found = self.query("#queue-retry-all")
        if not found:
            return
        chip = found.first(StatusChip)
        controller = self.controller
        busy = bool(
            getattr(
                controller,
                "batch_busy",
                getattr(controller, "job_running", False)
                or getattr(controller, "_retry_pending", False),
            )
        )
        batch_paused = bool(getattr(controller, "batch_paused", False))
        rescuable = sum(1 for job in getattr(controller, "jobs", ()) if getattr(job, "retryable", False))
        if rescuable > 0 and not busy and not batch_paused:
            chip.update(f"↻ {tr('delivery.retry_failed_btn', count=rescuable)}")
            chip.display = True
        else:
            chip.update("")
            chip.display = False

    def action_stop_resume(self) -> None:
        """Pause the active job in place, resume it, or retry a finished row."""
        if getattr(self.controller, "batch_paused", False) and not self.controller.job_running:
            if self.controller.request_resume_batch():
                self.app.disarm_quit()
                self.notify(tr("delivery.notify.resumed"), timeout=4)
            self.refresh_keys()
            return
        if self.controller.job_running or getattr(self.controller, "title_delay_active", False):
            if self.controller.pause_requested:
                if self.controller.request_resume_pause():
                    self.notify(tr("delivery.notify.resumed"), timeout=4)
                else:
                    self.notify(tr("delivery.notify.already_stopping"), timeout=3)
                self.refresh_keys()
                return
            if self.controller.request_pause():
                self.notify(tr("delivery.notify.paused"), timeout=5)
            else:
                self.notify(tr("delivery.notify.already_stopping"), timeout=3)
            self.refresh_keys()
            return
        job = next(
            (job for job in reversed(self.controller.jobs) if job.retryable),
            None,
        )
        if job is None:
            self.notify(tr("delivery.notify.nothing_resume"), timeout=3)
            return
        if self.controller.retry([job]):
            self.notify(tr("delivery.notify.resuming", name=job.name), timeout=4)
        else:
            self.notify(tr("delivery.notify.wait_job"), timeout=3)
        self.refresh_keys()

    def prepare_quit(self, *, second_press: bool = False) -> bool:
        """Stop the stalled title on first Esc; cancel batch and exit on second.

        Returns True when this screen already displayed a unified quit/stop
        notification so the app does not stack a second toast on top of it.
        """
        active = bool(
            self.controller.job_running
            or getattr(self.controller, "title_delay_active", False)
        )
        batch_paused = bool(getattr(self.controller, "batch_paused", False))
        if second_press:
            if active or batch_paused:
                self.controller.request_cancel()
                self.refresh_keys()
            return False
        if active and not self.controller.cancel_requested and (not batch_paused or self.controller.job_running):
            has_more = getattr(self.controller, "has_remaining_batch", None)
            stop_pause = getattr(self.controller, "request_stop_and_pause_batch", None)
            delay_only = not self.controller.job_running
            if (delay_only or batch_paused or (callable(has_more) and has_more())) and callable(stop_pause):
                if stop_pause():
                    if delay_only:
                        self.notify(tr("delivery.notify.paused_quit_again"), timeout=5)
                        self.refresh_keys()
                        return True
                    self.notify(
                        tr(
                            "delivery.notify.stopped_batch_paused",
                            default="Stopped current title and paused queue — ^r retry · p resume · Esc again to cancel batch & quit",
                        ),
                        timeout=5,
                    )
                    self.refresh_keys()
                    return True
            self.controller.request_cancel()
            self.notify(
                tr(
                    "delivery.notify.stopped_single_quit",
                    default="Stopping current download — ^r to retry · press Esc again to quit",
                ),
                timeout=5,
            )
            self.refresh_keys()
            return True
        if batch_paused:
            self.notify(
                tr(
                    "delivery.notify.paused_quit_again",
                    default="Queue is paused — p to resume · press Esc again to cancel batch & quit",
                ),
                timeout=5,
            )
            return True
        return False

    def _on_host_mount(self) -> None:
        chapters_found = self.query("#delivery-chapters")
        if chapters_found:
            chapters_found.first(StatusChip).display = False
        lyrics_found = self.query("#delivery-lyrics")
        if lyrics_found:
            lyrics_found.first(StatusChip).display = False
        attachments_found = self.query("#delivery-attachments")
        if attachments_found:
            attachments_found.first(StatusChip).display = False
        retry_found = self.query("#queue-retry-all")
        if retry_found:
            retry_found.first(StatusChip).display = False
        # Restore delivery timing, description, and pending asks when returning from minimized dock
        if self._download_started_at is None and getattr(self.controller, "_delivery_started_at", None) is not None:
            self._download_started_at = self.controller._delivery_started_at
            self._download_finished_at = getattr(self.controller, "_delivery_finished_at", None)
            self._paused_total = float(getattr(self.controller, "_delivery_paused_total", 0.0) or 0.0)
            self._pause_started_at = getattr(self.controller, "_delivery_pause_started_at", None)
            self._speed_samples = deque(
                getattr(self.controller, "_delivery_speed_samples", ()) or (),
                maxlen=16,
            )
            self._peak_speed_bps = float(getattr(self.controller, "_delivery_peak_speed_bps", 0.0) or 0.0)
        if self._chapter_playback is None and getattr(self.controller, "_delivery_chapter_playback", None) is not None:
            self._chapter_playback = self.controller._delivery_chapter_playback
        if (
            self._described is None
            and getattr(self.controller, "_delivery_playback", None) is not None
            and not (getattr(self.controller, "finished", False) and getattr(self.controller, "queue_complete", False))
        ):
            self.describe(
                self.controller._delivery_playback,
                getattr(self.controller, "_delivery_tracks", None),
                reset_clock=False,
            )

        self.refresh_keys()
        queue = getattr(self.controller, "queue_jobs", None)
        self.render_queue(queue() if callable(queue) else self.controller.jobs, self.controller.batch_total)
        # a screen that appears while something is already downloading shows it
        version, rows = self.controller.frame_snapshot()
        self._record_frame_metrics(rows)
        self.show_frame(rows)
        self._shown_frame_version = version
        self._frame_rows = len(rows)
        self._render_elapsed()
        self._sync_terminal_progress()
        pop_ask = getattr(self.controller, "pop_pending_minimized_ask", None)
        if callable(pop_ask):
            pending = pop_ask()
            if pending is not None:
                self.show_ask(*pending)
        if getattr(self.controller, "finished", False) and getattr(self.controller, "queue_complete", False):
            self.mark_done()
        self.set_interval(FRAME_SECONDS, self._flush_frame)

    def _on_host_unmount(self) -> None:
        if getattr(self.controller, "minimized", False):
            return
        clear = getattr(getattr(self, "app", None), "clear_terminal_progress", None)
        if callable(clear):
            clear()

    def relocalize(self) -> None:
        """Redraw delivery header, details, queue, elapsed clock, and progress card."""
        super().relocalize()
        self._shown_elapsed = ""
        if self._described is not None:
            self.describe(
                self._described,
                self._described_tracks,
                reset_clock=False,
                refresh_audio=False,
            )
        elif getattr(self.controller, "queue_complete", False):
            self._render_done_header()
        queue = getattr(self.controller, "queue_jobs", None)
        self.render_queue(
            queue() if callable(queue) else self.controller.jobs,
            self.controller.batch_total,
        )
        version, rows = self.controller.frame_snapshot()
        self.show_frame(rows, layout=False)
        self._shown_frame_version = version
        self._frame_rows = len(rows)
        self._render_elapsed()

    def _theme_changed(self, theme=None) -> None:
        """Repaint delivery header, details, queue, elapsed clock, and progress card."""
        super()._theme_changed(theme)
        self._shown_elapsed = ""
        if self._described is not None:
            self.describe(
                self._described,
                self._described_tracks,
                reset_clock=False,
                refresh_audio=False,
            )
        elif getattr(self.controller, "queue_complete", False):
            self._render_done_header()
        queue = getattr(self.controller, "queue_jobs", None)
        self.render_queue(
            queue() if callable(queue) else self.controller.jobs,
            self.controller.batch_total,
        )
        version, rows = self.controller.frame_snapshot()
        self.show_frame(rows, layout=False)
        self._shown_frame_version = version
        self._frame_rows = len(rows)
        self._render_elapsed()

    # ------------------------------------------------------------- UniDL's own
    def _is_delivery_paused(self) -> bool:
        controller = getattr(self, "controller", None)
        job_running = bool(getattr(controller, "job_running", False))
        delay_active = bool(getattr(controller, "title_delay_active", False))
        pause_req = bool(getattr(controller, "pause_requested", False))
        batch_paused = bool(getattr(controller, "batch_paused", False))
        return bool(((job_running or delay_active) and pause_req) or (batch_paused and not job_running))

    def _record_frame_metrics(self, rows: list[str]) -> None:
        """Extract live percent and aggregate speed samples from Core's frame."""
        percent, speed_bps, spinning = parse_frame_metrics(rows, spinner_chars=SPINNER_FRAMES)
        self._last_percent = percent
        self._last_spinning = spinning
        paused = self._is_delivery_paused()
        if speed_bps is not None and not paused:
            samples = getattr(self, "_speed_samples", None)
            if samples is None:
                samples = deque(maxlen=16)
                self._speed_samples = samples
            samples.append(speed_bps)
            self._last_speed_bps = speed_bps
            self._peak_speed_bps = max(float(getattr(self, "_peak_speed_bps", 0.0) or 0.0), speed_bps)
        elif speed_bps is None and not paused:
            self._last_speed_bps = None

    def _sync_terminal_progress(
        self,
        *,
        finished: bool = False,
        failed_count: int = 0,
        stopped_count: int = 0,
        total_jobs: int = 0,
    ) -> None:
        """Mirror live download state into OSC 9;4 progress and OSC 0 window title."""
        app = getattr(self, "app", None)
        setter = getattr(app, "set_terminal_progress", None)
        clearer = getattr(app, "clear_terminal_progress", None)
        if not callable(setter) or not callable(clearer):
            return
        controller = getattr(self, "controller", None)
        if finished:
            self._terminal_finished = True
            if failed_count > 0:
                setter(
                    PROGRESS_ERROR,
                    100,
                    title=format_terminal_title(
                        status_tag=tr("delivery.failed_n", failed=failed_count, total=total_jobs),
                    ),
                )
            elif stopped_count > 0:
                setter(
                    PROGRESS_HIDDEN,
                    0,
                    title=format_terminal_title(status_tag=tr("delivery.stopped")),
                )
            else:
                setter(
                    PROGRESS_HIDDEN,
                    0,
                    title=format_terminal_title(status_tag=tr("delivery.finished")),
                )
            return

        running = bool(
            getattr(controller, "job_running", False)
            or getattr(controller, "title_delay_active", False)
        )
        paused = self._is_delivery_paused()
        if not running and not paused:
            if getattr(self, "_terminal_finished", False):
                return
            clearer()
            return
        self._terminal_finished = False

        described = getattr(self, "_described", None)
        name = str(getattr(described, "save_name", "") or "")
        queue = getattr(controller, "queue_jobs", None)
        jobs = queue() if callable(queue) else list(getattr(controller, "jobs", ()))
        expected = getattr(controller, "batch_total", None) or len(jobs)
        batch_pos: tuple[int, int] | None = None
        if expected > 1:
            done_count = sum(
                1 for job in jobs if getattr(job, "state", "") in (DONE, FAILED, SKIPPED, CANCELLED)
            )
            current_num = min(expected, done_count + (1 if running else 0))
            batch_pos = (max(1, current_num), expected)

        pct = getattr(self, "_last_percent", None)
        speed_bps = getattr(self, "_last_speed_bps", None)
        spinning = bool(getattr(self, "_last_spinning", False))
        if paused:
            setter(
                PROGRESS_PAUSED,
                pct if pct is not None else 0,
                title=format_terminal_title(
                    percent=pct,
                    paused=True,
                    batch_pos=batch_pos,
                    name=name,
                ),
            )
        elif pct is not None and not (spinning and speed_bps is None):
            setter(
                PROGRESS_NORMAL,
                pct,
                title=format_terminal_title(
                    percent=pct,
                    speed_bps=speed_bps,
                    batch_pos=batch_pos,
                    name=name,
                ),
            )
        else:
            setter(
                PROGRESS_INDETERMINATE,
                0,
                title=format_terminal_title(
                    speed_bps=speed_bps,
                    batch_pos=batch_pos,
                    name=name,
                ),
            )

    def _flush_frame(self) -> None:
        """Paint progress, post-processing animation and elapsed time; UI thread."""
        self._sync_pause_clock()
        version, rows = self.controller.frame_snapshot()
        changed = version != self._shown_frame_version
        if changed:
            self._record_frame_metrics(rows)
        self._render_elapsed()
        self._sync_terminal_progress()
        animated = bool(rows) and any(character in SPINNER_FRAMES for row in rows for character in row)
        if not changed and not animated:
            return
        # Width is fixed by the panel. With the same row count the live counter
        # text cannot change this widget's geometry, so skip Textual's full layout
        # pass. A track appearing or disappearing still gets a normal layout.
        layout = len(rows) != self._frame_rows
        if animated:
            self._animation_frame = (
                getattr(self, "_animation_frame", 0) + 1
            ) % len(SPINNER_FRAMES)
            self.show_frame(
                rows,
                layout=layout,
                spinner_frame=SPINNER_FRAMES[self._animation_frame],
            )
        else:
            self.show_frame(rows, layout=layout)
        self._shown_frame_version = version
        self._frame_rows = len(rows)

    def show_frame(
        self,
        rows: list[str],
        *,
        layout: bool = True,
        spinner_frame: str | None = None,
    ) -> None:
        """Paint Core's plain structured display, replacing the prior picture."""
        found = self.query("#delivery-frame")
        if not found:
            return
        panel = found.first(Static)
        # The audio preview can take almost half the screen. Give Core the
        # progress panel's actual width rather than the whole terminal width.
        self.controller.update_frame_columns(panel.size.width or self.size.width)
        if not rows:
            panel.display = False
            panel.update("", layout=True)
            return
        body = _styled_progress_text(rows, self.app.palette, spinner_frame=spinner_frame)
        # Make the widget visible before replacing its renderable. This matters
        # when the first frame arrives after the delivery screen mounted hidden,
        # and avoids a blank bordered box on Textual versions that defer refreshes
        # for hidden widgets. Progress text is cheap and must repaint even when
        # the number of rows stays the same but the percentage changes.
        was_visible = panel.display
        want_visible = getattr(self, "_current_ask", None) is None
        panel.display = want_visible
        panel.update(body, layout=layout or (want_visible and not was_visible))

    def _sync_pause_clock(self) -> None:
        """Freeze the elapsed clock while a transfer or batch is paused."""
        paused = self._is_delivery_paused()
        if paused:
            if getattr(self, "_pause_started_at", None) is None:
                self._pause_started_at = time.monotonic()
            return
        started = getattr(self, "_pause_started_at", None)
        if started is None:
            return
        self._paused_total = float(getattr(self, "_paused_total", 0.0) or 0.0)
        self._paused_total += max(0.0, time.monotonic() - started)
        self._pause_started_at = None

    def _render_elapsed(self) -> None:
        # A few framework-level tests exercise the frame sampler with a tiny
        # object created via ``object.__new__``.  There is no widget tree in that
        # mode, and the elapsed decoration must remain presentation-only.
        if not hasattr(self, "_nodes"):
            return
        try:
            found = self.query("#delivery-elapsed")
        except Exception:
            return
        if not found:
            return
        widget = found.first(Static)
        if getattr(self, "_current_ask", None) is not None:
            if widget.display:
                widget.display = False
            self._shown_elapsed = ""
            return
        started_at = getattr(self, "_download_started_at", None)
        if started_at is None:
            if widget.display:
                widget.update("")
                widget.display = False
            self._shown_elapsed = ""
            return
        finished_at = getattr(self, "_download_finished_at", None) or time.monotonic()
        paused_total = float(getattr(self, "_paused_total", 0.0) or 0.0)
        pause_started = getattr(self, "_pause_started_at", None)
        if pause_started is not None:
            paused_total += max(0.0, time.monotonic() - pause_started)
        value = _elapsed_text(finished_at - started_at - paused_total)
        paused = self._is_delivery_paused()
        samples = list(getattr(self, "_speed_samples", ()))
        last_speed = getattr(self, "_last_speed_bps", None)
        peak_speed = float(getattr(self, "_peak_speed_bps", 0.0) or 0.0)
        wide = getattr(getattr(self, "size", None), "width", 100) >= 96
        spark = render_sparkline(samples, width=14 if wide else 10) if samples else ""
        finished = getattr(self, "_download_finished_at", None) is not None
        speed_label = "" if paused else (format_speed(peak_speed if finished else last_speed) if spark else "")
        peak_label = (
            tr("delivery.peak_speed", speed=format_speed(peak_speed))
            if (spark and wide and not finished and peak_speed > 0)
            else ""
        )
        shown = f"{'paused' if paused else 'elapsed'}:{value}:{spark}:{speed_label}:{peak_label}"
        if shown == getattr(self, "_shown_elapsed", ""):
            return
        self._shown_elapsed = shown
        palette = self.app.palette
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(
            f"{tr('delivery.paused')}   " if paused else f"{tr('delivery.elapsed')}  ",
            style=palette.warn if paused else palette.dim,
        )
        line.append(value, style=palette.fg2)
        if spark:
            line.append("  ·  ", style=palette.dim)
            spark_style = palette.warn if paused else (palette.ok if finished else palette.manifest)
            line.append(spark, style=spark_style)
            if speed_label:
                line.append("  ", style=palette.dim)
                if finished:
                    line.append(tr("delivery.peak_speed", speed=speed_label), style=palette.dim)
                else:
                    line.append(speed_label, style=palette.fg2)
            if peak_label:
                line.append(f"  ({peak_label})", style=palette.dim)
        widget.update(line)
        widget.display = True

    def clear_frame(self) -> None:
        self.show_frame([])
        # Only mark the snapshot consumed if it is still empty. A worker may
        # already have published the next job while the queue view was reset.
        version, rows = self.controller.frame_snapshot()
        if not rows:
            self._shown_frame_version = version
        self._frame_rows = 0

    # ------------------------------------------------------------------- queue
    def show_job_details(self, job) -> None:
        self.app.push_screen(JobDetailsScreen(self.controller, job))

    def render_queue(self, jobs: list, total: int | None) -> None:
        """Show where a batch has got to.

        Hidden for a single title: a one-line queue over a one-line job is
        restating the header. It appears once there is more than one thing to
        keep track of, which is exactly when you stop being able to.
        """
        summary_row = self.query("#queue-summary-row")
        summary = self.query("#queue-summary")
        listing = self.query("#queue-list")
        if not summary or not listing:
            return

        show = len(jobs) > 1 or (total or 0) > 1
        if summary_row:
            summary_row.first().display = show
        summary.first().display = show
        listing.first().display = show
        self._refresh_queue_retry_chip()
        target = listing.first(VerticalScroll)
        # remove() is scheduled by Textual. Hide retired rows immediately so
        # a second refresh in this event-loop turn cannot reclaim a dying row.
        existing = [row for row in target.children if isinstance(row, QueueRow) and row.display]
        wanted = {id(job) for job in jobs} if show else set()
        kept = []
        for row in existing:
            if id(row.job) in wanted:
                kept.append(row)
            else:
                row.display = False
                row.remove()
        if not show:
            self._queue_anchor = None
            return

        palette = self.app.palette
        counts = Counter(job.state for job in jobs)
        finished = counts[DONE] + counts[FAILED] + counts[SKIPPED] + counts[CANCELLED]
        expected = total if total else len(jobs)

        head = Text()
        head.append(_bar(finished, expected), style=palette.accent)
        head.append("  ")
        head.append(
            tr("delivery.queue_done", finished=finished, expected=expected),
            style=palette.fg,
        )
        for state, ident, role in (
            (FAILED, "delivery.queue_failed", "error"),
            (SKIPPED, "delivery.queue_skipped", "warn"),
            (CANCELLED, "delivery.queue_cancelled", "muted"),
        ):
            if counts[state]:
                head.append("  ·  ", style=palette.dim)
                head.append(tr(ident, count=counts[state]), style=getattr(palette, role))
        summary.first(Static).update(head)

        by_job = {id(row.job): row for row in kept}
        added = []
        rows = []
        hint = tr("job.open_hint")
        for index, job in enumerate(jobs, start=1):
            row = by_job.get(id(job))
            key = (index, job.name, job.state, job.note, bool(job.retryable), palette, hint)
            if row is not None and row.render_key == key:
                rows.append(row)
                continue
            mark, role = STATE_MARK[job.state]
            line = Text()
            line.append(f"{index:>3} ", style=palette.gutter)
            line.append(f"{mark} ", style=getattr(palette, role, palette.fg))
            line.append(
                visual_text(job.name),
                style=palette.fg if job.state == RUNNING else palette.fg2,
            )
            if job.note:
                line.append(f"  {visual_text(job.note)}", style=palette.dim)
            if row is not None:
                row.index = index
                row.update(line)
                row.set_class(bool(job.retryable), "retryable")
            else:
                row = QueueRow(line, job=job, index=index)
                added.append(row)
            row.tooltip = hint
            row.render_key = key
            rows.append(row)
        if added:
            target.mount_all(added)
        _order_queue_rows(target, kept + added, rows)
        if rows:
            active = next((row for row in rows if row.job.state == RUNNING), None)
            anchor = active or next((row for row in reversed(rows) if row.job.state != QUEUED), rows[0])
            identity = id(anchor.job)
            if identity != getattr(self, "_queue_anchor", None):
                self._queue_anchor = identity
                anchor.scroll_visible(animate=False)

    # ---------------------------------------------------------------- headline
    def describe(
        self,
        playback: Playback,
        tracks: TrackSet | None = None,
        *,
        reset_clock: bool = True,
        refresh_audio: bool = True,
    ) -> None:
        """Describe the file, selected streams and DRM material being delivered."""
        found = self.query("#delivery-head")
        if not found:
            return
        palette = self.app.palette
        if refresh_audio:
            audio_side = self.query("#delivery-audio-side")
            if audio_side:
                preview = self.query("#delivery-audio-preview")
                if preview:
                    preview.first(AudioPreviewWidget).set_preview(
                        AudioPreview.from_playback(playback) if playback.audio_only else None
                    )
        widget = found.first(Static)
        lead = tr("delivery.downloading")
        separator = "  ·  "
        chapter_text = ""
        if playback.chapters:
            from ..core.chapters import count_label

            chapter_text = count_label(playback.chapters)
        lyrics_text = (
            tr("lyrics.lines_n", count=len(playback.lyrics.lines))
            if playback.lyrics is not None
            else ""
        )
        attachment_text = ""
        if playback.attachments:
            from ..core.attachments import count_label

            attachment_text = count_label(playback.attachments)
        chip_room = sum(
            cell_width(value) + 3
            for value in (chapter_text, lyrics_text, attachment_text)
            if value
        )
        # widget.content_size.width already excludes sibling chip columns in
        # #delivery-head-row; only deduct chip_room when using screen fallback.
        if widget.content_size.width > 0:
            room = widget.content_size.width
        else:
            room = max(0, self.size.width - 4 - chip_room)
        name = fit(
            visual_text(playback.save_name),
            room - cell_width(lead) - cell_width(separator),
        )
        head = Text(no_wrap=True, overflow="ellipsis")
        head.append(lead, style=f"bold {palette.ok}")
        head.append(separator, style=palette.dim)
        head.append(name, style=palette.fg)
        widget.update(head)
        chapters_found = self.query("#delivery-chapters")
        if chapters_found:
            chip = chapters_found.first(StatusChip)
            if chapter_text:
                chip.update(chapter_text)
                chip.display = True
            else:
                chip.update("")
                chip.display = False
        lyrics_found = self.query("#delivery-lyrics")
        if lyrics_found:
            chip = lyrics_found.first(StatusChip)
            if lyrics_text:
                chip.update(lyrics_text)
                chip.display = True
            else:
                chip.update("")
                chip.display = False
        attachments_found = self.query("#delivery-attachments")
        if attachments_found:
            chip = attachments_found.first(StatusChip)
            if attachment_text:
                chip.update(attachment_text)
                chip.display = True
            else:
                chip.update("")
                chip.display = False
        details = self.query("#delivery-details-body")
        if details:
            detail_rows: list[tuple[str, str | Text, Any]] = []

            def field(label: str, value: str | Text, style) -> None:
                detail_rows.append((label, value, style))

            engine = getattr(self.controller, "engine", None)
            try:
                downloads = engine.save_dir(
                    self.controller.settings,
                    str(
                        getattr(self.controller.service, "_EXPORT_SOURCE_ID", "")
                        or getattr(self.controller.service, "ID", "")
                    ),
                    title=playback.title,
                )
            except Exception:
                paths = getattr(getattr(engine, "config", None), "paths", None)
                downloads = getattr(paths, "downloads", None)
            output = (
                str(downloads / playback.save_name)
                if downloads is not None
                else playback.save_name
            )
            field(tr("delivery.field.file"), visual_text(output), palette.fg)
            source = playback.manifest_url or tr("delivery.json_generated")
            if tracks is not None:
                manifest = getattr(tracks, "manifest", None)
                request = getattr(manifest, "request", None)
                parsed_source = getattr(request, "source", None)
                if getattr(parsed_source, "json_document", None) is not None:
                    if not playback.manifest_url:
                        source = (
                            tr("delivery.json_merged")
                            if playback.merge_manifests
                            else tr("delivery.json_generated")
                        )
                elif getattr(parsed_source, "reference", None):
                    source = str(parsed_source.reference)
            field(tr("delivery.field.source"), visual_text(str(source)), palette.manifest)

            if tracks is not None:
                field(tr("delivery.field.selected"), tracks.summary(), palette.fg2)
                resolver = getattr(engine, "default_audio_choice", None)
                choice = resolver(playback, self.controller.settings, tracks) if callable(resolver) else None
                if choice is not None and choice.stream is not None and not choice.supported:
                    field(tr("delivery.field.default_audio"), tr("mux_audio.unsupported"), palette.warn)
                elif choice is not None and choice.stream is not None:
                    field(tr("delivery.field.default_audio"), visual_text(choice.label), palette.ok)
                    if choice.fallback:
                        field("", tr(f"mux_audio.{choice.fallback}", language=choice.preference), palette.warn)
                subtitle_resolver = getattr(engine, "default_subtitle_choice", None)
                subtitle_choice = subtitle_resolver(playback, self.controller.settings, tracks) if callable(subtitle_resolver) else None
                if subtitle_choice is not None and subtitle_choice.stream is not None and not subtitle_choice.supported:
                    field(tr("delivery.field.default_subtitle"), tr("mux_subtitle.unsupported"), palette.warn)
                elif subtitle_choice is not None and subtitle_choice.stream is not None:
                    field(tr("delivery.field.default_subtitle"), visual_text(subtitle_choice.label), palette.ok)
                if subtitle_choice is not None and subtitle_choice.fallback:
                    field("", tr(f"mux_subtitle.{subtitle_choice.fallback}", language=subtitle_choice.preference), palette.warn)
                for index, stream in enumerate(tracks.selected, start=1):
                    field(
                        tr("delivery.field.stream", index=index),
                        _styled_track_text(stream, palette),
                        palette.fg,
                    )
                    kids = self.controller.engine.downloader.key_ids([stream])
                    if kids:
                        field("KID", ", ".join(kids), palette.warn)
            for label, value in inspectable_key_rows(playback):
                field(label, value, palette.ok)
            if playback.chapters:
                from ..core.chapters import summary as chapter_summary
                from ..core.chapters import timestamp as chapter_timestamp

                field(tr("delivery.field.chapters"), chapter_summary(playback.chapters), palette.muted)
                if len(playback.chapters) <= 3:
                    for chapter in playback.chapters:
                        label = chapter_timestamp(chapter.start_ms)
                        if chapter.kind:
                            label += f" [{chapter.kind}]"
                        field("", f"{label}  {visual_text(chapter.title)}", palette.fg2)
                else:
                    field(
                        "",
                        tr("chapters.details_hint"),
                        palette.accent,
                    )
            if playback.lyrics is not None:
                timing = tr(
                    f"lyrics.timing.{playback.lyrics.timing}",
                    default=str(playback.lyrics.timing),
                )
                field(
                    tr("lyrics.title"),
                    tr(
                        "lyrics.summary",
                        count=len(playback.lyrics.lines),
                        timing=timing,
                        language=playback.lyrics.language or tr("lyrics.language_unknown"),
                    ),
                    palette.muted,
                )
            col_width = max([12, *(cell_width(lbl) + 2 for lbl, _, _ in detail_rows if lbl)])
            body = Text()
            for lbl, val, sty in detail_rows:
                if body:
                    body.append("\n")
                pad = max(2, col_width - cell_width(lbl)) if lbl else col_width
                body.append(f"{lbl}{' ' * pad}", style=palette.dim)
                if isinstance(val, Text):
                    body.append_text(val)
                else:
                    body.append(val, style=sty)
            details.first(Static).update(body)
        # so a later resize is not left with a name cut for the old width
        self._described = playback
        self._described_tracks = tracks
        self._chapter_playback = playback
        self._sync_delivery_context_visibility()
        if reset_clock:
            self._download_started_at = time.monotonic()
            self._download_finished_at = None
            self._paused_total = 0.0
            self._pause_started_at = None
            self._shown_elapsed = ""
            self._animation_frame = 0
            self._speed_samples.clear()
            self._peak_speed_bps = 0.0
            self._last_speed_bps = None
            self._last_percent = None
            self._last_spinning = False
            self._terminal_finished = False
            self._done_announced = False
        self._render_elapsed()
        self._sync_terminal_progress()
        self.refresh_keys()

    def _on_ask_state_changed(self) -> None:
        self._sync_active_ask_chrome()

    def _sync_active_ask_chrome(self) -> None:
        """Yield stale delivery header, elapsed clock, and progress frame to an active prompt."""
        asking = getattr(self, "_current_ask", None) is not None
        head_row = self.query("#delivery-head-row")
        if head_row:
            head_row.first().display = not asking
        if asking:
            elapsed = self.query("#delivery-elapsed")
            if elapsed:
                elapsed.first().display = False
            self._shown_elapsed = ""
            frame = self.query("#delivery-frame")
            if frame:
                frame.first().display = False
            return
        self._render_elapsed()
        frame = self.query("#delivery-frame")
        if frame and self._frame_rows > 0:
            frame.first().display = True

    def _sync_delivery_context_visibility(self) -> None:
        """An active ask owns the space, including after resize/probe refreshes."""
        asking = self._current_ask is not None
        show_details = self._described is not None
        # Artwork is secondary to active work. A fixed-width preview otherwise
        # leaves only ~25 cells for conversion status in an 80-column terminal.
        audio_playback = self._described or self._chapter_playback
        show_audio = bool(audio_playback and audio_playback.audio_only and self.size.width >= 112)
        if asking:
            # AskHost restores these when the answer is submitted. Remember the
            # latest description, not the visibility from before the refresh.
            self._delivery_details_display = show_details
            self._delivery_audio_side_display = show_audio
        for selector, wanted in (
            ("#delivery-details", show_details),
            ("#delivery-audio-side", show_audio),
        ):
            found = self.query(selector)
            if found:
                found.first().display = wanted and not asking
        self._sync_active_ask_chrome()
        self._refresh_done_actions()

    def _render_done_header(self) -> tuple[list[Any], int, int] | None:
        """Pure visual repaint of the finished delivery headline."""
        found = self.query("#delivery-head")
        if not found:
            return None
        palette = self.app.palette
        queue = getattr(self.controller, "queue_jobs", None)
        jobs = queue() if callable(queue) else list(self.controller.jobs)
        failed = sum(1 for job in jobs if job.state == FAILED)
        stopped = sum(1 for job in jobs if job.state == CANCELLED)

        head = Text()
        if failed:
            head.append(tr("delivery.finished_errors"), style=f"bold {palette.error}")
            head.append("  ·  ", style=palette.dim)
            head.append(tr("delivery.failed_n", failed=failed, total=len(jobs)), style=palette.fg)
        elif stopped:
            # stopping on request is not an error, and must not be dressed as one
            head.append(tr("delivery.stopped"), style=f"bold {palette.warn}")
            head.append("  ·  ", style=palette.dim)
            head.append(tr("delivery.cancelled_n", stopped=stopped, total=len(jobs)), style=palette.fg)
        else:
            head.append(tr("delivery.finished"), style=f"bold {palette.manifest}")
            if len(jobs) > 1:
                head.append("  ·  ", style=palette.dim)
                head.append(tr("delivery.titles_n", count=len(jobs)), style=palette.fg)
        head.append("  ·  ", style=palette.dim)
        head.append(tr("delivery.back_hint"), style=palette.muted)
        found.first(Static).update(head)
        return jobs, failed, stopped

    def mark_done(self) -> None:
        """Everything queued has been dealt with. Say so, and how to leave."""
        if self._download_started_at is not None:
            if self._download_finished_at is None:
                self._download_finished_at = time.monotonic()
            self._render_elapsed()
        self.clear_frame()
        rendered = self._render_done_header()
        if rendered is None:
            return
        jobs, failed, stopped = rendered
        # Keep the last playback's metadata chips clickable while the finished
        # delivery screen is being inspected.
        # the header is no longer about one title, so a resize must leave it alone
        self._described = None
        self._described_tracks = None
        self._sync_terminal_progress(
            finished=True,
            failed_count=failed,
            stopped_count=stopped,
            total_jobs=len(jobs),
        )
        emit_alert = getattr(self.app, "emit_completion_alert", None)
        if callable(emit_alert) and not getattr(self, "_done_announced", False):
            self._done_announced = True
            if failed:
                alert_title = tr("delivery.finished_errors")
                alert_body = tr("delivery.failed_n", failed=failed, total=len(jobs))
            elif stopped:
                alert_title = tr("delivery.stopped")
                alert_body = tr("delivery.cancelled_n", stopped=stopped, total=len(jobs))
            else:
                alert_title = tr("delivery.finished")
                alert_body = (
                    tr("delivery.titles_n", count=len(jobs))
                    if len(jobs) > 1
                    else (jobs[0].name if jobs else tr("delivery.finished"))
                )
            emit_alert(alert_title, alert_body)
        self._refresh_done_actions()
        self.refresh_keys()

    def _primary_output_path(self):
        from ..core.transfer_history import primary_artifact_path

        jobs = (
            self.controller.queue_jobs()
            if callable(getattr(self.controller, "queue_jobs", None))
            else list(getattr(self.controller, "jobs", ()))
        )
        for job in reversed(jobs):
            details = getattr(job, "details", None)
            outputs = getattr(details, "outputs", ()) if details is not None else ()
            if outputs:
                found = primary_artifact_path(outputs)
                if found is not None:
                    return found
        return None

    def _showing_output_actions(self) -> bool:
        return (not self.controller.job_running and self._current_ask is None
                and self._primary_output_path() is not None)

    def action_chapter_shortcut(self) -> None:
        if self._showing_output_actions():
            self.action_copy_output_path()
        else:
            super().action_chapter_shortcut()

    def action_attachment_shortcut(self) -> None:
        if self._showing_output_actions():
            self.action_show_media_info()
        else:
            super().action_attachment_shortcut()

    def _refresh_done_actions(self) -> None:
        rows = self.query("#delivery-done-actions")
        if not rows:
            return
        row = rows.first()
        primary = self._primary_output_path()
        show = (
            primary is not None
            and not getattr(self.controller, "job_running", False)
            and getattr(self, "_current_ask", None) is None
        )
        row.display = show
        if not show:
            return
        folder_lbl = tr("transfers.open_folder", default="Open folder")
        copy_lbl = tr("transfers.copy_path", default="Copy path")
        info_lbl = tr("transfers.media_info", default="Media info")
        for ident, key_ch, text, enabled in (
            ("#delivery-open-folder", "o", folder_lbl, True),
            ("#delivery-copy-path", "c", copy_lbl, True),
            ("#delivery-media-info", "m", info_lbl, bool(primary and primary.is_file())),
        ):
            found = self.query(ident)
            if found:
                chip = found.first(StatusChip)
                chip.display = enabled
                chip.update(f"[$accent]{key_ch}[/] [$fg2]{text}[/]")

    def _typing_in_input(self) -> bool:
        from textual.widgets import Input, TextArea

        return isinstance(self.focused, (Input, TextArea))

    def action_open_output_folder(self) -> None:
        if self._typing_in_input() or getattr(self, "_current_ask", None) is not None:
            return
        primary = self._primary_output_path()
        if primary is None:
            return
        from ..core.transfer_history import open_in_file_manager

        ok, detail = open_in_file_manager(primary)
        if not ok:
            self.app.notify(detail, severity="warning", timeout=3)

    def action_copy_output_path(self) -> None:
        if self._typing_in_input() or getattr(self, "_current_ask", None) is not None:
            return
        primary = self._primary_output_path()
        if primary is None:
            return
        from .clipboard import write_system_clipboard

        wrote = write_system_clipboard(str(primary))
        try:
            self.app.copy_to_clipboard(str(primary))
            wrote = True
        except Exception:
            pass
        if wrote:
            self.app.notify(tr("transfers.path_copied", default="Output path copied."), timeout=2)

    def action_show_media_info(self) -> None:
        if self._typing_in_input() or getattr(self, "_current_ask", None) is not None:
            return
        primary = self._primary_output_path()
        if primary is None or not primary.is_file():
            return
        from .transfers_screen import MediaInfoModal

        self.app.push_screen(MediaInfoModal(primary))

    def action_cycle_speed_limit(self) -> None:
        if self._typing_in_input() or not getattr(self.controller, "job_running", False):
            return
        downloader = getattr(getattr(self.controller, "engine", None), "downloader", None)
        setter = getattr(downloader, "set_live_speed_limit", None)
        if not callable(setter):
            return
        steps: tuple[int | None, ...] = (
            None,
            20 * 1024 * 1024,
            10 * 1024 * 1024,
            5 * 1024 * 1024,
            2 * 1024 * 1024,
        )
        current = getattr(downloader, "live_speed_limit_bps", None)
        try:
            idx = steps.index(current)
            nxt = steps[(idx + 1) % len(steps)]
        except ValueError:
            nxt = steps[1]
        setter(nxt)
        label = (
            tr("delivery.limit_unlimited", default="Speed limit: Unlimited")
            if nxt is None
            else tr("delivery.limit_set", speed=format_speed(nxt), default=f"Speed limit: {format_speed(nxt)}")
        )
        self.app.notify(label, timeout=2)
        self.refresh_keys()

    def action_pick_track_preset(self) -> None:
        if self._typing_in_input():
            return
        from .preset_modal import TrackPresetModal

        def applied(preset) -> None:
            if preset is None:
                return
            self.app.notify(
                tr("presets.applied", name=preset.name, default=f"Applied track preset: {preset.name}"),
                timeout=2,
            )

        self.app.push_screen(TrackPresetModal(self.controller.settings), applied)

    def _effective_frame_width(self) -> int:
        left = self.query("#delivery-main-left")
        if left and left.first().content_size.width > 0:
            return left.first().content_size.width + 6
        audio_side = self.query("#delivery-audio-side")
        if audio_side and audio_side.first().display:
            side_w = audio_side.first().size.width or 38
            return max(40, self.size.width - side_w)
        return self.size.width

    def _on_host_resize(self) -> None:
        """Re-shorten the name for the width the window now has."""
        # Repaint the latest picture at the new width even if a transfer happens
        # to be stalled between segment callbacks.
        self._shown_frame_version = -1
        if self._described is not None:
            self.describe(
                self._described,
                self._described_tracks,
                reset_clock=False,
                refresh_audio=False,
            )
        else:
            self._sync_delivery_context_visibility()
        self.controller.update_frame_columns(self._effective_frame_width())

    # -------------------------------------------------------------- navigation
    def back_without_ask(self) -> bool:
        """Finish live capture or cancel VOD, then return to the parent page.

        Back is navigation, not a two-stage stop/confirm control.  A running
        VOD job is asked to stop before this screen is popped; the controller
        keeps the worker and service flow alive long enough to finish cleanup and
        route the next ask to the page underneath.
        """
        stop_recording = getattr(self.controller, "request_recording_back", None)
        if callable(stop_recording) and stop_recording():
            return True
        if (
            self.controller.job_running
            or getattr(self.controller, "title_delay_active", False)
            or getattr(self.controller, "batch_paused", False)
        ):
            if self.controller.request_cancel():
                self.notify(tr("delivery.notify.stopping"), timeout=4)
            else:
                self.notify(tr("delivery.notify.already_stopping"), timeout=3)
        return False  # let the app pop us onto the previous page


__all__ = ["DownloadScreen"]
