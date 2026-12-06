"""Compact modal for switching, saving, and deleting named track-selection presets."""

from __future__ import annotations

import time

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from ..core.i18n import tr
from ..core.settings import Settings
from ..core.track_presets import (
    TrackPreset,
    apply_preset_to_scope,
    delete_custom_preset,
    list_presets,
    save_custom_preset,
    snapshot_scope_track_values,
)
from .bidi import escape_markup
from .chrome import CloseMark, KeyBar, fit_modal_card
from .input import ClipboardInput as Input


class TrackPresetModal(ModalScreen[TrackPreset | None]):
    """Pick a track preset to apply to ``scope``, or save current settings as a preset."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Back", show=False),
        Binding("enter", "apply_selected", "Apply", show=False),
        Binding("s", "toggle_save_box", "Save current", show=False),
        Binding("d", "delete_selected", "Delete custom", show=False),
    ]

    def __init__(self, scope: Settings, *, persist: bool = True) -> None:
        super().__init__()
        self.scope = scope
        self.persist = persist
        self._presets: list[TrackPreset] = []
        self._saving = False
        self._delete_armed: tuple[str, float] | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="preset-modal-card"):
            with Horizontal(classes="modal-head"):
                yield Static(
                    f"[bold $accent]{escape_markup(tr('presets.title', default='Track presets'))}[/]",
                    id="preset-modal-title",
                )
                yield CloseMark()
            yield Static(
                f"[$muted]{escape_markup(tr('presets.help', default='Apply a saved track-selection profile or save the current track rules as a reusable preset.'))}[/]",
                id="preset-modal-help",
            )
            yield OptionList(id="preset-list")
            with Horizontal(id="preset-save-row"):
                yield Input(
                    placeholder=tr("presets.name_placeholder", default="New preset name…"),
                    id="preset-name-input",
                )
                yield Button(tr("common.save", default="Save"), id="preset-save-confirm")
            with HorizontalScroll(classes="modal-card-actions"):
                yield Button(tr("presets.apply", default="Apply"), variant="primary", id="preset-btn-apply")
                yield Button(tr("presets.save_current", default="Save current"), id="preset-btn-save")
                yield Button(tr("presets.delete", default="Delete"), id="preset-btn-delete")
                yield Button(tr("common.close", default="Close"), id="preset-btn-close")
            yield KeyBar(
                ("enter", tr("presets.apply", default="Apply")),
                ("s", tr("presets.save_current", default="Save current")),
                ("d", tr("presets.delete", default="Delete")),
                ("esc", tr("common.close", default="Close")),
            )

    def _fit_card(self) -> None:
        fit_modal_card(self, "#preset-modal-card", "#preset-list")

    def on_mount(self) -> None:
        self.query_one("#preset-save-row", Horizontal).display = False
        self._rebuild()
        self._fit_card()
        self.call_after_refresh(self._fit_card)
        self.query_one("#preset-list", OptionList).focus()

    def on_resize(self) -> None:
        self._fit_card()
        self.call_after_refresh(self._fit_card)

    def _typing(self) -> bool:
        return isinstance(self.focused, Input)

    def _rebuild(self) -> None:
        self._presets = list_presets(self.app.settings_store)
        opt_list = self.query_one("#preset-list", OptionList)
        prev = opt_list.highlighted if opt_list.highlighted is not None else 0
        opt_list.clear_options()
        for preset in self._presets:
            tag = (
                f"[$dim]{escape_markup(tr('presets.builtin', default='built-in'))}[/]"
                if preset.builtin
                else f"[$accent]{escape_markup(tr('presets.custom', default='custom'))}[/]"
            )
            label = tr(f"presets.builtin.{preset.id}", default=preset.name) if preset.builtin else preset.name
            desc = tr(f"presets.builtin.{preset.id}.desc", default=preset.description) if preset.builtin else preset.description
            prompt = f"[bold $foreground]{escape_markup(label)}[/]  {tag}\n  [$muted]{escape_markup(desc)}[/]"
            opt_list.add_option(Option(prompt, id=preset.id))
        if self._presets:
            opt_list.highlighted = max(0, min(prev, len(self._presets) - 1))
        self._sync_buttons()
        self._fit_card()
        self.call_after_refresh(self._fit_card)

    def _selected(self) -> TrackPreset | None:
        opt_list = self.query_one("#preset-list", OptionList)
        if opt_list.highlighted is None or not (0 <= opt_list.highlighted < len(self._presets)):
            return None
        return self._presets[opt_list.highlighted]

    def _sync_buttons(self) -> None:
        sel = self._selected()
        self.query_one("#preset-btn-apply", Button).disabled = sel is None
        self.query_one("#preset-btn-delete", Button).disabled = sel is None or sel.builtin

    def on_option_list_option_highlighted(self, _event: OptionList.OptionHighlighted) -> None:
        self._delete_armed = None
        self._sync_buttons()

    def on_option_list_option_selected(self, _event: OptionList.OptionSelected) -> None:
        self.action_apply_selected()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "preset-name-input":
            self._commit_save()

    def action_cancel(self) -> None:
        if self._saving:
            self._saving = False
            self.query_one("#preset-save-row", Horizontal).display = False
            self._fit_card()
            self.call_after_refresh(self._fit_card)
            self.query_one("#preset-list", OptionList).focus()
            return
        self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def action_apply_selected(self) -> None:
        if self._typing():
            self._commit_save()
            return
        if isinstance(self.focused, Button):
            return
        sel = self._selected()
        if sel is None:
            return
        apply_preset_to_scope(self.scope, sel, persist=self.persist)
        self.dismiss(sel)

    def action_toggle_save_box(self) -> None:
        if self._typing():
            return
        self._saving = not self._saving
        row = self.query_one("#preset-save-row", Horizontal)
        row.display = self._saving
        self._fit_card()
        self.call_after_refresh(self._fit_card)
        if self._saving:
            inp = self.query_one("#preset-name-input", Input)
            inp.value = ""
            inp.focus()
        else:
            self.query_one("#preset-list", OptionList).focus()

    def _commit_save(self) -> None:
        inp = self.query_one("#preset-name-input", Input)
        name = inp.value.strip()
        if not name:
            return
        values = snapshot_scope_track_values(self.scope)
        try:
            save_custom_preset(self.app.settings_store, name, values)
        except ValueError as exc:
            self.app.notify(str(exc), severity="warning", timeout=3)
            return
        self._saving = False
        self.query_one("#preset-save-row", Horizontal).display = False
        self._rebuild()
        self.query_one("#preset-list", OptionList).focus()
        self.app.notify(tr("presets.saved", name=name, default=f"Saved preset '{name}'."), timeout=2)

    def action_delete_selected(self) -> None:
        if self._typing():
            return
        sel = self._selected()
        if sel is None or sel.builtin:
            return
        now = time.monotonic()
        if (
            self._delete_armed is None
            or self._delete_armed[0] != sel.id
            or (now - self._delete_armed[1]) > 4.0
        ):
            self._delete_armed = (sel.id, now)
            self.app.notify(
                tr(
                    "presets.confirm_delete",
                    name=sel.name,
                    default=f"Press Delete again within 4s to remove preset '{sel.name}'.",
                ),
                severity="warning",
                timeout=4,
            )
            return
        self._delete_armed = None
        if delete_custom_preset(self.app.settings_store, sel.id):
            self._rebuild()
            self.app.notify(
                tr("presets.deleted", name=sel.name, default=f"Deleted preset '{sel.name}'."),
                timeout=2,
            )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "preset-btn-apply":
            sel = self._selected()
            if sel is not None:
                apply_preset_to_scope(self.scope, sel, persist=self.persist)
                self.dismiss(sel)
        elif bid == "preset-btn-save":
            self.action_toggle_save_box()
        elif bid == "preset-save-confirm":
            self._commit_save()
        elif bid == "preset-btn-delete":
            self.action_delete_selected()
        elif bid == "preset-btn-close":
            self.action_cancel()


__all__ = ["TrackPresetModal"]
