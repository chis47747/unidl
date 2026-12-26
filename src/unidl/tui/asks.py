"""Widgets that render one :class:`~unidl.core.flow.Ask`.

Each widget posts :class:`AskWidget.Answered` exactly once. Mouse and keyboard
both work because the underlying Textual widgets support both; the custom bit is
making ``enter`` take the highlight when nothing is ticked, or confirm the batch
when something is, rather than toggling the row like Textual normally does.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any

from rich.text import Text
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import DataTable, Label, OptionList, SelectionList, Static
from textual.widgets.option_list import Option
from textual.widgets.selection_list import Selection

from ..core import ranges
from ..core.flow import Ask, Await, Confirm, Form, Panel, Pick, TableAsk, TextAsk
from ..core.i18n import tr
from .audio import AudioPreviewWidget
from .bidi import visual_markup, visual_text
from .chrome import StatusChip
from .filterbox import FILTER_MIN, FilterBox, as_number, matches, wanted
from .input import ClipboardInput as Input
from .qr import QrWidget
from .scroll_tail import ScrollTail

BACK = object()
"""Sentinel answer meaning "the user went back"."""

#: How much of a value fits on one row inside a manual card. A longer one is
#: wrapped instead of sized to its content, because a card is a fixed width and
#: content wider than it is gets clipped - and half a command line is worse than
#: none. Measured against the *narrow* card: it is 78 columns with a `max-width`
#: of 96%, so at an 80-column terminal it is 72 and only 62 characters fit. Sized
#: for the wide card, values of 63 to 68 lost their ends on a narrow one.
VALUE_FIT = 62


class _ConfirmingSelectionList(SelectionList[int]):
    """SelectionList where space toggles and enter submits to its owner.

    The type parameter is bound here rather than at the call site: subscripting
    a non-generic subclass raises at compose time.
    """

    BINDINGS = [
        Binding("enter", "confirm", "Confirm", show=False),
        Binding("a", "toggle_all", "Toggle all", show=False),
        Binding("n", "clear_all", "Clear", show=False),
        Binding("i", "invert_selection", "Invert", show=False),
        Binding("left_square_bracket", "jump_group(-1)", "Previous track group", show=False),
        Binding("right_square_bracket", "jump_group(1)", "Next track group", show=False),
    ]

    class Confirmed(Message):
        pass

    class JumpGroup(Message):
        def __init__(self, delta: int) -> None:
            super().__init__()
            self.delta = delta

    def action_confirm(self) -> None:
        self.post_message(self.Confirmed())

    def action_jump_group(self, delta: int) -> None:
        self.post_message(self.JumpGroup(delta))

    def action_toggle_all(self) -> None:
        selections = [self.get_option_at_index(index) for index in range(self.option_count)]
        enabled = [item for item in selections if not item.disabled]
        if len(self.selected) == len(enabled):
            self.deselect_all()
        elif len(enabled) == len(selections):
            self.select_all()
        else:
            for item in enabled:
                self.select(item.value)

    def action_clear_all(self) -> None:
        self.deselect_all()

    def action_invert_selection(self) -> None:
        selected = set(self.selected)
        for index in range(self.option_count):
            item = self.get_option_at_index(index)
            if item.disabled:
                continue
            if item.value in selected:
                self.deselect(item.value)
            else:
                self.select(item.value)


class AskWidget(Vertical):
    """Base for ask renderers."""

    class Answered(Message):
        def __init__(self, value: Any) -> None:
            super().__init__()
            self.value = value

    def __init__(self, ask: Ask) -> None:
        super().__init__()
        self.ask = ask
        self._answered = False

    def answer(self, value: Any) -> None:
        if self._answered:
            return
        self._answered = True
        self.post_message(self.Answered(value))

    def go_back(self) -> None:
        self.answer(BACK)

    def focus_first(self) -> None:
        for child in self.walk_children():
            if getattr(child, "can_focus", False):
                child.focus()
                return

    # subclasses provide the header rows
    def _header(self):
        chapters = tuple(getattr(self.ask, "chapters", ()) or ())
        lyrics = getattr(self.ask, "lyrics", None)
        attachments = tuple(getattr(self.ask, "attachments", ()) or ())
        if self.ask.title:
            if chapters or lyrics is not None or attachments:
                from ..core.attachments import count_label as attachment_count_label
                from ..core.chapters import count_label

                with Horizontal(classes="ask-title-row"):
                    yield Label(visual_markup(self.ask.title), classes="ask-title")
                    if chapters:
                        chip = StatusChip(
                            "show_chapters", id="ask-chapters", classes="chapter-chip"
                        )
                        chip.update(count_label(chapters))
                        yield chip
                    if lyrics is not None:
                        lyric_chip = StatusChip(
                            "show_lyrics", id="ask-lyrics", classes="chapter-chip"
                        )
                        lyric_chip.update(tr("lyrics.lines_n", count=len(lyrics.lines)))
                        yield lyric_chip
                    if attachments:
                        attachment_chip = StatusChip(
                            "show_attachments", id="ask-attachments", classes="chapter-chip"
                        )
                        attachment_chip.update(attachment_count_label(attachments))
                        yield attachment_chip
            else:
                yield Label(visual_markup(self.ask.title), classes="ask-title")
        hint = getattr(self.ask, "hint", "")
        if hint:
            yield Label(f"[$dim]{visual_markup(hint)}[/]", classes="ask-hint")


def _highlight_choice_label(label: str, highlights: tuple[tuple[str, str], ...]) -> str:
    """Add palette markup to non-overlapping pieces of an escaped label."""
    candidates = [
        (visual_markup(term), str(role).strip())
        for term, role in highlights
        if str(term).strip() and str(role).strip()
    ]
    candidates.sort(key=lambda item: len(item[0]), reverse=True)
    if not candidates:
        return label
    pattern = re.compile(
        "|".join(
            (
                f"(?P<t{index}>"
                f"(?<![A-Za-z0-9_-]){re.escape(term)}"
                f"(?![A-Za-z0-9_-]))"
            )
            for index, (term, _role) in enumerate(candidates)
        ),
        re.IGNORECASE,
    )

    def replace(match: re.Match[str]) -> str:
        index = int(match.lastgroup[1:]) if match.lastgroup else 0
        return f"[${candidates[index][1]}]{match.group(0)}[/]"

    return pattern.sub(replace, label)


_TRACK_SPEC_HIGHLIGHTS: tuple[tuple[str, str], ...] = (
    ("Dolby Vision", "accent"),
    ("HDR10+", "accent"),
    ("HDR Vivid", "accent"),
    ("HDR10", "accent"),
    ("HLG", "accent"),
    ("DV", "accent"),
    ("Atmos", "ok"),
    ("FLAC", "ok"),
    ("ALAC", "ok"),
    ("DD+", "ok"),
    ("Forced", "warn"),
    ("SDH", "warn"),
)


def render_choice(choice, number: int | None = None, *, single_line: bool = False) -> str:
    """Markup for one choice row.

    Numbered to match the main screen, so "type the number" works the same way
    everywhere. Module level rather than a method: a ``_render`` on a Widget
    subclass would shadow Textual's own ``Widget._render``.

    ``single_line`` folds the detail onto the same row. ``SelectionList`` clips
    each option to one line, so a second line there is not wrapped, it is thrown
    away.
    """
    prefix = f"[$gutter]{number:>3}[/]  " if number is not None else ""
    rendered_label = visual_markup(choice.label)
    if choice.style:
        rendered_label = f"[${choice.style}]{rendered_label}[/]"
    else:
        highlights = tuple(choice.highlights or ())
        if getattr(choice.value, "media_type", ""):
            existing_terms = {term.casefold() for term, _role in highlights}
            extra_hl = tuple(
                (term, role)
                for term, role in _TRACK_SPEC_HIGHLIGHTS
                if term.casefold() not in existing_terms
            )
            highlights = highlights + extra_hl
        if highlights:
            rendered_label = _highlight_choice_label(rendered_label, highlights)
    label = f"{prefix}{rendered_label}"
    if choice.tags:
        tags = " ".join(visual_markup(tag) for tag in choice.tags)
        label = f"{label}  [$dim]{tags}[/]"
    if choice.detail:
        joiner = "  [$gutter]·[/]  " if single_line else "\n     "
        label = f"{label}{joiner}[$dim]{visual_markup(choice.detail)}[/]"
    return label


class _NumberJump:
    """Shared behaviour: typing digits moves the cursor to that entry."""

    def _typed_number(self, digit: str) -> int | None:
        """The number being typed, treating a pause as the end of the last one."""
        now = time.monotonic()
        if now - getattr(self, "_typed_at", 0.0) > 1.0:
            self._typed = ""
        self._typed = (getattr(self, "_typed", "") + digit)[-3:]
        self._typed_at = now
        try:
            return int(self._typed)
        except ValueError:
            return None


class _Filterable(AskWidget):
    """An ask whose list is long enough to be worth narrowing.

    Option ids stay the *original* index, so a filtered list still answers with
    the right choice and a typed number still means what it says. The visible
    subset is tracked separately.
    """

    #: bound here rather than on each subclass: with the filter focused these
    #: keys have to be forwarded to the list, which does not have focus
    BINDINGS = [
        Binding("up", "cursor(-1)", "Up", show=False),
        Binding("down", "cursor(1)", "Down", show=False),
        Binding("pageup", "cursor(-10)", "Page up", show=False),
        Binding("pagedown", "cursor(10)", "Page down", show=False),
    ]

    def __init__(self, ask: Ask) -> None:
        super().__init__(ask)
        self._visible: list[int] = list(range(len(ask.choices)))
        self._filtered = False

    # the concrete list widget, which differs between single and multi select
    def _list(self) -> OptionList:
        raise NotImplementedError

    @property
    def filterable(self) -> bool:
        return len(self.ask.choices) >= FILTER_MIN

    def _filter_hint(self) -> str:
        return tr("ask.filter.entries", count=len(self.ask.choices))

    def compose_filter(self):
        if self.filterable:
            yield FilterBox(hint=self._filter_hint())

    def apply_filter(self, needle: str) -> None:
        raise NotImplementedError

    # ------------------------------------------------------------------ events
    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        number = as_number(event.value)
        if number is not None:
            # a number addresses an entry; it does not describe one
            self.apply_filter("")
            self.highlight_original(number - 1)
            return
        self.apply_filter(event.value)

    def highlight_original(self, original: int) -> None:
        if original in self._visible:
            self._list().highlighted = self._visible.index(original)

    def action_cursor(self, delta: int) -> None:
        """Move the list while the filter field has the focus, skipping disabled rows."""
        widget = self._list()
        count = widget.option_count
        if not count:
            return
        enabled = [i for i in range(count) if not widget.get_option_at_index(i).disabled]
        if not enabled:
            return
        current = widget.highlighted
        if current is None:
            widget.highlighted = enabled[0] if delta > 0 else enabled[-1]
            return
        target = max(0, min(count - 1, current + delta))
        if not widget.get_option_at_index(target).disabled:
            widget.highlighted = target
            return
        step = 1 if delta > 0 else -1
        scan = target
        while 0 <= scan < count:
            if not widget.get_option_at_index(scan).disabled:
                widget.highlighted = scan
                return
            scan += step
        # Fall back to the nearest enabled option in the opposite direction.
        scan = target - step
        while 0 <= scan < count:
            if not widget.get_option_at_index(scan).disabled:
                widget.highlighted = scan
                return
            scan -= step

    def _focus_default(self) -> None:
        """The filter when there is one, the list otherwise."""
        found = self.query(FilterBox)
        target = found.first() if found else None
        if target is None:
            lists = self.query(OptionList)
            target = lists.first() if lists else None
        if target is not None:
            target.focus()

    def focus_first(self) -> None:
        # AskHost calls this straight after mounting, before compose has
        # necessarily run; on_mount calls it again once children exist
        self._focus_default()


class PickWidget(_Filterable, _NumberJump):
    """Single choice."""

    BINDINGS = [Binding(str(digit), f"digit('{digit}')", show=False) for digit in range(10)]

    def compose(self):
        yield from self._header()
        preview = getattr(self.ask, "preview", None)
        if preview is not None:
            from textual.containers import Horizontal, Vertical

            with Horizontal(classes="audio-track-picker"):
                yield AudioPreviewWidget(preview, classes="audio-track-preview")
                with Vertical(classes="audio-track-controls"):
                    yield ScrollTail(OptionList(*self._options(self._visible)))
                    yield from self.compose_filter()
            return
        yield ScrollTail(OptionList(*self._options(self._visible)))
        yield from self.compose_filter()

    def _options(self, indexes: list[int]) -> list[Option]:
        return [
            Option(
                render_choice(self.ask.choices[index], index + 1),
                id=str(index),
                disabled=self.ask.choices[index].disabled,
            )
            for index in indexes
        ]

    def _list(self) -> OptionList:
        return self.query_one(OptionList)

    def on_mount(self) -> None:
        option_list = self._list()
        if self.ask.choices:
            option_list.highlighted = max(0, min(self.ask.cursor, len(self.ask.choices) - 1))
        self._focus_default()

    def apply_filter(self, needle: str) -> None:
        keep = [
            index
            for index, choice in enumerate(self.ask.choices)
            if matches(needle, choice.label, choice.detail, *choice.tags)
        ]
        if keep == self._visible:
            return
        self._visible = keep
        widget = self._list()
        widget.clear_options()
        if keep:
            widget.add_options(self._options(keep))
            widget.highlighted = 0
        self._filtered = bool(wanted(needle))

    def action_digit(self, digit: str) -> None:
        """Digits reach here only when the list itself has the focus.

        Resolved against the *original* index, like everywhere else in the app: the
        number printed on a row is the choice's address, not its position. Treating
        it as a position meant that with a filter on, typing 2 highlighted the
        second visible row - whose printed number was something else entirely, and
        there was no row numbered 2 on screen at all.
        """
        wanted = self._typed_number(digit)
        if wanted is not None and 1 <= wanted <= len(self.ask.choices):
            self.highlight_original(wanted - 1)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter in the filter takes whatever is highlighted."""
        event.stop()
        number = as_number(event.value)
        if number is not None and not (1 <= number <= len(self.ask.choices)):
            return
        widget = self._list()
        index = widget.highlighted
        if index is None or index >= len(self._visible):
            return
        original = self._visible[index]
        if not self.ask.choices[original].disabled:
            self.answer(self.ask.choices[original].value)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        index = int(event.option.id or 0)
        self.answer(self.ask.choices[index].value)


