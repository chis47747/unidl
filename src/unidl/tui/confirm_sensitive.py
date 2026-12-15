"""An explicit, cancel-first confirmation for private data and destructive actions."""

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Static

from ..core.i18n import phrase
from .bidi import visual_markup
from .chrome import CloseMark


class ConfirmSensitive(ModalScreen[bool]):
    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+b", "cancel", "Cancel", show=False),
    ]

    def __init__(self, title: str, message: str, confirm: str):
        super().__init__()
        self._heading = title
        self._message_text = message
        self._confirm = confirm

    def compose(self) -> ComposeResult:
        with Vertical(id="resource-confirm-card"):
            with Horizontal(classes="modal-head"):
                yield Label(visual_markup(self._heading), id="resource-confirm-title")
                yield CloseMark(id="resource-confirm-close")
            yield Static(visual_markup(self._message_text), id="resource-confirm-help")
            with Horizontal(id="resource-confirm-actions"):
                yield Button(self._confirm, variant="error", id="resource-confirm-delete")
                yield Button(phrase("Cancel"), id="resource-confirm-cancel")

    def on_mount(self) -> None:
        self.query_one("#resource-confirm-cancel", Button).focus()

    def action_cancel(self) -> None:
        self.dismiss(False)

    def go_back(self) -> bool:
        self.action_cancel()
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "resource-confirm-delete")
