"""Optional provider metadata: acquisition is independent from embedding."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass

from ..attachments import Attachment, normalize_attachments
from ..chapters import Chapter, normalize_chapters
from ..lyrics import Lyrics

_LOG = logging.getLogger(__name__)
_INVALID = (ValueError, TypeError, OverflowError, KeyError, AttributeError, IndexError, RecursionError)


def _rows(items, parse):
    if not isinstance(items, (tuple, list)):
        return
    for item in items:
        if isinstance(item, Mapping):
            try:
                yield parse(item)
            except _INVALID:
                _LOG.debug("Ignoring malformed optional metadata row")


@dataclass(frozen=True, slots=True)
class MetadataPolicy:
    chapters: bool = True
    attachments: bool = True

    @classmethod
    def for_service(cls, service):
        return cls(
            chapters=getattr(service, "fetch_chapters_enabled", lambda: True)(),
            attachments=getattr(service, "fetch_attachments_enabled", lambda: True)(),
        )

    def _chapters(self, items, title):
        if not self.chapters:
            return []
        seconds = getattr(title, "duration", None) or 0
        duration = round(seconds * 1000) if 0 < seconds < 1e12 and math.isfinite(seconds) else None
        return list(normalize_chapters(_rows(items, Chapter.from_document), duration_ms=duration))

    def read(self, doc, title):
        chapters = self._chapters(doc.get("chapters"), title)
        attachments = []
        if self.attachments:
            attachments = list(normalize_attachments(list(_rows(doc.get("attachments"), Attachment.from_document))))
        raw = doc.get("lyrics")
        lyrics = None
        if raw and isinstance(raw, Mapping):
            try:
                lyrics = Lyrics.from_document(dict(raw))
            except _INVALID:
                _LOG.debug("Ignoring malformed optional lyrics")
        return chapters, attachments, lyrics

    def update(self, playback, result):
        if playback.is_live:
            return
        chapters, attachments, lyrics = self.read(result, playback.title)
        if chapters:
            playback.chapters = chapters
        if attachments:
            playback.attachments = attachments
        if lyrics:
            playback.lyrics = lyrics