class MultiPickWidget(_Filterable, _NumberJump):
    """Multi choice with checkboxes.

    What is ticked is remembered here, not read off the widget, because filtering
    rebuilds the list. Narrowing the view must not silently un-tick the episodes
    that scrolled out of it.
    """

    BINDINGS = [Binding(str(digit), f"digit('{digit}')", show=False) for digit in range(10)]

    def action_digit(self, digit: str) -> None:
        """Jump to a numbered row when the selection list has focus."""
        target = self._typed_number(digit)
        if target is not None and 1 <= target <= len(self.ask.choices):
            self.highlight_original(target - 1)

    def __init__(self, ask: Ask) -> None:
        super().__init__(ask)
        self._chosen: set[int] = {
            index for index in ask.preselected
            if 0 <= index < len(ask.choices) and not ask.choices[index].disabled
        }
        #: rows a half-typed expression would select, or None when the field holds
        #: an ordinary filter. Kept rather than applied on every keystroke, because
        #: "S01" on the way to "S01E05" is a different set and ticking both in turn
        #: leaves the union behind.
        self._pending: set[int] | None = None

    def compose(self):
        yield from self._header()
        preview = getattr(self.ask, "preview", None)
        if preview is not None:
            # Audio-only delivery gets a deliberate two-column card: the artwork
            # and ID3 facts stay visible while the right column is navigated.  The
            # ordinary track picker has no preview and keeps its existing layout.
            from textual.containers import Horizontal, Vertical

            with Horizontal(classes="audio-track-picker"):
                yield AudioPreviewWidget(preview, classes="audio-track-preview")
                with Vertical(classes="audio-track-controls"):
                    yield Label("", id="multi-hint", classes="ask-hint")
                    yield ScrollTail(
                        _ConfirmingSelectionList(*self._selections(self._visible))
                    )
                    yield from self.compose_filter()
            return
        yield Label("", id="multi-hint", classes="ask-hint")
        yield ScrollTail(_ConfirmingSelectionList(*self._selections(self._visible)))
        yield from self.compose_filter()

    def _selections(self, indexes: list[int]) -> list[Selection[int]]:
        return [
            Selection(
                render_choice(self.ask.choices[index], index + 1, single_line=True),
                index,
                index in self._chosen,
                disabled=self.ask.choices[index].disabled,
            )
            for index in indexes
        ]

    def _list(self) -> OptionList:
        return self.query_one(_ConfirmingSelectionList)

    def _filter_hint(self) -> str:
        return tr("filter.hint.multi", count=len(self.ask.choices))

    # ------------------------------------------------------------- expressions
    def _entries(self) -> list[ranges.Entry]:
        """Every row, with whatever season and episode it says it is."""
        return [
            ranges.read_entry(index + 1, choice.label, choice.detail)
            for index, choice in enumerate(self.ask.choices)
        ]

    def _expression_rows(self, text: str) -> set[int] | None:
        """The rows ``text`` asks for, or None when it is not an expression."""
        if not ranges.is_expression(text):
            return None
        selection = ranges.parse(text)
        return None if selection is None else selection.rows(self._entries())

    def _focus_default(self) -> None:
        """The list, not the filter.

        Opposite of a single-select on purpose. Here the keyboard's main job is
        ticking, and space has to mean toggle; in a focused text field it would
        mean "type a space", which a multi-word filter legitimately needs. So the
        list keeps the focus and tab reaches the filter.
        """
        lists = self.query(_ConfirmingSelectionList)
        if lists:
            lists.first().focus()

    def on_mount(self) -> None:
        widget = self._list()
        if self.ask.choices:
            widget.highlighted = max(0, min(self.ask.cursor, len(self.ask.choices) - 1))
        self._render_hint()
        self._focus_default()

    def _render_hint(self) -> None:
        picked = len(self._chosen)
        total = len(self.ask.choices)
        if self._pending is not None:
            # An expression is being typed. It says what it would select and how to
            # take it, rather than the keys for ticking rows one at a time - the
            # point of writing a set down is not having to.
            wanted = len(self._pending)
            counted = (
                f"[$accent]{tr('ask.multi.would', wanted=wanted, total=total)}[/]"
                if wanted
                else f"[$warn]{tr('ask.multi.nothing')}[/]"
            )
            self.query_one("#multi-hint", Label).update(
                f"[$dim]{tr('ask.multi.pending')}[/]   {counted}"
            )
            return
        enter = tr("ask.multi.enter_open") if not picked else tr("ask.multi.enter_confirm")
        keys = tr("ask.multi.keys", enter=enter) + tr("ask.multi.invert_hint")
        if self.filterable:
            keys += tr("ask.multi.tab_filter")
        if self._is_track_pick():
            summary_parts = self._track_summary_parts()
            counted_text = (
                tr("ask.multi.track_selected", summary=summary_parts, total=total)
                if summary_parts
                else tr("ask.multi.track_none", total=total)
            )
            counted = f"[$accent]{visual_markup(counted_text)}[/]"
        else:
            counted = f"[$accent]{tr('ask.multi.selected', picked=picked, total=total)}[/]"
            if picked:
                chosen = sorted(index for index in self._chosen if 0 <= index < total)
                spans = self._format_spans(chosen)
                if spans:
                    counted += f"  [$muted]{spans}[/]"
        if self._filtered and (self._chosen - set(self._visible)):
            counted += f"[$dim]{tr('ask.multi.hidden')}[/]"
        self.query_one("#multi-hint", Label).update(f"[$dim]{keys}[/]   {counted}")

    def _is_track_pick(self) -> bool:
        return any(getattr(choice.value, "media_type", "") for choice in self.ask.choices)

    def _track_summary_parts(self) -> str:
        chosen = sorted(index for index in self._chosen if 0 <= index < len(self.ask.choices))
        if not chosen:
            return ""
        values = [self.ask.choices[index].value for index in chosen]
        videos: list[object] = []
        audios: list[object] = []
        subs: list[object] = []
        others = 0
        for item in values:
            kind = str(getattr(item, "media_type", "") or "").lower()
            if kind == "video":
                videos.append(item)
            elif kind == "audio":
                audios.append(item)
            elif kind in {"subtitle", "subtitles", "text"}:
                subs.append(item)
            else:
                others += 1
        parts: list[str] = []
        if videos:
            res = next(
                (
                    str(getattr(v, "resolution", "") or "").rsplit("x", 1)[-1]
                    for v in videos
                    if getattr(v, "resolution", None)
                ),
                "",
            )
            suffix = f" ({res}p)" if res.isdigit() else ""
            parts.append(f"{tr('ask.multi.summary_video', count=len(videos))}{suffix}")
        if audios:
            langs = list(dict.fromkeys(str(getattr(a, "language", "") or "") for a in audios if getattr(a, "language", None)))
            suffix = f" ({', '.join(langs[:4])}{'…' if len(langs) > 4 else ''})" if langs else ""
            parts.append(f"{tr('ask.multi.summary_audio', count=len(audios))}{suffix}")
        if subs:
            langs = list(dict.fromkeys(str(getattr(s, "language", "") or "") for s in subs if getattr(s, "language", None)))
            suffix = f" ({', '.join(langs[:4])}{'…' if len(langs) > 4 else ''})" if langs else ""
            parts.append(f"{tr('ask.multi.summary_sub', count=len(subs))}{suffix}")
        if others:
            parts.append(tr("ask.multi.summary_other", count=others))
        est = self._estimated_selected_bytes(values)
        if est > 0:
            from ..core.transfer_history import format_size_bytes

            est_str = format_size_bytes(est)
            if est_str:
                parts.append(f"≈ {est_str}")
        return " · ".join(parts)

    @staticmethod
    def _estimated_selected_bytes(values: list[object]) -> int:
        total = 0.0
        for item in values:
            explicit = getattr(item, "size_bytes", None)
            if explicit and int(explicit) > 0:
                total += float(explicit)
                continue
            bw = getattr(item, "bandwidth", None)
            if not bw or float(bw) <= 0:
                continue
            dur = getattr(item, "duration", None)
            if not dur or float(dur) <= 0:
                segs = getattr(item, "segments", None) or ()
                if segs and len(segs) <= 5000:
                    dur = sum(float(getattr(seg, "duration", 0) or 0) for seg in segs)
            if dur and float(dur) > 0:
                total += (float(bw) / 8.0) * float(dur)
        return int(total)

    def on__confirming_selection_list_jump_group(self, event: _ConfirmingSelectionList.JumpGroup) -> None:
        event.stop()
        if not self._is_track_pick() or not self._visible:
            return
        starts: list[int] = []
        seen_groups: set[str] = set()
        for vis_idx, orig_idx in enumerate(self._visible):
            kind = str(getattr(self.ask.choices[orig_idx].value, "media_type", "") or "").lower()
            norm = "subtitle" if kind in {"subtitle", "subtitles", "text"} else (kind or "other")
            if norm not in seen_groups:
                seen_groups.add(norm)
                starts.append(vis_idx)
        if len(starts) <= 1:
            return
        widget = self._list()
        cur = widget.highlighted if widget.highlighted is not None else 0
        cur_group = 0
        for g_idx, start_pos in enumerate(starts):
            if cur >= start_pos:
                cur_group = g_idx
        target_group = (cur_group + event.delta) % len(starts)
        widget.highlighted = starts[target_group]
        widget.scroll_to_highlight()

    @staticmethod
    def _format_spans(indexes: list[int]) -> str:
        """Compress 0-based row indexes into concise 1-based spans (e.g. #1–5, #8)."""
        if not indexes:
            return ""
        spans: list[str] = []
        start = prev = indexes[0] + 1
        for raw in indexes[1:]:
            num = raw + 1
            if num == prev + 1:
                prev = num
            else:
                spans.append(f"#{start}" if start == prev else f"#{start}–{prev}")
                start = prev = num
        spans.append(f"#{start}" if start == prev else f"#{start}–{prev}")
        if len(spans) > 6:
            return ", ".join(spans[:5]) + f" … (+{len(spans) - 5})"
        return ", ".join(spans)

    # ------------------------------------------------------------------ filter
    def apply_filter(self, needle: str) -> None:
        rows = self._expression_rows(needle)
        if rows is not None:
            # A set is not a filter: it states what you want, so the list stays as
            # it is and the hint says what would be taken. Narrowing here was the
            # first thing I tried and it read as "S01 hides season two".
            self._pending = {row - 1 for row in rows if not self.ask.choices[row - 1].disabled}
            self._render_hint()
            return
        if self._pending is not None:
            self._pending = None
            self._render_hint()
        keep = [
            index
            for index, choice in enumerate(self.ask.choices)
            if matches(needle, choice.label, choice.detail, *choice.tags)
        ]
        if keep == self._visible:
            return
        self._visible = keep
        self._filtered = bool(wanted(needle))
        widget = self._list()
        # No guard around the rebuild. There was a `_syncing` flag here, but the
        # events this raises are posted, not dispatched, so by the time the
        # handler ran the flag was always back to False - and it did not need to
        # be true, because the rebuild leaves the widget in a state that already
        # agrees with `_chosen`, which makes the fold below a no-op.
        widget.clear_options()
        if keep:
            widget.add_options(self._selections(keep))
            widget.highlighted = 0
        self._render_hint()

    def on_selection_list_selected_changed(self, event) -> None:
        """Fold the visible widget's state back into what we remember.

        Only the visible entries are taken from the widget; the hidden ones keep
        whatever they were. That makes `a` and `n` mean "all/none of what I can
        see", which is what they look like they mean.
        """
        event.stop()
        shown = set(self._visible)
        selected = {int(value) for value in self._list().selected if not self.ask.choices[int(value)].disabled}
        self._chosen = (self._chosen - shown) | selected
        self._render_hint()

    # ----------------------------------------------------------------- confirm
    def on__confirming_selection_list_confirmed(self, event: _ConfirmingSelectionList.Confirmed) -> None:
        event.stop()
        self._confirm()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter in the filter hands over to the list; it does not confirm.

        Confirming from the filter would mean typing a filter and pressing Enter
        starts the download with whatever happened to be ticked. So the first
        Enter moves to the list, and the second one confirms.

        A set expression is the exception: it already says what it wants, so Enter
        takes it. The list is left showing the ticks rather than confirming them,
        because a mistyped span should be visible before it downloads twenty files.
        """
        event.stop()
        if self._pending is not None:
            self._take_pending()
            return
        self._list().focus()

    def _take_pending(self) -> None:
        """Tick exactly what the expression asked for and hand over to the list."""
        wanted_rows = self._pending or set()
        if not wanted_rows:
            # Never wipe existing selections when a mistyped range matches nothing.
            self.notify(tr("ask.multi.nothing"), severity="warning", timeout=4)
            return
        self._pending = None
        self._chosen = {index for index in wanted_rows if 0 <= index < len(self.ask.choices)}
        found = self.query(FilterBox)
        if found:
            # clear without re-entering apply_filter through the changed event
            with found.first().prevent(Input.Changed):
                found.first().value = ""
        self._visible = list(range(len(self.ask.choices)))
        self._filtered = False
        widget = self._list()
        widget.clear_options()
        widget.add_options(self._selections(self._visible))
        first = min(wanted_rows, default=None)
        widget.highlighted = first if first is not None else 0
        self._render_hint()
        widget.focus()

    def _confirm(self) -> None:
        chosen = sorted(index for index in self._chosen if 0 <= index < len(self.ask.choices))
        if not chosen:
            # Episode lists are multi-select so batches remain possible, but the
            # rest of the browsing path is highlight + Enter. Treat Enter with
            # nothing ticked as the same single-item action instead of answering
            # with [], which silently ended the flow and returned to the service
            # home. Once anything is ticked, Enter keeps its batch-confirm meaning.
            highlighted = self._list().highlighted
            if highlighted is None or not (0 <= highlighted < len(self._visible)):
                return
            original = self._visible[highlighted]
            if not (0 <= original < len(self.ask.choices)):
                return
            if self.ask.choices[original].disabled:
                return
            chosen = [original]
        self.answer([self.ask.choices[index].value for index in chosen])


class AwaitValue(Static):
    """One thing the user has to go and act on.

    Its own row, bold, in a colour nothing else on the screen uses, because this
    is the whole reason the panel is up. Clicking it copies it: a value you can
    read but not lift out of the terminal is only half shown.
    """

    def __init__(self, label: str, value: str, number: int) -> None:
        link = value.startswith(("http://", "https://"))
        classes = ["await-value"]
        if link:
            classes.append("await-link")
        if len(value) > VALUE_FIT:
            classes.append("await-wrap")
        # visual_markup, not visual_text: this is a markup-bearing widget, and the
        # value is a save name, a URL or a whole command line. A file name like
        # "Barbarella.[Uncut]" lost the bracketed part - on the one row the CSS
        # comment calls "the thing that has to be read exactly" - and a value
        # containing "[/]" took the app down with a MarkupError.
        super().__init__(visual_markup(value), classes=" ".join(classes))
        self.field_label = label
        self.field_value = value
        self.number = number
        self.is_link = link

    def on_click(self, event) -> None:
        event.stop()
        # the screen owns the clipboard and the notification; asked for by name so
        # this widget still renders on a host that does not offer copying
        copy = getattr(self.screen, "copy_await_value", None)
        if callable(copy):
            copy(self.number)


class ManualStep:
    """Shared by the asks that show something to go and do elsewhere.

    Both halves of a manual step draw the same rows - a numbered label, the value
    on its own line, prose between them - and both have to let those values be
    lifted off the screen. What differs is only how the step ends: confirmed on
    another device, or pasted back into a field here.
    """

    def manual_rows(self):
        """The label/value rows and the prose, in the order the service gave them."""
        number = 0
        for item in self.ask.lines:
            if isinstance(item, tuple) and len(item) == 2:
                number += 1
                label, value = str(item[0]), str(item[1])
                yield Label(
                    f"[$dim]{number}[/] [$muted]{visual_markup(label)}[/]",
                    classes="await-label",
                )
                yield AwaitValue(label, value, number)
            else:
                yield Static(visual_markup(item), classes="await-line")

    def copy_keys(self) -> list[str]:
        """How to lift each value off, in the words of whoever named it."""
        parts: list[str] = []
        for number, (label, value) in enumerate(self.ask.actions, 1):
            what = (
                tr("ask.link")
                if value.startswith(("http://", "https://"))
                else label.strip().rstrip(":").lower()
            )
            parts.append(tr("ask.copy_what", number=number, what=what))
        return parts

    def value_at(self, number: int) -> tuple[str, str] | None:
        """The ``number``-th ``(label, value)`` pair, 1-based."""
        actions = self.ask.actions
        if 1 <= number <= len(actions):
            return actions[number - 1]
        return None

    def link(self) -> str | None:
        """The first value that is a URL, if any."""
        for _, value in self.ask.actions:
            if value.startswith(("http://", "https://")):
                return value
        qr = getattr(self.ask, "qr", None)
        if qr is not None and qr.open_url:
            return qr.open_url
        cb = getattr(self.ask, "browser_callback", None)
        if cb is not None and getattr(cb, "authorize_url", ""):
            url = str(cb.authorize_url)
            if url.startswith(("http://", "https://")):
                return url
        return None

    def copyable(self) -> str:
        """What to copy when nothing is addressed by number.

        A panel built out of prose has no pairs to copy, so the whole thing is the
        answer rather than nothing at all.
        """
        actions = self.ask.actions
        if actions:
            return "\n".join(value for _, value in actions)
        return "\n".join(self.ask.as_text())


class TextWidget(ManualStep, AskWidget):
    """One field to type into, and whatever has to be done before there is
    anything to type in it.

    The field is given a visible placeholder and an accent bar down its left
    edge: an empty input with no border is indistinguishable from empty space,
    which is how you end up staring at a prompt wondering where to type.

    When the ask carries manual rows - the page to open and sign in on, whose
    address is then pasted here - they are drawn above the field the same way the
    waiting panel draws them, and the whole thing moves to the middle of the
    screen. A sign-in that starts in a browser used to put its link in the log and
    leave an unlabelled field behind, which is a puzzle, not a prompt.
    """

    #: used when the ask does not supply one of its own
    DEFAULT_PLACEHOLDER = ""

    #: ``ctrl+o`` rather than ``o``: the field has the focus here, so a plain
    #: letter is something the user is typing. Bound on the widget because the
    #: focused Input is inside it, and bindings resolve upwards from the focus.
    BINDINGS = [Binding("ctrl+o", "open_link", "Open link", show=False)]

    def __init__(self, ask: Ask) -> None:
        super().__init__(ask)
        self._cb_stop = threading.Event()
        self._cb_thread: threading.Thread | None = None
        self._cb_watcher: Any = None
        if self.manual:
            # the same card as the waiting panel: this is the same step, and the
            # only difference is that its answer arrives here
            self.add_class("manual-card")

    @property
    def manual(self) -> bool:
        return bool(
            self.ask.lines
            or self.ask.qr
            or getattr(self.ask, "browser_callback", None) is not None
        )

    def compose(self):
        cb_spec = getattr(self.ask, "browser_callback", None)
        if self.manual:
            if self.ask.title:
                yield Label(visual_markup(self.ask.title), classes="await-title")
            if self.ask.qr is not None:
                yield QrWidget(self.ask.qr)
            yield from self.manual_rows()
            if cb_spec is not None:
                yield Label(
                    f"[$accent]●[/] [$dim]{visual_markup(tr('ask.callback.watching', default='Waiting for browser callback (auto-login) — or paste the final URL below'))}[/]",
                    id="callback-watch-status",
                    classes="await-keys",
                )
            # no digit keys here: the field has the focus, so a digit is a digit
            keys = [tr("ask.copy_value")] if self.ask.actions else []
            if self.link() is not None:
                keys.append(tr("ask.open_link"))
            rows = [" · ".join(keys), tr("ask.paste_below")]
            for index, row in enumerate([row for row in rows if row]):
                yield Label(
                    f"[$dim]{visual_markup(row)}[/]",
                    classes="await-keys" if (index == 0 and cb_spec is None) else "await-keys thin",
                )
        else:
            yield from self._header()
            yield Label(
                f"[$dim]{tr('ask.enter_accept')}[/]",
                classes="ask-hint",
            )
        yield Input(
            value=self.ask.default,
            placeholder=self.ask.placeholder or tr("ask.placeholder"),
            password=self.ask.password,
            classes="ask-input",
        )

    def on_mount(self) -> None:
        # Fast navigation can remove the field before the mount callback runs.
        field = next(iter(self.query(Input)), None)
        if field is not None:
            field.focus()
        cb_spec = getattr(self.ask, "browser_callback", None)
        if cb_spec is not None:
            self._start_callback_watcher(cb_spec)

    def _set_callback_status(self, markup: str) -> None:
        if not self.is_mounted:
            return
        labels = list(self.query("#callback-watch-status"))
        if labels:
            labels[0].update(markup)

    def _start_callback_watcher(self, spec: Any) -> None:
        from ..core.browser_callback import BrowserCallbackWatcher, is_desktop_session
        from ..core.scheme_callback import custom_scheme_redirect_uris

        factory = getattr(self, "_callback_watcher_factory", None)
        is_headless = bool(getattr(self.app, "is_headless", False))
        desktop = is_desktop_session()

        if factory is None and (is_headless or not desktop):
            if not desktop and not is_headless:
                self._set_callback_status(
                    f"[$dim]{visual_markup(tr('ask.callback.manual_only', default='Remote/headless session — open the link on another device and paste the callback URL below'))}[/]"
                )
            return

        cache_dir = getattr(getattr(getattr(self.app, "config", None), "paths", None), "cache", None)
        needs_scheme_setup = (
            factory is None
            and not is_headless
            and desktop
            and getattr(spec, "extra_poll", None) is None
            and getattr(spec, "watch_browsers", True)
            and bool(custom_scheme_redirect_uris(getattr(spec, "redirect_uris", ()) or ()))
        )
        should_auto_open = (
            not is_headless
            and desktop
            and bool(getattr(spec, "auto_open", True))
        )
        open_target = str(getattr(spec, "authorize_url", "") or self.link() or "")

        def _open_browser() -> None:
            if self._answered or self._cb_stop.is_set():
                return
            if open_target.startswith(("http://", "https://")):
                opener = getattr(self.app, "open_url", None)
                if callable(opener):
                    try:
                        opener(open_target)
                    except Exception:
                        pass

        if needs_scheme_setup:
            self._set_callback_status(
                f"[$accent]●[/] [$dim]{visual_markup(tr('ask.callback.preparing', default='Preparing browser callback receiver...'))}[/]"
            )
        elif should_auto_open:
            _open_browser()

        self._cb_stop.clear()

        def _watch() -> None:
            watcher = None
            try:
                watcher = (
                    factory(spec)
                    if callable(factory)
                    else BrowserCallbackWatcher(spec, cache_dir=cache_dir)
                )
                self._cb_watcher = watcher
                if self._cb_stop.is_set() or self._answered:
                    return
                if needs_scheme_setup:
                    ready_markup = (
                        f"[$accent]●[/] [$dim]{visual_markup(tr('ask.callback.watching', default='Waiting for browser callback (auto-login) — or paste the final URL below'))}[/]"
                    )
                    if getattr(watcher, "scheme_capture_error", ""):
                        ready_markup = (
                            f"[$warn]![/] [$dim]{visual_markup(tr('ask.callback.watching', default='Waiting for browser callback (auto-login) — or paste the final URL below'))}[/]"
                        )

                    def _ready_and_open() -> None:
                        if self._answered or self._cb_stop.is_set():
                            return
                        self._set_callback_status(ready_markup)
                        if should_auto_open:
                            _open_browser()

                    try:
                        self.app.call_from_thread(_ready_and_open)
                    except Exception:
                        pass

                while not self._cb_stop.is_set() and not self._answered:
                    match = watcher.poll()
                    if match is not None:
                        def _finish(matched=match) -> None:
                            if self._answered or self._cb_stop.is_set():
                                return
                            self._set_callback_status(
                                f"[$ok]✓[/] {visual_markup(tr('ask.callback.captured', source=matched.source, default=f'Callback captured ({matched.source}), signing in...'))}"
                            )
                            self.answer(matched.url)

                        try:
                            self.app.call_from_thread(_finish)
                        except Exception:
                            pass
                        return
                    if getattr(watcher, "expired", False):
                        def _timed_out() -> None:
                            self._set_callback_status(
                                f"[$warn]![/] [$dim]{visual_markup(tr('ask.callback.timeout', default='Auto-detection timed out — paste the callback URL below'))}[/]"
                            )

                        try:
                            self.app.call_from_thread(_timed_out)
                        except Exception:
                            pass
                        return
                    self._cb_stop.wait(0.35)
            except Exception:
                pass
            finally:
                if watcher is not None:
                    try:
                        watcher.close()
                    except Exception:
                        pass
                self._cb_watcher = None

        thread = threading.Thread(target=_watch, name="unidl-callback-watch", daemon=True)
        self._cb_thread = thread
        thread.start()

    def _stop_callback_watcher(self) -> None:
        self._cb_stop.set()
        watcher = self._cb_watcher
        if watcher is not None:
            try:
                watcher.close()
            except Exception:
                pass

    def answer(self, value: Any) -> None:
        self._stop_callback_watcher()
        super().answer(value)

    def on_unmount(self) -> None:
        self._stop_callback_watcher()

    def action_open_link(self) -> None:
        opener = getattr(self.screen, "open_manual_link", None)
        if callable(opener):
            opener()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.answer(event.value if self.ask.password else event.value.strip())


class ConfirmWidget(AskWidget):
    BINDINGS = [
        Binding("y", "yes", "Yes", show=False),
        Binding("n", "no", "No", show=False),
    ]

    def compose(self):
        yield from self._header()
        default = "Y/n" if self.ask.default else "y/N"
        yield Label(
            f"[$dim]{visual_markup(tr('ask.confirm_hint', choice=default))}[/]",
            classes="ask-hint",
        )
        with Horizontal():
            yield OptionList(
                Option(tr("ask.yes"), id="yes"),
                Option(tr("ask.no"), id="no"),
            )

    def on_mount(self) -> None:
        option_list = self.query_one(OptionList)
        option_list.highlighted = 0 if self.ask.default else 1
        option_list.focus()

    def action_yes(self) -> None:
        self.answer(True)

    def action_no(self) -> None:
        self.answer(False)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.answer(event.option.id == "yes")


class AwaitWidget(ManualStep, AskWidget):
    """What the user has to do somewhere else, and nothing to type here.

    Deliberately not a prompt: there is no field, because the answer arrives from
    another device or another window. What it does have is a bordered card in the
    middle of the screen with each value on its own row - drawn to be read across
    a room, numbered so a keypress copies it, clickable for the same reason - plus
    a way out, because something you have given up on has to be abandonable or the
    flow is stuck until it times out.

    Not device-code specific. Anything a service needs a person to do by hand goes
    here, and the service decides what the rows are called.
    """

    def __init__(self, ask: Ask) -> None:
        super().__init__(ask)
        self.add_class("manual-card")
        if self.ask.qr is not None:
            self.add_class("qr-card")

    def compose(self):
        if self.ask.title:
            yield Label(visual_markup(self.ask.title), classes="await-title")
        if self.ask.qr is not None:
            yield QrWidget(self.ask.qr)
        yield from self.manual_rows()
        # one short line each rather than one long one: these are built from labels
        # a service chose, so any single line can turn out too long for the card
        keys = self.copy_keys()
        if self.link() is not None:
            keys.append(tr("ask.open_plain"))
        rows = [self.ask.hint.strip(), " · ".join(keys), tr("ask.give_up")]
        # only the first of them gets the row of air above it
        for index, row in enumerate([row for row in rows if row]):
            yield Label(
                f"[$dim]{visual_markup(row)}[/]",
                classes="await-keys" if index == 0 else "await-keys thin",
            )

    def focus_first(self) -> None:
        # nothing to focus: there is no input, and stealing focus from the screen
        # would take ^b with it
        return


class FormWidget(ManualStep, AskWidget):
    """Several fields in one card, answered together.

    The shape a login is: an account and a password are one thought, and asking
    them as two prompts in the bottom bar meant the first had scrolled off by the
    time the second arrived - with nothing on screen saying which service either
    of them was for. This is the same card a device code gets, for the same
    reason: it is a thing the person has to do, so it goes where they are looking.

    The password is masked and can be shown, because a password typed blind into
    the wrong field is a sign-in failure that looks like a rejected account.
    """

    BINDINGS = [
        # ctrl, because a field has the focus here and a letter is a letter.
        # Not bound by Input, checked.
        Binding("ctrl+r", "reveal", "Show the password", show=False),
    ]

    def __init__(self, ask: Ask) -> None:
        super().__init__(ask)
        self.add_class("manual-card")
        self._revealed = False

    def compose(self):
        if self.ask.title:
            yield Label(visual_markup(self.ask.title), classes="await-title")
        yield from self.manual_rows()
        for spec in self.ask.fields:
            yield Label(
                f"[$muted]{visual_markup(spec.label)}{' *' if spec.required else ''}[/]", classes="await-label form-label"
            )
            yield Input(
                value=spec.default,
                placeholder=spec.placeholder,
                password=spec.password,
                classes="ask-input form-input",
                id=f"field-{spec.key}",
            )
        keys = [tr("ask.tab_fields"), tr("ask.enter_accepts")]
        if any(spec.password for spec in self.ask.fields):
            keys.insert(0, tr("ask.reveal"))
        rows = [self.ask.hint.strip(), " · ".join(keys), tr("ask.back")]
        for index, row in enumerate([row for row in rows if row]):
            yield Label(
                f"[$dim]{visual_markup(row)}[/]",
                classes="await-keys" if index == 0 else "await-keys thin",
            )

    def on_mount(self) -> None:
        self.focus_first()

    def focus_first(self) -> None:
        """The first field with nothing in it, so a known account is not retyped."""
        inputs = list(self.query(Input))
        target = next((box for box in inputs if not box.value), None)
        if target is None:
            target = inputs[0] if inputs else None
        if target is not None:
            target.focus()

    def action_reveal(self) -> None:
        self._revealed = not self._revealed
        for spec, box in zip(self.ask.fields, self.query(Input), strict=False):
            if spec.password:
                box.password = not self._revealed

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter anywhere submits the card.

        Not "enter moves to the next field": every field is visible at once, so
        Tab is the move and Enter is the answer - and a form that could only be
        submitted from its last field is a form that looks stuck.
        """
        event.stop()
        for spec, box in zip(self.ask.fields, self.query(Input), strict=False):
            if spec.required and not box.value.strip():
                box.focus()
                self.notify(f"{spec.label} *", severity="warning")
                return
        self.answer(self.values())

    def values(self) -> dict[str, str]:
        found: dict[str, str] = {}
        for spec, box in zip(self.ask.fields, self.query(Input), strict=False):
            found[spec.key] = box.value
        return found


