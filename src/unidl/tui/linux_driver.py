"""Unix/macOS Textual driver compatibility shim.

Textual's stock ``LinuxDriver`` has two startup edge cases on macOS/Linux
terminals (notably iTerm2):

1. ``_enable_mouse_support`` sends ``?1000h`` / ``?1003h`` *before* ``?1006h``
   as four separate writes. A mouse movement in the tiny window before SGR mode
   takes effect produces legacy X10/VT200 raw-byte coordinates (``32 + col``),
   which are invalid UTF-8 whenever ``col >= 96`` (e.g. ``0x99`` at col 121).
2. ``run_input_thread`` uses ``getincrementaldecoder("utf-8")()`` with strict
   error handling, so a single stray non-UTF-8 byte (X10 mouse byte, truncated
   multi-byte sequence from startup probes, or 8-bit Meta key) crashes the
   entire application with ``UnicodeDecodeError``.

This driver enables ASCII SGR mouse encoding before tracking in one atomic
write, decodes stdin with ``errors="replace"``, and drops stray
``replacement_character`` key events so invalid bytes never crash or inject
garbage into text fields.
"""

from __future__ import annotations

import os
import selectors
from codecs import getincrementaldecoder

from textual import events
from textual._loop import loop_last
from textual._parser import ParseError
from textual._xterm_parser import XTermParser
from textual.drivers.linux_driver import LinuxDriver

# Enable ASCII coordinate formats (URXVT 1015, then SGR 1006 which overrides
# 1015 on modern terminals) *before* enabling tracking (1000/1003), all in one
# write so terminals never enter a temporary X10 raw-byte mouse state.
_MOUSE_ENABLE = "\x1b[?1015h\x1b[?1006h\x1b[?1000h\x1b[?1003h"
_MOUSE_DISABLE = "\x1b[?1003l\x1b[?1000l\x1b[?1016l\x1b[?1015l\x1b[?1006l"


def feed_decoded_events(
    parser: XTermParser,
    unicode_data: str,
) -> list[events.Event]:
    """Feed decoded text into ``parser``, filtering stray U+FFFD key events."""
    return [
        event
        for event in parser.feed(unicode_data)
        if not (isinstance(event, events.Key) and event.key == "replacement_character")
    ]


class UniDLLinuxDriver(LinuxDriver):
    """Linux/macOS driver with atomic SGR-first mouse setup and fault-tolerant UTF-8 decoding."""

    def _enable_mouse_support(self) -> None:
        if not self._mouse:
            return
        self.write(_MOUSE_ENABLE)
        self.flush()

    def _disable_mouse_support(self) -> None:
        if not self._mouse:
            return
        self.write(_MOUSE_DISABLE)
        self.flush()

    def run_input_thread(self) -> None:
        """Wait for input and dispatch events without crashing on invalid UTF-8 bytes."""
        selector = selectors.SelectSelector()
        selector.register(self.fileno, selectors.EVENT_READ)

        fileno = self.fileno
        EVENT_READ = selectors.EVENT_READ

        parser = XTermParser(self._debug)
        tick = parser.tick

        utf8_decoder = getincrementaldecoder("utf-8")(errors="replace").decode
        read = os.read
        eof_reached = False

        def process_selector_events(
            selector_events: list[tuple[selectors.SelectorKey, int]],
            final: bool = False,
        ) -> None:
            nonlocal eof_reached
            for last, (_selector_key, mask) in loop_last(selector_events):
                if mask & EVENT_READ:
                    try:
                        raw_bytes = read(fileno, 1024 * 4)
                    except OSError:
                        eof_reached = True
                        break
                    if not raw_bytes:
                        eof_reached = True
                        tail = utf8_decoder(b"", final=True)
                        if tail:
                            for event in feed_decoded_events(parser, tail):
                                self.process_message(event)
                        break
                    unicode_data = utf8_decoder(raw_bytes, final=final and last)
                    if not unicode_data:
                        continue
                    for event in feed_decoded_events(parser, unicode_data):
                        self.process_message(event)
            for event in tick():
                self.process_message(event)

        try:
            while not self.exit_event.is_set() and not eof_reached:
                process_selector_events(selector.select(0.1))
            if not eof_reached:
                tail = utf8_decoder(b"", final=True)
                if tail:
                    for event in feed_decoded_events(parser, tail):
                        self.process_message(event)
                for event in tick():
                    self.process_message(event)
            try:
                selector.unregister(self.fileno)
            except (KeyError, ValueError, OSError):
                pass
        finally:
            selector.close()
            try:
                for _event in parser.feed(""):
                    pass
            except (EOFError, ParseError):
                pass


__all__ = ["UniDLLinuxDriver", "feed_decoded_events"]
