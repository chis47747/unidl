"""Manual content-key entry.

This is deliberately a vault screen, not an import screen.  An export carries a
manifest, tracks and keys and can finish a download; this screen records only
explicit KID:key pairs.  It validates the whole paste before writing anything,
keeps each local write atomic, and never contacts a remote vault unless the person
selects that destination on this visit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Label, OptionList, Static
from textual.widgets.option_list import Option

from ..core import vaults
from ..core.i18n import phrase, tr
from ..core.remote_account import RemoteAccountStore
from ..core.remote_unidl import REMOTE_UNIDL_VAULT_NAME, build_manual_vault_spec
from ..core.terminal_cells import cell_width, crop
from ..core.vault import (
    KeyConflict,
    KeyConflictError,
    KeyWriteResult,
    PairParseError,
    canonical_service,
    parse_pairs,
    vault_service_id,
)
from .bidi import visual_markup, visual_text
from .chrome import CloseMark, refresh_locale_widgets
from .input import ClipboardInput as Input
from .input import ClipboardTextArea as TextArea

_PAIR_IN_ERROR = re.compile(
    r"(?i)(?<![0-9a-f])(?:[0-9a-f]{32}|[0-9a-f-]{36})\s*[:：]\s*[0-9a-f]{32}(?![0-9a-f])"
)

#: Well-known external streaming platforms offered in Add Keys to Vault even when
#: no local or remote service plugin with the same ID is loaded. Entries already
#: present in installed local/remote services are deduplicated automatically.
_EXTRA_VAULT_SERVICES: tuple[tuple[str, str, str], ...] = (
    ("aflamuna", "Aflamuna", "aflamuna"),
    ("aisplay", "AIS PLAY", "aisplay ais"),
    ("animebox", "AnimeBox", "animebox"),
    ("animeonegai", "Anime Onegai", "animeonegai"),
    ("arrow", "ARROW Player", "arrow"),
    ("boomerang", "Boomerang", "boomerang"),
    ("cbs", "CBS", "cbs"),
    ("chili", "CHILI", "chili"),
    ("cinobo", "Cinobo", "cinobo"),
    ("cosmogo", "COSMOTE TV / CosmoGo", "cosmogo cosmote"),
    ("coupangplay", "Coupang Play", "coupangplay coupang"),
    ("ctv", "CTV", "ctv"),
    ("fanza", "FANZA", "fanza"),
    ("filmio", "Filmio", "filmio"),
    ("flow", "Flow", "flow"),
    ("freetv", "FreeTV", "freetv"),
    ("fujitv", "Fuji TV", "fujitv fod"),
    ("gain", "GAIN", "gain"),
    ("giloo", "Giloo", "giloo"),
    ("go3", "Go3", "go3"),
    ("googletv", "Google TV", "googletv googleplay"),
    ("hgtv", "HGTV", "hgtv"),
    ("izzigo", "izzi go", "izzigo izzi"),
    ("kijk", "KIJK", "kijk"),
    ("kocowa", "KOCOWA+", "kocowa"),
    ("laftel", "Laftel", "laftel"),
    ("lemino", "Lemino", "lemino"),
    ("lionsgateplus", "Lionsgate+", "lionsgateplus lionsgate"),
    ("looke", "Looke", "looke"),
    ("magentasport", "MagentaSport", "magentasport"),
    ("magentatv", "MagentaTV", "magentatv"),
    ("maraya", "Maraya", "maraya"),
    ("meliplay", "Mercado Play", "meliplay mercadoplay"),
    ("monomax", "MONOMAX", "monomax"),
    ("netzkino", "Netzkino", "netzkino"),
    ("nhkone", "NHK ONE", "nhkone nhk"),
    ("ninateka", "Ninateka", "ninateka"),
    ("nordiskfilmplus", "Nordisk Film+", "nordiskfilmplus nordisk"),
    ("orbit", "Orbit", "orbit"),
    ("playplus", "PlayPlus", "playplus"),
    ("rts", "Play RTS", "rts playrts"),
    ("shasha", "Shasha", "shasha"),
    ("skymais", "Sky+", "skymais skyplus"),
    ("sobsomoy", "Sobsomoy", "sobsomoy"),
    ("sonyonelatam", "Sony One LatAm", "sonyonelatam sonyone"),
    ("sunnxt", "Sun NXT", "sunnxt"),
    ("telus", "TELUS TV+", "telus"),
    ("tfc", "TFC", "tfc"),
    ("trueid", "TrueID", "trueid"),
    ("truevisionsnow", "TrueVisions NOW", "truevisionsnow"),
    ("tvn", "TVN", "tvn"),
    ("tvnow", "TVNOW", "tvnow rtl"),
    ("unifitv", "Unifi TV", "unifitv"),
    ("vivoplay", "Vivo Play", "vivoplay"),
    ("voyo", "Voyo", "voyo"),
    ("xploretv", "Xplore TV", "xploretv"),
    ("yangoplay", "Yango Play", "yangoplay"),
)


def _safe_error(value: object) -> str:
    """A backend message suitable for a screen or notification."""
    text = " ".join(str(value or "").split())
    return _PAIR_IN_ERROR.sub("<key pair>", text)[:180]


def _masked_key(value: str) -> str:
    return f"{value[:6]}…{value[-6:]}" if len(value) > 12 else tr("vault.stored_key")


def _vault_display_name(name: str) -> str:
    return "Remote UniDL" if name.casefold() == REMOTE_UNIDL_VAULT_NAME else name


@dataclass(frozen=True)
class AddKeysResult:
    """What the parent search screen needs to refresh and report."""

    service: str
    reports: tuple[vaults.VaultWriteResult, ...]

    @property
    def local(self) -> KeyWriteResult:
        """Compatibility summary for callers written for the single local DB."""
        local = [report for report in self.reports if not report.remote]
        return KeyWriteResult(
            total=sum(report.added + report.existing for report in local),
            added=sum(report.added for report in local),
            existing=sum(report.existing for report in local),
            replaced=sum(report.replaced for report in local),
        )

    @property
    def remote(self) -> tuple[vaults.VaultWriteResult, ...]:
        return tuple(report for report in self.reports if report.remote)

    def summary(self) -> str:
        parts: list[str] = []
        for report in self.reports:
            label = _vault_display_name(report.name)
            if report.error:
                parts.append(
                    tr("vault.summary.failed", name=label, error=_safe_error(report.error))
                )
            elif report.skipped:
                parts.append(tr("vault.summary.skipped", name=label, skipped=report.skipped))
            else:
                result = tr("vault.summary.added", name=label, added=report.added)
                if report.existing:
                    result += tr("vault.summary.existing", count=report.existing)
                if report.replaced:
                    result += tr("vault.summary.replaced", count=report.replaced)
                parts.append(result)
        return " · ".join(parts) or tr("vault.summary.none")


class AddKeysScreen(ModalScreen[AddKeysResult | None]):
    """Validate and store one or many manual KID:key pairs."""

    BINDINGS = [
        Binding("ctrl+b", "cancel", "Back", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+s", "save", "Review and add", show=False, priority=True),
        Binding("up", "service_cursor(-1)", "Previous service", show=False),
        Binding("down", "service_cursor(1)", "Next service", show=False),
    ]

    def __init__(self, *, service_id: str = "", initial: str = "") -> None:
        super().__init__()
        self.service_id = service_id
        self.initial = initial
        self._vaults: vaults.Vaults | None = None
        self._descriptors: list[vaults.VaultDescriptor] = []
        self._remote_unidl_spec: dict[str, Any] | None = None
        self._write_targets: tuple[str, ...] = ()
        self._confirm_signature: tuple[str, str, str, tuple[str, ...]] | None = None
        self._discard_armed = False
        self._busy = False
        self._service_rows: list[tuple[str, str, str]] = []
        self._visible_services: list[str] = []
        self._selected_service = ""

    def _footer_hint(self) -> str:
        return (
            f"[$dim]^s {phrase('review and add')}  ·  "
            f"tab {phrase('move between fields')}  ·  "
            f"esc {phrase('cancel')}[/]"
        )

    def compose(self) -> ComposeResult:
        service_rows: list[tuple[str, str, str]] = []
        seen_ids: set[str] = set()
        for service in self.app.services:
            sid = str(service.ID or "").strip()
            if not sid:
                continue
            key = canonical_service(sid).casefold()
            if key in seen_ids:
                continue
            seen_ids.add(key)
            service_rows.append(
                (
                    sid,
                    service.NAME,
                    " ".join(
                        [sid, service.NAME, service.tag(), *service.ALIASES]
                    ).casefold(),
                )
            )
        for remote_service in getattr(self.app, "remote_services", ()):
            sid = vault_service_id(remote_service)
            if not sid:
                continue
            key = sid.casefold()
            if key in seen_ids:
                continue
            seen_ids.add(key)
            aliases = getattr(remote_service, "ALIASES", ()) or ()
            tag = remote_service.tag() if callable(getattr(remote_service, "tag", None)) else ""
            service_rows.append(
                (
                    sid,
                    remote_service.NAME,
                    " ".join([sid, remote_service.ID, remote_service.NAME, tag, *aliases]).casefold(),
                )
            )
        for sid, name, extra_terms in _EXTRA_VAULT_SERVICES:
            key = canonical_service(sid).casefold()
            if key in seen_ids:
                continue
            seen_ids.add(key)
            service_rows.append((sid, name, f"{sid} {name} {extra_terms}".casefold()))
        service_rows.sort(key=lambda row: row[1].lower())
        self._service_rows = service_rows
        self._service_rows.append(
            ("unknown", tr("vault.unknown_service"), "unknown manual not listed")
        )
        known = {service_id for service_id, _name, _search in self._service_rows}
        canonical_initial = canonical_service(self.service_id)
        if self.service_id in known:
            self._selected_service = self.service_id
        elif canonical_initial in known:
            self._selected_service = canonical_initial
        else:
            self._selected_service = ""

        with Vertical(id="vault-add-card"):
            with Horizontal(classes="modal-head"):
                yield Label(tr("vault.add.title"), id="masthead")
                yield CloseMark(id="vault-add-close")
            yield Static(tr("vault.add.help"), id="subhead")
            with VerticalScroll(id="vault-form-scroll"):
                with Horizontal(id="vault-add-metadata"):
                    with Vertical(id="vault-service-field"):
                        yield Label(tr("vault.field.service"), classes="vault-field-label")
                        yield Input(
                            value=self._selected_service,
                            placeholder=tr("vault.placeholder.service"),
                            id="vault-service-query",
                        )
                        yield Static("", id="vault-service-state")
                        yield OptionList(id="vault-service-list")
                    with Vertical(id="vault-title-field"):
                        yield Label(tr("vault.field.title"), classes="vault-field-label")
                        yield Input(placeholder=tr("vault.placeholder.title"), id="vault-title")
                with Horizontal(id="vault-keys-head"):
                    yield Label(tr("vault.field.keys_short"), classes="vault-field-label")
                    yield Static("", id="vault-keys-count")
                yield Static(tr("vault.field.keys_help"), id="vault-keys-help")
                yield TextArea(
                    self.initial,
                    soft_wrap=False,
                    tab_behavior="focus",
                    show_line_numbers=True,
                    placeholder=tr("vault.placeholder.keys"),
                    id="vault-pairs",
                )
                yield Static("", id="vault-validation")
            with Horizontal(id="vault-destination-row"):
                with Vertical(id="vault-destination-copy"):
                    yield Label(tr("vault.field.destinations"), classes="vault-field-label")
                    yield Static("", id="vault-destination-state")
                yield Button(tr("vault.choose_vaults"), id="vault-destination-choose")
            with Horizontal(id="vault-add-actions"):
                yield Static(self._footer_hint(), id="vault-action-hint")
                yield Button(tr("vault.review_add"), variant="primary", id="vault-save")
                yield Button(phrase("Cancel"), id="vault-cancel")

    def _resolve_remote_unidl_manual_spec(self) -> dict[str, Any] | None:
        cfg = self.app.config.remote_unidl_config()
        tier_hint = ""
        if cfg.vault_manual_submit is None and not cfg.account_tier:
            try:
                stored = RemoteAccountStore(self.app.config.paths.tokens).load()
                if stored is not None and stored.tier:
                    tier_hint = stored.tier
            except Exception:  # noqa: BLE001 - unreadable account cache falls back cleanly
                tier_hint = ""
        return build_manual_vault_spec(cfg, account_tier_hint=tier_hint)

    def _wants_remote_unidl(self, targets: tuple[str, ...] | None = None) -> bool:
        names = self._write_targets if targets is None else targets
        return self._remote_unidl_spec is not None and any(
            name.casefold() == REMOTE_UNIDL_VAULT_NAME for name in names
        )

    def _build_remote_unidl_vault(self) -> vaults.ApiVault | None:
        spec = self._remote_unidl_spec
        if spec is None:
            return None
        return vaults.ApiVault(
            uri=str(spec.get("uri") or ""),
            token=str(spec.get("token") or ""),
            name=REMOTE_UNIDL_VAULT_NAME,
            no_push=False,
            timeout=float(spec.get("timeout") or 15.0),
            enabled=True,
            no_pull=bool(spec.get("no_pull", False)),
            always_active=True,
            priority=str(spec.get("priority") or "after_local"),
            backfill_local=bool(spec.get("backfill_local", True)),
            managed_by="remote_unidl",
        )

    def on_mount(self) -> None:
        self._size_classes()
        self._vaults = self.app.vaults
        configured_descriptors = [
            descriptor
            for descriptor in vaults.configured_vaults(self.app.config)
            if descriptor.writable and descriptor.enabled
        ]
        # Local manual entry is always available. Sending a manually pasted key
        # to a remote service is a separate, explicit policy switch and must not
        # be re-enabled merely by selecting a destination in the picker.
        remote_manual_enabled = bool(
            self.app.globals.get("remote_vault", False)
            and self.app.globals.get("remote_vault_manual_add", True)
        )
        self._descriptors = [
            descriptor
            for descriptor in configured_descriptors
            if not descriptor.remote or remote_manual_enabled
        ]
        remote_cfg = self.app.config.remote_unidl_config()
        self._remote_unidl_spec = self._resolve_remote_unidl_manual_spec()
        if self._remote_unidl_spec is not None and not any(
            descriptor.name.casefold() == REMOTE_UNIDL_VAULT_NAME
            for descriptor in self._descriptors
        ):
            host = (
                urlparse(str(self._remote_unidl_spec.get("uri") or "")).netloc
                or "api.unidl.net"
            )
            self._descriptors.append(
                vaults.VaultDescriptor(
                    name=REMOTE_UNIDL_VAULT_NAME,
                    remote=True,
                    writable=True,
                    detail=f"API · {host}",
                    searchable=False,
                    enabled=True,
                    timeout=float(self._remote_unidl_spec.get("timeout") or 15.0),
                )
            )
        configured = vaults.parse_targets(
            self.app.globals.get("vault_write_targets", "")
        )
        if configured is None:
            wanted = {
                descriptor.name.casefold()
                for descriptor in self._descriptors
                if (
                    descriptor.name.casefold() != REMOTE_UNIDL_VAULT_NAME
                    or remote_cfg.vault_auto_submit
                )
            }
        else:
            wanted = {name.casefold() for name in configured}
        self._write_targets = tuple(
            descriptor.name
            for descriptor in self._descriptors
            if descriptor.name.casefold() in wanted
        )
        self._update_destination_state()
        self._rebuild_services()
        self._update_pair_count()
        target = "#vault-pairs" if self._selected_service else "#vault-service-query"
        self.query_one(target).focus()
        signal = getattr(self.app, "theme_changed_signal", None)
        if signal is not None:
            signal.subscribe(self, self._refresh_service_rows)
        self.call_after_refresh(self._refresh_service_rows)

    def on_unmount(self) -> None:
        signal = getattr(self.app, "theme_changed_signal", None)
        if signal is not None:
            signal.unsubscribe(self)

    def _size_classes(self) -> None:
        self.set_class(self.size.width < 100, "narrow")
        self.set_class(self.size.height < 32, "compact")

    def on_resize(self) -> None:
        self._size_classes()
        if self.is_mounted:
            self.call_after_refresh(self._refresh_service_rows)

    def _service_prompt(self, service_id: str, name: str) -> Text:
        palette = self.app.palette
        width = max(6, self.query_one("#vault-service-list").size.width - 3)
        shown = visual_text(" ".join(name.split()))
        suffix = f" · {service_id}"
        available = max(1, width - cell_width(suffix))
        if cell_width(shown) > available:
            shown = crop(shown, max(0, available - 1)) + "…"
        row = Text(shown, style=palette.fg)
        row.append(suffix, style=palette.dim)
        if cell_width(row.plain) > width:
            row.truncate(width, overflow="ellipsis")
        return row

    def _refresh_service_rows(self, _theme=None) -> None:
        if not self.is_attached or not self.is_mounted:
            return
        found = self.query("#vault-service-list")
        if not found:
            return
        listing = found.first(OptionList)
        names = {service_id: name for service_id, name, _search in self._service_rows}
        for index, service_id in enumerate(self._visible_services):
            listing.replace_option_prompt_at_index(index, self._service_prompt(service_id, names[service_id]))
        listing.styles.height = max(1, min(3 if self.size.height < 32 else 4, len(self._visible_services)))
        if self._selected_service:
            self._update_selected_service_state(names[self._selected_service])

    def _update_selected_service_state(self, name: str) -> None:
        palette = self.app.palette
        selected = Text(tr("vault.selected"), style=palette.ok)
        selected.append(" · ", style=palette.dim)
        selected.append(visual_text(name), style=palette.fg)
        selected.append(f" · {tr('vault.selected_hint')}", style=palette.dim)
        self.query_one("#vault-service-state", Static).update(selected)

    def relocalize(self) -> None:
        refresh_locale_widgets(self)
        self.query_one("#masthead", Static).update(tr("vault.add.title"))
        self.query_one("#subhead", Static).update(tr("vault.add.help"))
        labels = list(self.query(".vault-field-label"))
        if len(labels) >= 4:
            labels[0].update(tr("vault.field.service"))
            labels[1].update(tr("vault.field.title"))
            labels[2].update(tr("vault.field.keys_short"))
            labels[3].update(tr("vault.field.destinations"))
        self.query_one("#vault-service-query", Input).placeholder = tr("vault.placeholder.service")
        self.query_one("#vault-title", Input).placeholder = tr("vault.placeholder.title")
        self.query_one("#vault-pairs", TextArea).placeholder = tr("vault.placeholder.keys")
        self.query_one("#vault-keys-help", Static).update(tr("vault.field.keys_help"))
        self.query_one("#vault-destination-choose", Button).label = tr("vault.choose_vaults")
        self._update_save_label()
        self.query_one("#vault-cancel", Button).label = phrase("Cancel")
        hint = self.query("#vault-action-hint")
        if hint:
            hint.first(Static).update(self._footer_hint())
        if self._service_rows:
            service_id, _name, search = self._service_rows[-1]
            if service_id == "unknown":
                self._service_rows[-1] = ("unknown", tr("vault.unknown_service"), search)
        self._rebuild_services()
        self._update_destination_state()
        self._update_pair_count()

    # ---------------------------------------------------------- service picker
    def _rebuild_services(self, needle: str | None = None) -> None:
        query = self.query_one("#vault-service-query", Input)
        value = query.value.strip() if needle is None else needle.strip()
        lowered = value.casefold()
        ranked: list[tuple[int, str, str]] = []
        for service_id, name, search in self._service_rows:
            if not lowered:
                rank = 0
            elif lowered == service_id.casefold() or lowered == name.casefold():
                rank = 0
            elif service_id.casefold().startswith(lowered) or name.casefold().startswith(lowered):
                rank = 1
            elif lowered in search:
                rank = 2
            else:
                continue
            ranked.append((rank, name.casefold(), service_id))
        ranked.sort()
        self._visible_services = [service_id for _rank, _name, service_id in ranked[:8]]

        option_list = self.query_one("#vault-service-list", OptionList)
        option_list.clear_options()
        names = {service_id: name for service_id, name, _search in self._service_rows}
        for service_id in self._visible_services:
            option_list.add_option(
                Option(self._service_prompt(service_id, names[service_id]), id=service_id)
            )
        if self._visible_services:
            option_list.highlighted = (
                self._visible_services.index(self._selected_service)
                if self._selected_service in self._visible_services
                else 0
            )
        else:
            option_list.add_option(Option(f"  [$dim]{tr('vault.no_platform_row')}[/]", disabled=True))
        # Keep the eight candidates scrollable in a small suggestion area.
        # Once selected, the input/status already identify the service; a
        # duplicate single-row list only pushes the editor down.
        selected = bool(self._selected_service and value.casefold() == self._selected_service.casefold())
        option_list.display = not selected
        self.call_after_refresh(self._refresh_service_rows)

        state = self.query_one("#vault-service-state", Static)
        if self._selected_service and value.casefold() == self._selected_service.casefold():
            name = names.get(self._selected_service, self._selected_service)
            self._update_selected_service_state(name)
        else:
            count = len(ranked)
            shown = min(8, count)
            state.update(
                f"[$dim]{tr('vault.matches_n', shown=shown, count=count)}[/]"
                if count
                else f"[$warn]{tr('vault.no_platform')}[/]"
            )

    def _choose_service(self, service_id: str, *, move: bool = True) -> None:
        if service_id not in {row[0] for row in self._service_rows}:
            return
        self._selected_service = service_id
        query = self.query_one("#vault-service-query", Input)
        with query.prevent(Input.Changed):
            query.value = service_id
            query.cursor_position = len(service_id)
        self._rebuild_services(service_id)
        self._reset_confirmation()
        if move:
            self.query_one("#vault-title", Input).focus()

    def _resolve_service(self) -> str:
        value = self.query_one("#vault-service-query", Input).value.strip()
        if self._selected_service and value.casefold() == self._selected_service.casefold():
            return self._selected_service
        exact = [
            service_id
            for service_id, name, _search in self._service_rows
            if value.casefold() in (service_id.casefold(), name.casefold())
        ]
        if len(exact) == 1:
            return exact[0]
        if value and len(self._visible_services) == 1:
            return self._visible_services[0]
        return ""

    # ------------------------------------------------------------ invalidation
    def _raw_signature(self) -> tuple[str, str, str, tuple[str, ...]]:
        return (
            self.query_one("#vault-service-query", Input).value,
            self.query_one("#vault-title", Input).value,
            self.query_one("#vault-pairs", TextArea).text,
            self._write_targets,
        )

    def _reset_confirmation(self) -> None:
        if self._busy or self._confirm_signature is None:
            return
        # Input/TextArea post their Changed message after the value changes. A
        # person can press save before that queued message is dispatched; compare
        # the actual fields so that stale delivery does not erase the confirmation
        # which was just shown for those exact values.
        if self._raw_signature() == self._confirm_signature:
            return
        self._confirm_signature = None
        self._update_save_label()

    def _update_save_label(self) -> None:
        save = self.query_one("#vault-save", Button)
        armed = self._confirm_signature is not None
        save.label = tr("vault.replace_add") if armed else tr("vault.review_add")
        save.variant = "warning" if armed else "primary"
        # Button.label refreshes its paint, not its auto-width. The longer
        # conflict-confirmation label must not be clipped to the old width.
        save.refresh(layout=True)

    def _update_pair_count(self) -> None:
        found = self.query("#vault-keys-count")
        if not found:
            return
        badge = found.first(Static)
        raw = self.query_one("#vault-pairs", TextArea).text
        if not raw.strip():
            badge.update("")
            return
        try:
            pairs = parse_pairs(raw)
        except PairParseError as exc:
            badge.update(f"[$warn]! {len(exc.issues)}[/]")
            return
        badge.update(f"[$ok]✓ {len(pairs)}[/]" if pairs else "")

    def on_text_area_changed(self, _event: TextArea.Changed) -> None:
        self._discard_armed = False
        self._update_pair_count()
        self._reset_confirmation()

    def on_input_changed(self, event: Input.Changed) -> None:
        self._discard_armed = False
        if event.input.id == "vault-service-query":
            if event.value.strip().casefold() != self._selected_service.casefold():
                self._selected_service = ""
            self._rebuild_services(event.value)
        self._reset_confirmation()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "vault-service-query":
            return
        event.stop()
        option_list = self.query_one("#vault-service-list", OptionList)
        index = option_list.highlighted
        if index is not None and index < len(self._visible_services):
            self._choose_service(self._visible_services[index])

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != "vault-service-list":
            return
        event.stop()
        if event.option.id:
            self._choose_service(event.option.id)

    # ------------------------------------------------------- destination picker
    def _update_destination_state(self) -> None:
        state = self.query_one("#vault-destination-state", Static)
        if not self._write_targets:
            state.update(f"[$warn]{tr('vault.no_destination')}[/]")
            state.tooltip = tr("vault.no_destination")
            return
        kinds = {descriptor.name: descriptor.remote for descriptor in self._descriptors}
        labels = [
            f"{_vault_display_name(name)} ({tr('vault.dest.remote') if kinds.get(name) else tr('vault.dest.local')})"
            for name in self._write_targets
        ]
        state.update(visual_markup(", ".join(labels)))
        state.tooltip = ", ".join(labels)

    def _pick_destinations(self) -> None:
        from .vault_targets import VaultTargetResult, VaultTargetScreen

        all_names = tuple(descriptor.name for descriptor in self._descriptors)
        current = None if self._write_targets == all_names else self._write_targets

        def finished(result: VaultTargetResult | None) -> None:
            if result is None:
                return
            self._write_targets = all_names if result.selected is None else result.selected
            self._update_destination_state()
            self._reset_confirmation()

        self.app.push_screen(
            VaultTargetScreen(
                self._descriptors,
                current,
                title=tr("vault.choose_title"),
                writable_only=True,
            ),
            finished,
        )

    def _selected_backends(self) -> list[vaults.Vault]:
        if self._vaults is None:
            return []
        remote_enabled = bool(
            self.app.globals.get("remote_vault", False)
            and self.app.globals.get("remote_vault_manual_add", True)
        )
        return self._vaults.enabled(
            use_local=True,
            use_remote=remote_enabled,
            local_names=self._write_targets,
            remote_names=self._write_targets,
            include_managed=False,
        )

    # ----------------------------------------------------------------- submit
    def action_save(self) -> None:
        if self._busy:
            return
        service = self._resolve_service()
        if not service:
            self._problem(tr("vault.need_service"))
            self.query_one("#vault-service-query", Input).focus()
            return
        title = self.query_one("#vault-title", Input).value.strip()
        try:
            pairs = parse_pairs(self.query_one("#vault-pairs", TextArea).text)
        except PairParseError as exc:
            lines = "\n".join(
                tr("vault.line_error", line=issue.line, reason=issue.reason)
                for issue in exc.issues[:6]
            )
            extra = len(exc.issues) - 6
            self._problem(lines + (f"\n{tr('vault.and_more', count=extra)}" if extra > 0 else ""))
            self.query_one("#vault-pairs", TextArea).focus()
            return
        if not pairs:
            self._problem(tr("vault.need_pairs"))
            self.query_one("#vault-pairs", TextArea).focus()
            return
        backends = self._selected_backends()
        if not backends and not self._wants_remote_unidl():
            self._problem(tr("vault.need_destination"))
            self.query_one("#vault-destination-choose", Button).focus()
            return

        conflicts: list[tuple[str, KeyConflict]] = []
        replace_names: list[str] = []
        new = 0
        existing = 0
        for backend in backends:
            if not isinstance(backend, vaults.LocalVault):
                continue
            try:
                preview = backend.vault.preview_pairs(pairs)
            except Exception as exc:  # noqa: BLE001 - another local DB may still be usable
                self._problem(tr("vault.inspect_failed", name=backend.name, error=_safe_error(exc)))
                return
            new += len(preview.new)
            existing += len(preview.existing)
            if preview.conflicts:
                replace_names.append(backend.name)
                conflicts.extend((backend.name, conflict) for conflict in preview.conflicts)
        signature = self._raw_signature()
        if conflicts and self._confirm_signature != signature:
            self._confirm_signature = signature
            self._show_conflicts(conflicts, new, existing)
            self._update_save_label()
            return

        self._set_busy(True)
        self._write(
            service,
            title,
            tuple(pairs),
            self._write_targets,
            tuple(replace_names),
        )

    def _show_conflicts(
        self,
        conflicts: list[tuple[str, KeyConflict]],
        new: int,
        existing: int,
    ) -> None:
        rows = [
            tr(
                "vault.conflict_header",
                new=new,
                existing=existing,
                conflicts=len(conflicts),
            )
        ]
        for backend, conflict in conflicts[:5]:
            old = ", ".join(_masked_key(key) for key in conflict.existing_keys)
            where = ", ".join(conflict.services) or tr("vault.unknown_service_label")
            rows.append(
                tr("vault.conflict_row", backend=backend, kid=conflict.kid, old=old, where=where)
            )
        if len(conflicts) > 5:
            rows.append(tr("vault.conflict_more", count=len(conflicts) - 5))
        rows.append(tr("vault.conflict_review"))
        self.query_one("#vault-validation", Static).update(Text("\n".join(rows)))
        self.query_one("#vault-validation", Static).set_class(True, "warning")
        self._reveal_validation()

    def _problem(self, message: str) -> None:
        status = self.query_one("#vault-validation", Static)
        status.update(Text(message))
        status.set_class(True, "error")
        status.set_class(False, "warning")
        self._reveal_validation()

    def _reveal_validation(self) -> None:
        status = self.query_one("#vault-validation", Static)
        status.display = True
        self.query_one("#vault-form-scroll", VerticalScroll).scroll_end(
            animate=False, x_axis=False,
        )

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        for selector in (
            "#vault-service-query",
            "#vault-service-list",
            "#vault-title",
            "#vault-pairs",
            "#vault-destination-choose",
            "#vault-save",
            "#vault-cancel",
        ):
            self.query_one(selector).disabled = busy
        if busy:
            status = self.query_one("#vault-validation", Static)
            status.update(tr("vault.writing"))
            status.set_class(False, "error")
            status.set_class(False, "warning")
            self._reveal_validation()

    def action_service_cursor(self, delta: int) -> None:
        if getattr(self.focused, "id", "") not in (
            "vault-service-query",
            "vault-service-list",
        ):
            return
        option_list = self.query_one("#vault-service-list", OptionList)
        count = len(self._visible_services)
        if not count:
            return
        current = option_list.highlighted
        if current is None:
            current = -1 if delta > 0 else count
        option_list.highlighted = max(0, min(count - 1, current + delta))

    @work(thread=True, exclusive=True)
    def _write(
        self,
        service: str,
        title: str,
        pairs: tuple[str, ...],
        targets: tuple[str, ...],
        replace_names: tuple[str, ...],
    ) -> None:
        try:
            reports: list[vaults.VaultWriteResult] = []
            selected = self._selected_backends()
            replace = {name.casefold() for name in replace_names}
            for backend in selected:
                if not isinstance(backend, vaults.LocalVault):
                    continue
                try:
                    result = backend.vault.add_many(
                        service,
                        pairs,
                        title=title or None,
                        source="manual",
                        origin="tui",
                        replace_conflicts=backend.name.casefold() in replace,
                    )
                except KeyConflictError:
                    reports.append(
                        vaults.VaultWriteResult(
                            backend.name,
                            remote=False,
                            error=tr("vault.changed_after"),
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - destinations are independent
                    reports.append(
                        vaults.VaultWriteResult(
                            backend.name,
                            remote=False,
                            error=str(exc),
                        )
                    )
                else:
                    reports.append(
                        vaults.VaultWriteResult(
                            backend.name,
                            remote=False,
                            added=result.added,
                            existing=result.existing,
                            replaced=result.replaced,
                        )
                    )
                finally:
                    backend.vault.close()
            if self._vaults is not None:
                remote_enabled = bool(
                    self.app.globals.get("remote_vault", False)
                    and self.app.globals.get("remote_vault_manual_add", True)
                )
                reports.extend(
                    self._vaults.add_pairs_report(
                        service,
                        pairs,
                        use_local=False,
                        use_remote=remote_enabled,
                        remote_names=targets,
                        include_managed=False,
                        title=title or None,
                        source="manual",
                        origin="tui",
                    )
                )
            if self._wants_remote_unidl(targets):
                remote_unidl = self._build_remote_unidl_vault()
                if remote_unidl is not None:
                    try:
                        count = remote_unidl.add_pairs(
                            service,
                            pairs,
                            title=title or None,
                            source="manual",
                            origin="tui",
                        )
                    except Exception as exc:  # noqa: BLE001 - destinations are independent
                        reports.append(
                            vaults.VaultWriteResult(
                                REMOTE_UNIDL_VAULT_NAME,
                                remote=True,
                                error=str(exc),
                            )
                        )
                    else:
                        reports.append(
                            vaults.VaultWriteResult(
                                REMOTE_UNIDL_VAULT_NAME,
                                remote=True,
                                added=count,
                            )
                        )
                    finally:
                        close_session = getattr(remote_unidl.session, "close", None)
                        if callable(close_session):
                            close_session()
            result = AddKeysResult(service, tuple(reports))
        except Exception as exc:  # noqa: BLE001 - the screen must survive a vault failure
            self.app.call_from_thread(self._failed, exc)
        else:
            self.app.call_from_thread(self._finished, result)
        finally:
            # The Textual worker is short-lived; do not leave its thread-local
            # SQLite handle for garbage collection to discover after shutdown.
            if self._vaults is not None:
                self._vaults.close()

    def _failed(self, exc: Exception) -> None:
        self._set_busy(False)
        self._problem(tr("vault.write_failed", error=_safe_error(exc)))
        pairs = self.query("#vault-pairs")
        if pairs:
            pairs.first(TextArea).focus()
        else:
            save_btn = self.query("#vault-save")
            if save_btn:
                save_btn.first(Button).focus()

    def _finished(self, result: AddKeysResult) -> None:
        self._set_busy(False)
        self.dismiss(result)

    # ---------------------------------------------------------------- controls
    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "vault-save":
            self.action_save()
        elif event.button.id == "vault-destination-choose":
            self._pick_destinations()
        elif event.button.id == "vault-cancel":
            self.action_cancel()

    def _has_unsaved_input(self) -> bool:
        pairs = self.query("#vault-pairs")
        title = self.query("#vault-title")
        pair_text = pairs.first(TextArea).text.strip() if pairs else ""
        title_text = title.first(Input).value.strip() if title else ""
        return bool((pair_text and pair_text != self.initial.strip()) or title_text)

    def action_cancel(self) -> None:
        if self._busy:
            self.notify(tr("vault.busy"), timeout=3)
            return
        if self._has_unsaved_input() and not self._discard_armed:
            self._discard_armed = True
            self.notify(
                tr("confirm.discard_unsaved", default="Unsaved changes — press Esc or Cancel again to discard"),
                severity="warning",
                timeout=4,
            )
            return
        if self.app.screen is self:
            self.dismiss(None)

    def go_back(self) -> bool:
        self.action_cancel()
        return True


__all__ = ["AddKeysResult", "AddKeysScreen"]
