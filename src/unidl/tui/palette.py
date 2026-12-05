"""Command palette.

With 152 services plus three tiers of settings, a searchable action list beats
memorising shortcuts and surfaces every shortcut and command behind
``Ctrl+P`` / ``?``.
"""

from __future__ import annotations

from functools import partial

from textual.command import DiscoveryHit, Hit, Hits, Provider

from ..core.i18n import tr


class UnidlCommands(Provider):
    """Services, global actions and settings, all searchable."""

    def _entry_specs(self) -> list[tuple[str, str, object, tuple[str, ...]]]:
        app = self.app
        current = app.theme_preference
        nxt = app.next_toggle_theme()
        entries: list[tuple[str, str, object, tuple[str, ...]]] = [
            (tr("palette.search"), tr("palette.search_help"), app.action_global_search, ()),
            (
                tr("palette.schedule", default="Scheduled downloads"),
                tr("palette.schedule_help", default="Manage timed downloads, upcoming radar, and background host"),
                app.action_open_schedule,
                ("schedule", "timer", "upcoming", "radar", "cron", "launchd"),
            ),
            (
                tr("palette.transfers", default="Transfers & history"),
                tr("palette.transfers_help", default="View active background downloads, transfer history, and media info"),
                app.action_open_transfers,
                ("tasks", "transfers", "history", "downloads", "active", "ctrl+j"),
            ),
            (
                tr("palette.add_keys"),
                tr("palette.add_keys_help"),
                app.action_add_keys,
                (),
            ),
            (tr("palette.settings"), tr("palette.settings_help"), app.action_global_settings, ()),
            (
                tr("notifications.title", default="Remote notifications"),
                tr("notifications.palette_help", default="Configure Telegram, Discord, Bark, ntfy, and webhook alerts"),
                app.action_open_notifications,
                ("notify", "notifications", "telegram", "discord", "bark", "ntfy", "webhook"),
            ),
            (
                tr("palette.shortcuts"),
                tr("palette.shortcuts_help"),
                partial(app.open_shortcuts, ignore_input_focus=True),
                ("?", "f1", "keys", "help", "hotkeys"),
            ),
            (
                tr("palette.theme"),
                tr(
                    "palette.theme_help",
                    current=tr(f"setting.theme.option.{current}", default=current),
                    following="",
                    next=tr(f"setting.theme.option.{nxt}", default=nxt),
                ),
                app.action_toggle_theme,
                (),
            ),
            (tr("palette.back"), tr("palette.back_help"), app.action_global_back, ()),
            (tr("palette.quit"), tr("palette.quit_help"), app.action_palette_quit, ()),
        ]
        if getattr(app, "dock_items", None) or getattr(app, "minimized_sessions", ()):
            entries.insert(
                0,
                (
                    tr("palette.restore_download", default="Restore background download"),
                    tr("palette.restore_download_help", default="Reopen the minimized download screen"),
                    app.action_restore_minimized_download,
                    ("minimize", "download", "background", "pip", "restore"),
                ),
            )
        has_fg = (
            app.has_foreground_session()
            if hasattr(app, "has_foreground_session")
            else app.has_active_session()
        )
        if not has_fg:
            for service in app.services:
                features = ", ".join(
                    name
                    for name, on in (
                        ("vod", service.SUPPORTS_URL),
                        ("live", service.SUPPORTS_LIVE),
                        ("search", service.SUPPORTS_SEARCH),
                    )
                    if on
                )
                keywords = tuple(
                    dict.fromkeys(
                        term
                        for term in (
                            service.ID,
                            service.tag(),
                            *(getattr(service, "ALIASES", ()) or ()),
                        )
                        if term
                    )
                )
                entries.append(
                    (
                        tr("palette.open", name=service.NAME),
                        f"{service.ID} · {features}",
                        partial(app.open_service, service),
                        keywords,
                    )
                )
        return entries

    def _entries(self) -> list[tuple[str, str, object]]:
        return [
            (title, help_text, runnable)
            for title, help_text, runnable, _keywords in self._entry_specs()
        ]

    async def discover(self) -> Hits:
        for title, help_text, runnable in self._entries():
            yield DiscoveryHit(title, runnable, help=help_text)

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for title, help_text, runnable, keywords in self._entry_specs():
            score = matcher.match(title)
            if keywords:
                score = max(score, *(matcher.match(term) for term in keywords))
            if score > 0:
                yield Hit(score, matcher.highlight(title), runnable, help=help_text)