class PanelWidget(ManualStep, Vertical):
    """Something the run produced, drawn like a manual step but asking nothing.

    The same card as :class:`AwaitWidget` - numbered rows, click to copy, a keys
    row - and deliberately not an :class:`AskWidget`: there is no answer to post
    and nothing is waiting for one, so it has no ``Answered`` message and no way
    to be resolved. That is the difference between "here is what I did" and "tell
    me what to do".

    ``ask`` holds the :class:`~unidl.core.flow.Panel`, because that is the
    attribute :class:`ManualStep` draws from. The name is the renderer's; it is not
    a claim that this is a question.
    """

    def __init__(self, panel: Panel) -> None:
        super().__init__()
        self.ask = panel
        self.add_class("manual-card")

    def compose(self):
        if self.ask.title:
            yield Label(visual_markup(self.ask.title), classes="await-title")
        yield from self.manual_rows()
        # No "1 copy <label>" row: unlike a manual step, a panel writes its own
        # hint, and the labels here are file names - "1 copy example.show.s01e02"
        # is the row above it read back in lower case.
        keys = []
        if self.link() is not None:
            keys.append(tr("ask.open_plain"))
        # no "give up on this" row: there is nothing to give up on. What Back
        # means here belongs to the screen, which says so through the hint.
        rows = [self.ask.hint.strip(), " · ".join(keys)]
        for index, row in enumerate([row for row in rows if row]):
            yield Label(
                f"[$dim]{visual_markup(row)}[/]",
                classes="await-keys" if index == 0 else "await-keys thin",
            )


