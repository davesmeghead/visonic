"""Panel activity: one entry per panel event for the panel activity event entity.

A change of panel state is reported twice: once from the status message with no source ("System"),
and once as a panel event that names the fob, user or keypad. The two arrive in either order and an
automatic bypass can land between them. The visonic_alarm_panel_state bus event still carries both,
as it always has; this merges them for the event entity only.
"""

import time
from collections.abc import Callable
from datetime import datetime
from functools import partial
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import CALLBACK_TYPE
from homeassistant.helpers.event import async_call_later

from ..const import PE_EVENT_CODE, PE_SOURCE_TYPE

# A status copy is held this long. If a named event of the same kind arrives in that time only the
# named one is recorded; a status copy that follows a named one within this time is dropped.
SYSTEM_SOURCE_HOLD = 3.0

# Status copy event code -> the named event codes that report the same change. pyvisonic makes
# status copies for these four only; every other "System" event (AC fail, panel tamper...) is real.
STATE_COPY_MATCHES: dict[int, frozenset[int]] = {
    0x51: frozenset({0x51, 0x53}),        # Armed Home: also Quick Armed Home
    0x52: frozenset({0x52, 0x54, 0x59}),  # Armed Away: also Quick Armed Away, Force Arm
    0x55: frozenset({0x55, 0x25}),        # Disarmed: also Disarm Latchkey
    0x61: frozenset({0x61}),              # Installer Programming
}

# Events the panel sends as part of arming, between the status copy and the named event. They may
# pass a held copy; any other event releases the held copies first so the order of events is kept.
PASSES_HELD_COPY: frozenset[int] = frozenset({0x5C})  # Bypass (zones bypassed automatically on arming)


class PanelActivityMerger:
    """Merge status copies with named events; call add() from the event loop."""

    def __init__(self, hass: HomeAssistant, send: Callable[[dict[str, Any]], None]) -> None:
        """Send each merged event to send()."""
        self._hass = hass
        self._send = send
        self._held: dict[int, tuple[dict[str, Any], CALLBACK_TYPE]] = {}  # code -> (event, cancel)
        self._named_sent_at: dict[int, float] = {}  # code -> time.monotonic()

    @callback
    def add(self, data: dict[str, Any]) -> None:
        """Add one panel event."""
        code = data.get(PE_EVENT_CODE)
        now = time.monotonic()
        if data.get(PE_SOURCE_TYPE) == "system" and code in STATE_COPY_MATCHES:
            matches = STATE_COPY_MATCHES[code]
            if any(now - self._named_sent_at.get(c, -SYSTEM_SOURCE_HOLD) < SYSTEM_SOURCE_HOLD for c in matches):
                return  # the named event has already been recorded
            if code in self._held:
                self.flush()  # an older copy of the same kind never matched: send it, in order
            cancel = async_call_later(self._hass, SYSTEM_SOURCE_HOLD, partial(self._release, code))
            self._held[code] = (data, cancel)
            return
        for held in [h for h, matches in STATE_COPY_MATCHES.items() if code in matches and h in self._held]:
            self._held.pop(held)[1]()  # this event names the source of the held copy
        if code not in PASSES_HELD_COPY:
            self.flush()
        if data.get(PE_SOURCE_TYPE) != "system":
            self._named_sent_at[code] = now
        self._send(data)

    @callback
    def flush(self) -> None:
        """Send every held status copy, oldest first."""
        for code in list(self._held):
            data, cancel = self._held.pop(code)
            cancel()
            self._send(data)

    async def _release(self, code: int, _now: datetime | None = None) -> None:
        """No named event arrived in time: send the held status copy."""
        if (held := self._held.pop(code, None)) is not None:
            self._send(held[0])
