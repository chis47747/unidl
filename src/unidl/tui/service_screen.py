"""Screen 2: the service's own home.

One question: what do you want to do on this platform? VOD, live, search,
library, settings - whatever the service declares.

The service name is drawn in block letters one size down from the main screen's
``unidl``, which is the whole point of having two sizes: the smaller title says
you are a level in.

Search and Settings mean something narrower here than on the main screen. Search
covers this service's keys rather than the whole vault; Settings covers this
service's own options - resolution, codec, login method - and applies to it
alone. Both are handled by the app's global actions, which look at the current
screen's ``service``.
"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.widgets import Static

from ..core.i18n import tr
from . import banner
from .askhost import AskHost


class ServiceScreen(AskHost):
    """The service's top menu, and the owner of the flow worker."""

    BINDINGS = [
        *AskHost.BINDINGS,
        Binding("P", "pick_track_preset", "Track preset", show=False),
    ]

    WAITING_TEXT = "getting the service ready - its options will appear here"
    WAITING_TEXT_ID = "ask.waiting.service"

    def compose_identity(self) -> ComposeResult:
        yield Static("", id="service-banner")
        yield from self.compose_service_identity()
        yield Static("", id="param-line")
        yield Static("", id="status-line")

    def key_hints(self) -> list[tuple[str, str]]:
        return [
            ("enter", "open"),
            ("↑↓", "move"),
            ("P", tr("presets.hint", default="track preset")),
            ("^b", "back to platforms"),
            ("^f", "search this service's keys"),
            ("^s", "settings for this service"),
            ("^l", "log"),
        ]

    def action_pick_track_preset(self) -> None:
        from textual.widgets import Input, TextArea

        if isinstance(self.focused, (Input, TextArea)):
            return
        from .preset_modal import TrackPresetModal

        def applied(preset) -> None:
            if preset is None:
                return
            self.refresh_banner()
            self.app.notify(
                tr("presets.applied", name=preset.name, default=f"Applied track preset: {preset.name}"),
                timeout=2,
            )

        self.app.push_screen(TrackPresetModal(self.controller.settings), applied)

    def _on_host_mount(self) -> None:
        self.refresh_banner()
        self.run_service_flow()

    def _on_host_resume(self, _event) -> None:
        if (
            self.controller.aborted
            and not self.waiting
            and not self.controller.flow_error
            and not self.panel_showing
            and not getattr(self.controller, "import_session", False)
            and not getattr(self.controller, "root_back_requested", False)
            and self.app.screen is self
        ):
            self.call_after_refresh(self._restart_after_abort)

    def _restart_after_abort(self) -> None:
        """Reload the service menu after FlowScreen aborted a busy step."""
        if (
            not self.is_attached
            or self.app.screen is not self
            or not self.controller.aborted
            or self.waiting
            or self.panel_showing
            or self.controller.flow_error
        ):
            return
        from ..core.engine import Engine
        from .session import SessionController

        previous = self.controller
        previous.detach(self)
        extras = getattr(getattr(self.service, "ctx", None), "extras", None)
        if isinstance(extras, dict):
            for key in ("initial_target", "initial_search", "initial_import"):
                extras.pop(key, None)
        fresh = SessionController(
            self.app,
            self.service,
            Engine(
                self.app.config,
                vault=self.app.vault,
                vault_collection=self.app.vaults,
            ),
        )
        fresh.log_lines = previous.log_snapshot()
        fresh.root = self
        fresh._worker_started()
        fresh._flow_worker_reserved = True
        self.controller = fresh
        self.service = fresh.service
        self.settings = fresh.settings
        if hasattr(self.app, "register_session"):
            self.app.register_session(fresh)
        fresh.attach(self)
        self.run_service_flow()

    def _on_host_unmount(self) -> None:
        release = getattr(self.controller, "release_reserved_worker", None)
        if callable(release):
            release()

    def _on_host_resize(self) -> None:
        self.refresh_banner()

    def refresh_banner(self) -> None:
        found = self.query("#service-banner")
        if not found:
            return
        # the qualifier ("/ CBS", "(DASH)") stays on the identity row below
        name = banner.title_for(self.service.NAME)
        colour_fn = getattr(self.app, "title_banner_colour", None)
        colour = colour_fn() if callable(colour_fn) else "$accent"
        found.first(Static).update(banner.small_art(name, self.size.width, colour))

    def reset_after_minimize(self) -> None:
        """Hand this ServiceScreen a fresh isolated controller and Service while the old one runs in background."""
        if not self.is_attached:
            return
        from ..core.engine import Engine
        from .session import SessionController

        previous = self.controller
        previous.detach(self)
        previous.root = None
        previous._detached_from_root = True

        svc_cls = type(self.service)
        if getattr(svc_cls, "_PORTABLE_IMPORT_FALLBACK", False):
            fresh_service = self.service
            extras = getattr(getattr(fresh_service, "ctx", None), "extras", None)
            if isinstance(extras, dict):
                for key in ("initial_target", "initial_search", "initial_import"):
                    extras.pop(key, None)
        else:
            fresh_service = self.app.registry.build(
                svc_cls,
                self.app.config,
                self.app.settings_store,
                globals_scope=self.app.globals,
            )
        fresh = SessionController(
            self.app,
            fresh_service,
            Engine(
                self.app.config,
                vault=self.app.vault,
                vault_collection=self.app.vaults,
            ),
        )
        fresh.root = self
        fresh._worker_started()
        fresh._flow_worker_reserved = True
        self.controller = fresh
        self.service = fresh.service
        self.settings = fresh.settings
        if hasattr(self.app, "register_session"):
            self.app.register_session(fresh)
        fresh.attach(self)
        self.run_service_flow()

    # ------------------------------------------------------------------ worker
    def run_service_flow(self) -> None:
        self.controller.start_drive_thread()

    # -------------------------------------------------------------- navigation
    def back_without_ask(self) -> bool:
        """Nothing pending: leave the service and go back to the platform list."""
        self.controller.abort()
        return False


__all__ = ["ServiceScreen"]