class TableWidget(AskWidget, _NumberJump):
    """Grid selection, used for channel lists and EPG."""

    BINDINGS = [
        Binding("up", "cursor(-1)", "Up", show=False),
        Binding("down", "cursor(1)", "Down", show=False),
        Binding("pageup", "cursor(-10)", "Page up", show=False),
        Binding("pagedown", "cursor(10)", "Page down", show=False),
        *[Binding(str(digit), f"digit('{digit}')", show=False) for digit in range(10)],
    ]

    def __init__(self, ask: Ask) -> None:
        super().__init__(ask)
        self._visible: list[int] = list(range(len(ask.rows)))

    @property
    def filterable(self) -> bool:
        return len(self.ask.rows) >= FILTER_MIN

    def compose(self):
        yield from self._header()
        yield ScrollTail(DataTable(cursor_type="row", zebra_stripes=True))
        if self.filterable:
            yield FilterBox(hint=tr("ask.filter.entries", count=len(self.ask.rows)))

    def _populate_rows(self, indexes: list[int]) -> None:
        table = self.query_one(DataTable)
        table.clear(columns=False)
        for index in indexes:
            row = self.ask.rows[index]
            style = self.ask.row_styles[index] if index < len(self.ask.row_styles) else ""
            cells = [Text(visual_text(cell), style=style) for cell in row]
            table.add_row(*cells, key=str(index))
        if indexes:
            table.move_cursor(row=0, animate=False)

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        for column in self.ask.columns:
            table.add_column(Text(visual_text(column)))
        self._populate_rows(self._visible)
        self.focus_first()

    def focus_first(self) -> None:
        found = self.query(FilterBox)
        if found:
            found.first().focus()
            return
        tables = self.query(DataTable)
        if tables:
            tables.first().focus()

    def apply_filter(self, needle: str) -> None:
        keep = [
            index
            for index, row in enumerate(self.ask.rows)
            if matches(needle, *(str(cell) for cell in row))
        ]
        if keep == self._visible:
            return
        self._visible = keep
        self._populate_rows(keep)

    def highlight_original(self, original: int) -> None:
        if original in self._visible:
            self.query_one(DataTable).move_cursor(row=self._visible.index(original), animate=False)

    def action_cursor(self, delta: int) -> None:
        table = self.query_one(DataTable)
        if not self._visible:
            return
        target = max(0, min(len(self._visible) - 1, table.cursor_row + delta))
        table.move_cursor(row=target, animate=False)

    def action_digit(self, digit: str) -> None:
        target = self._typed_number(digit)
        if target is not None and 1 <= target <= len(self.ask.rows):
            self.highlight_original(target - 1)

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        number = as_number(event.value)
        if number is not None:
            self.apply_filter("")
            self.highlight_original(number - 1)
            return
        self.apply_filter(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        number = as_number(event.value)
        if number is not None and not (1 <= number <= len(self.ask.rows)):
            return
        if not self._visible:
            return
        row_index = self.query_one(DataTable).cursor_row
        if 0 <= row_index < len(self._visible):
            original = self._visible[row_index]
            if 0 <= original < len(self.ask.values):
                self.answer(self.ask.values[original])

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        index = int(str(event.row_key.value or 0))
        if 0 <= index < len(self.ask.values):
            self.answer(self.ask.values[index])


def widget_for(ask: Ask) -> AskWidget:
    if isinstance(ask, Await):
        return AwaitWidget(ask)
    if isinstance(ask, Form):
        return FormWidget(ask)
    if isinstance(ask, Pick):
        return MultiPickWidget(ask) if ask.multi else PickWidget(ask)
    if isinstance(ask, TextAsk):
        return TextWidget(ask)
    if isinstance(ask, Confirm):
        return ConfirmWidget(ask)
    if isinstance(ask, TableAsk):
        return TableWidget(ask)
    raise TypeError(f"No widget for {type(ask).__name__}")
