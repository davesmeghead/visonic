"""Panel configuration engine: verified reads and writes, enrol and remove.

Two ways to the panel, both over a ``PanelLink`` that is opened for one attempt and closed
again, so the stream is never held:

**Session-less B0 index / table requests** (preferred, proven with two other masters on the
line). ``B0 01 35`` / ``B0 01 42`` read and ``B0 00 35`` / ``B0 00 42`` write a setting by
its index, need no login and cause no installer-programming event. The panel ACKs them with
``0D 02 43 BA 0A`` and answers a read with a ``B0 03`` reply. Other masters poll the same
way all the time, so a reply only counts when command AND index / table (and for a table
the range) are the ones asked for. ``maps/b0_index_<map file>`` lists the settings that have
a proven index.

**Download session** for everything else: wait for 1.0 s of silence, login ``0D 09``, the 3C
within 2 s, exactly ONE command sent straight after it, its reply, logout ``0D 0F``. The
session dies silently when another master talks, and a command sent outside a session is
ACKed with ``0D 02 43 BA 0A`` and ignored. So:

* a read counts when a 3F with the same address and length arrives;
* a 3D write counts when the session ACK ``0D 02 FD 0A`` arrives, and is then read back;
* enrol, delete and partition (B0 with the download code) are judged by reading back what
  they should have changed, not by the form of the ACK: the contract says the session ACK,
  the first live logs show ``0D 02 43 BA 0A`` for commands that worked. An attempt whose
  effect is missing was ignored and is sent again.

A failed attempt ends with a logout and a closed link, then a random wait (3 to 8 s for a
session, 2 to 5 s for B0) before the next one; after 4 attempts ``PanelBusy`` is raised.
``0D 08`` means the panel refused (armed, or a wrong download code): ``PanelDenied`` at
once, no retry. ``B0 03 06`` means busy: retry.

Safety rules kept here:

* one operation at a time (``asyncio.Lock``), and with a ``session_guard`` every single
  attempt runs inside it while the waits between attempts do not;
* codes never leave: no sensitive setting is read, written or returned unless the caller
  says ``allow_sensitive=True``, batches never include a sensitive byte, the B0 indexes that
  hold codes are refused outright, and frames are logged through ``frames.redact``;
* the download code is kept in memory only: given by the caller (the code pyvisonic holds), or
  read once through B0 index 0x0F. It is never read from EEPROM 0x20E in a download session:
  that reply would cross the shared line in clear;
* every write is read back.

Standard library only. No Home Assistant imports, no pyvisonic imports.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import random
import re
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

from . import frames
from .settings_map import MapChainError, Setting, SettingsMap, map_filename
from .transport import PanelLink

_LOGGER = logging.getLogger(__name__)

DOWNLOAD_CODE_ADDR = 0x20E  # 2 bytes, sent in this order in every B0 write, enrol and delete
RECORD_SIZE = 10  # device record: RF id (4, LE), +5 device class, +9 enrol state in bits 0..1
ID_MASK = 0x1FFF  # the last four digits of an enrolment ID are the low 13 bits of the RF id
MAX_GAP = 16  # bytes two settings may be apart and still share one read
STATE_ENROLLED = 1
STATE_PRE_ENROLLED = 2  # in the record until the device itself joins

# settings map device kind -> kind name in frames.DEVICE_TYPES / frames.PARTITION_TABLES
DEVICE_KINDS: dict[str, str] = {
    "zone": "sensor",
    "keyfob": "keyfob",
    "keypad": "keypad",
    "siren": "siren",
    "pendant": "pendant",
}

# B0 setting indexes (and table ids) that hold a code, a password or a key (the index numbers
# of code settings): user codes 0x08 and 0xE5, download 0x0F, installer 0x54,
# master installer 0x55, guard 0x56, installer UL/DL 0xAA, repository / GPRS / Wi-Fi
# passwords, SIM PIN, encryption keys, 2WV and ring back codes. Never read or written here.
SENSITIVE_INDEXES = frozenset(
    {0x08, 0x0F, 0x1F, 0x3F, 0x40, 0x54, 0x55, 0x56, 0x82, 0x83, 0x9F, 0xA2, 0xAA, 0xE5, 0x11D, 0x13D}
)

ENROL_NOTE = (
    "The device is pre-enrolled. It joins the panel when it is triggered: press its enrol "
    "button, or take the battery out and put it back."
)

_ENROL_ID = re.compile(r"(\d{3})-?(\d{4})")
_RECORD_FIELD = re.compile(r"_(RFID|ENROLLED|SUBTYPE)$")  # device record: changed by enrol and remove only
_ZONE_BASICS = (("zone_type", "EE_ZONE_TYPE"), ("location", "EE_ZONE_DESCRIPT"), ("chime", "EE_ZONE_CHIME"))


class PanelConfigError(Exception):
    """Base class of everything this engine raises on its own account."""


class PanelBusy(PanelConfigError):
    """No attempt got through: the line or the panel was busy every time."""


class PanelDenied(PanelConfigError):
    """The panel answered ``0D 08``: it is armed, or the download code is wrong."""


class VerifyFailed(PanelConfigError):
    """The panel does not hold what was written."""


class SensitiveWrite(PanelConfigError):
    """A write that touches a code or another secret, without ``allow_sensitive=True``."""


class SensitiveRead(PanelConfigError):
    """A read that touches a code or another secret, without ``allow_sensitive=True``."""


class UnmappedWrite(PanelConfigError):
    """A raw write to bytes no entry of the settings map describes."""


class UnknownSetting(PanelConfigError):
    """The settings map has no such key."""


class UnknownPanel(PanelConfigError):
    """There is no settings map for this panel type and revision."""


class ZoneOccupied(PanelConfigError):
    """The zone already holds a device."""


class AttemptBusy(PanelConfigError):
    """Raised by a ``session_guard`` on entry when the line is not free for this one attempt.

    Unlike any other exception from the guard it does not end the operation: the attempt counts
    as failed (nothing was sent) and the next one follows after the usual backoff. When every
    attempt meets it the operation ends in ``PanelBusy``.
    """


def _serial(method: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Run a public method under the engine lock: one operation at a time, start to end."""

    @functools.wraps(method)
    async def run(self: PanelConfigEngine, *args: Any, **kwargs: Any) -> Any:
        async with self._lock:
            return await method(self, *args, **kwargs)

    return run


def _is(ftype: int) -> Callable[[bytes], bool]:
    return lambda frame: frames.frame_type(frame) == ftype


def _login_answer(frame: bytes) -> bool:
    return frames.frame_type(frame) in (frames.T_INFO, frames.T_DENIED, frames.T_RETRY)


def _session_over(frame: bytes) -> bool:
    """Frames that end an attempt inside a session without being the wanted reply."""
    return (
        frames.frame_type(frame) in (frames.T_DENIED, frames.T_RETRY, frames.T_EXIT)
        or frames.is_busy(frame)
        or frames.is_normal_ack(frame)
    )


def _session_over_shared(frame: bytes) -> bool:
    """As ``_session_over`` for a line shared with other masters (pyvisonic, the cloud bridge).

    The panel sends normal-mode ACKs (0d 02 43 ba 0a) and B0 busy frames for THEIR requests
    all the time, so those are not taken as ours: a command the panel ignored times out.
    """
    return frames.frame_type(frame) in (frames.T_DENIED, frames.T_RETRY, frames.T_EXIT)


def _why(frame: bytes) -> str:
    if frames.is_busy(frame):
        return "the panel is busy (B0 03 06)"
    if frames.is_normal_ack(frame):
        return "the panel was not in a session and ignored the command"
    return {
        frames.T_RETRY: "the panel blocked the download (0x25)",
        frames.T_EXIT: "the panel ended the session",
    }.get(frames.frame_type(frame), f"unexpected frame type 0x{frames.frame_type(frame):02x}")


class PanelConfigEngine:
    """Reads and changes the configuration of one panel. See the module docstring for the rules.

    ``download_code``: the 2 bytes as stored at EEPROM 0x20E, 0x20F. When not given (here or
    with ``set_download_code``) they are read once through B0 index 0x0F (no session); there
    is no other fallback.

    ``panel``: ``(panel type, revision)`` when the caller already knows it. ``identify`` then
    needs no login, so the session-less B0 path also works on a panel that refuses a login
    (an armed one).

    ``session_guard``: a zero-argument callable that returns an async context manager.
    Every attempt (login to logout, or one B0 request and its reply) runs inside
    ``async with session_guard():``; the waits between attempts are outside it. What its
    ``__aenter__`` raises ends the operation and is passed on, except ``AttemptBusy``, which
    counts as one failed attempt.

    ``settle``: an optional zero-argument coroutine function awaited before every attempt,
    after the ``session_gap`` wait and before the link is opened (the caller waits there for
    the panel to read as idle again after one of our own sessions, with no link open).

    ``progress(done, total, what)`` is called after each read of a multi-read operation.
    ``sleep`` and ``uniform`` are the backoff clock and dice (tests replace them). ``sleep``
    also waits out ``session_gap``, measured on ``clock`` (seconds, monotonic; the event loop's
    clock when not given), so a test can run the production gap without real waiting. The
    ``command_delay`` inside a session is waited with ``command_sleep`` (real time unless a
    test gives its own). The
    timing arguments are the proven values; change them only in tests. With them one attempt
    holds the guard for well under a second when all goes well and for about 5 s at worst
    (1 s line check, 2 s for the 3C, 2 s for the reply), 3 s for a B0 request.
    """

    def __init__(
        self,
        host: str,
        port: int,
        *,
        map_dir: str | Path,
        download_code: bytes | None = None,
        session_guard: Callable[[], Any] | None = None,
        panel: tuple[int, int] | None = None,
        logger: logging.Logger | None = None,
        progress: Callable[[int, int, str], None] | None = None,
        use_b0: bool = True,
        trust_unverified_index: bool = False,
        max_attempts: int = 4,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
        clock: Callable[[], float] | None = None,
        idle_quiet: float = 1.0,
        session_gap: float = 0.0,
        command_delay: float = 0.0,
        command_sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        settle: Callable[[], Awaitable[Any]] | None = None,
        identify_by_index: bool = False,
        shared_line: bool = False,
        idle_timeout: float = 15.0,
        login_timeout: float = 2.0,
        reply_timeout: float = 2.0,
        backoff: tuple[float, float] = (3.0, 8.0),
        b0_quiet: float = 0.3,
        b0_idle_timeout: float = 5.0,
        b0_timeout: float = 3.0,
        b0_backoff: tuple[float, float] = (2.0, 5.0),
        connect_timeout: float = 5.0,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._map_dir = Path(map_dir)
        self._guard_factory = session_guard
        self._session_gap = float(session_gap)
        self._command_delay = float(command_delay)
        self._command_sleep = command_sleep
        self._settle = settle
        self._identify_by_index = bool(identify_by_index)
        self._session_over = _session_over_shared if shared_line else _session_over
        self._last_session_end: float | None = None
        self._log = logger or _LOGGER
        self._progress = progress
        self._use_b0 = use_b0
        self._trust_unverified = trust_unverified_index
        self._max_attempts = max(1, int(max_attempts))
        self._sleep = sleep
        self._uniform = uniform
        self._clock = clock if clock is not None else (lambda: asyncio.get_running_loop().time())
        self._idle_quiet = idle_quiet
        self._idle_timeout = idle_timeout
        self._login_timeout = login_timeout
        self._reply_timeout = reply_timeout
        self._backoff = backoff
        self._b0_quiet = b0_quiet
        self._b0_idle_timeout = b0_idle_timeout
        self._b0_timeout = b0_timeout
        self._b0_backoff = b0_backoff
        self._connect_timeout = connect_timeout

        self._lock = asyncio.Lock()
        self._dc: bytes | None = None
        if download_code is not None:
            self.set_download_code(download_code)
        self._panel: tuple[int, int] | None = None if panel is None else (int(panel[0]), int(panel[1]))
        self._map: SettingsMap | None = None
        self._index: dict[str, dict[str, Any]] = {}
        self.stats: dict[str, Any] = {"sessions": 0, "b0_requests": 0, "b0_writes": 0, "retries": 0, "last_error": None}

    # ------------------------------------------------------------------ small things

    @property
    def panel(self) -> tuple[int, int] | None:
        """``(panel type, revision)`` once ``identify`` has run."""
        return self._panel

    @property
    def settings_map(self) -> SettingsMap | None:
        """The settings map of the panel once ``identify`` has run."""
        return self._map

    def set_download_code(self, download_code: bytes) -> None:
        """Give the 2 download code bytes (as stored at 0x20E, 0x20F). Kept in memory only."""
        if not isinstance(download_code, (bytes, bytearray, memoryview)) or len(download_code) != 2:
            raise ValueError("download code must be exactly 2 bytes")  # never quote the value
        self._dc = bytes(download_code)

    @property
    def session_count(self) -> int:
        """How many download sessions (logins) this engine has opened."""
        return int(self.stats["sessions"])

    def seconds_since_session(self) -> float | None:
        """Seconds since our last download session ended, None if there was none.

        Measured on the engine's own clock, so a caller never mixes two clocks.
        """
        if self._last_session_end is None:
            return None
        return max(0.0, self._clock() - self._last_session_end)

    def needs_session(self, setting: Setting) -> bool:
        """True when reading this setting takes a download session (no proven B0 index).

        Before ``identify`` the index map is not loaded, so every setting counts as needing one.
        """
        if self._map is None:
            return True
        return self._route(setting) is None

    def plan_reads(self, settings: Iterable[Setting], merge_gap: int = MAX_GAP) -> list[tuple[int, int]]:
        """The raw reads ``(address, count)`` that a session read of these settings would make.

        Only the settings without a proven B0 index count. Needs ``identify`` first.
        """
        if self._map is None:
            raise UnknownPanel("identify the panel first")
        return self._plan([s for s in settings if self._route(s) is None], merge_gap)

    async def close(self) -> None:
        """Forget the download code. Links are per attempt, so nothing else is held."""
        self._dc = None

    def _link(self) -> PanelLink:
        # Until the map is known every EEPROM byte is masked in the frame log.
        ranges = None
        if self._map is not None:
            ranges = [*self._map.sensitive_ranges(), (DOWNLOAD_CODE_ADDR, DOWNLOAD_CODE_ADDR + 2)]
        return PanelLink(self._host, self._port, logger=self._log, sensitive_ranges=ranges)

    def _guard(self) -> Any:
        return self._guard_factory() if self._guard_factory is not None else contextlib.nullcontext()

    async def _enter_guard(self, stack: contextlib.AsyncExitStack, what: str) -> bool:
        """Enter the session guard on ``stack``. False (a failed attempt) when it says ``AttemptBusy``."""
        try:
            await stack.enter_async_context(self._guard())
        except AttemptBusy as exc:
            self._failed(what, f"the line is not free: {exc}")
            return False
        return True

    async def _before_attempt(self) -> None:
        """The waits before an attempt, with no link open and no guard held."""
        await self._after_session()
        if self._settle is not None:
            await self._settle()

    def _failed(self, what: str, why: str) -> None:
        """Note a failed attempt. ``what`` and ``why`` never carry setting values."""
        self.stats["last_error"] = f"{what}: {why}"
        self._log.debug("panel_config engine: %s: attempt failed: %s", what, why)

    def _tick(self, done: int, total: int, what: str) -> None:
        if self._progress is not None:
            try:
                self._progress(done, total, what)
            except Exception:  # noqa: BLE001 - a faulty callback must not stop a read
                self._log.exception("panel_config engine: progress callback failed")

    # ------------------------------------------------------------------ attempts

    async def _retrying(
        self,
        what: str,
        attempt: Callable[[], Awaitable[Any]],
        backoff: tuple[float, float],
        attempts: int | None = None,
    ) -> Any:
        """Run ``attempt`` until it returns something other than None; wait between attempts.

        A lost or refused TCP connection counts as a failed attempt. Anything else an attempt
        raises (``PanelDenied``, what the session guard raised, a cancellation) ends the
        operation at once.
        """
        link_error: ConnectionError | None = None
        tries = self._max_attempts if attempts is None else max(1, int(attempts))
        for number in range(tries):
            if number:
                self.stats["retries"] += 1
                await self._sleep(self._uniform(*backoff))
            try:
                result = await attempt()
            except ConnectionError as exc:
                link_error = exc
                self._failed(what, f"link: {exc}")
                continue
            link_error = None
            if result is not None:
                return result
        if link_error is not None:
            raise link_error
        raise PanelBusy(f"{what}: gave up after {tries} attempt(s) ({self.stats['last_error']})")

    async def _session(
        self, what: str, command: bytes | None, wanted: Callable[[bytes], bool]
    ) -> tuple[bool, bytes | None]:
        """One attempt at one download session: login, ONE command, logout.

        Returns ``(sent, reply)``: whether the command went out, and the frame ``wanted``
        accepted (None when the attempt failed). With no command the 3C is the reply.
        """
        # The real panel answers a login that follows another session too closely with a 3C whose
        # status byte is 07 and then ignores the command (seen live): keep sessions apart.
        await self._before_attempt()
        link = self._link()
        try:
            await link.open(self._connect_timeout)
            if not await link.wait_idle(self._idle_quiet, self._idle_timeout):
                return False, self._failed(what, "the line was never idle")
            async with contextlib.AsyncExitStack() as stack:
                if not await self._enter_guard(stack, what):
                    return False, None
                # the guard may have made us wait: the line must still be quiet
                if not await link.wait_idle(self._idle_quiet, self._idle_quiet):
                    return False, self._failed(what, "the line was not idle")
                self.stats["sessions"] += 1
                try:
                    await link.send(frames.LOGIN)
                    info = await link.expect(_login_answer, self._login_timeout)
                    if info is None:
                        return False, self._failed(what, "no 3C after the login")
                    if frames.frame_type(info) == frames.T_DENIED:
                        raise PanelDenied(f"{what}: the panel refused the login (0x08): it is armed or busy")
                    if frames.frame_type(info) == frames.T_RETRY:
                        return False, self._failed(what, "the panel blocked the login (0x25)")
                    if command is None:
                        return False, info
                    if len(info) > 9 and info[9] != 0x00:
                        # 0d 3c fd 0a 00 00 3f 08 01 07 ..: logged in but not ready, reads go unanswered
                        return False, self._failed(what, f"the panel is not ready for a session (3C status {info[9]:02x})")
                    if self._command_delay > 0:
                        # Not in the same instant as the 3C: we and pyvisonic are both ACKing it,
                        # and the real panel drops a command that arrives glued to those ACKs
                        # (seen live: login answered, read sent 0 ms later, no reply, four times).
                        await self._command_sleep(self._command_delay)
                    await link.send(command)  # soon after the 3C: the session is short
                    reply = await link.expect(lambda f: wanted(f) or self._session_over(f), self._reply_timeout)
                    if reply is None:
                        return True, self._failed(what, "no reply to the command")
                    if wanted(reply):
                        return True, reply
                    if frames.frame_type(reply) == frames.T_DENIED:
                        raise PanelDenied(f"{what}: the panel refused the command (0x08)")
                    return True, self._failed(what, _why(reply))
                finally:
                    self._last_session_end = self._clock()
                    with contextlib.suppress(ConnectionError):
                        await link.send(frames.LOGOUT)
        finally:
            await link.close()

    async def _after_session(self) -> None:
        """Wait until ``session_gap`` seconds have passed since our last download session ended.

        For some seconds after a session the panel is in installer programming: it refuses
        another login (3C status 07) and answers B0 requests with busy. Called with no lock held.
        """
        if self._last_session_end is not None and self._session_gap > 0:
            wait = self._session_gap - (self._clock() - self._last_session_end)
            if wait > 0:
                await self._sleep(wait)

    async def _command(
        self, what: str, command: bytes | None, wanted: Callable[[bytes], bool], attempts: int | None = None
    ) -> bytes:
        """A session command whose reply proves it worked (read, login only)."""

        async def attempt() -> bytes | None:
            return (await self._session(what, command, wanted))[1]

        return await self._retrying(what, attempt, self._backoff, attempts)

    async def _device_command(self, what: str, command: bytes, done: Callable[[], Awaitable[Any]]) -> Any:
        """Enrol, delete or partition: sent in a session, judged by ``done()`` (a read-back).

        ``done`` returns something true when the panel shows the effect. It makes ONE attempt
        at its read-back (this loop owns the retries); a read-back that does not get through
        counts as a failed attempt whose outcome is unknown. An ACK without the
        effect means the panel ignored the command, so it is sent again. When an attempt
        broke off without a known end (the link dropped), the next one looks first and only
        sends again if the effect is still missing: an enrol is not sent twice.
        """
        in_session = False
        unsure = False

        async def attempt() -> Any:
            nonlocal in_session, unsure
            if unsure:
                try:
                    result = await done()
                except PanelBusy:  # still not known: never send again blind
                    return self._failed(what, "could not look whether the panel shows the effect")
                if result:
                    return result
            unsure = True
            sent, reply = await self._session(what, command, frames.is_ack)
            if not sent:
                unsure = False
                return None
            try:
                result = await done()
            except PanelBusy:  # the read-back (one attempt) did not get through: look first next time
                return self._failed(what, "the read-back did not get through")
            unsure = False
            if result:
                return result
            in_session = in_session or (reply is not None and frames.is_session_ack(reply))
            return self._failed(what, "the panel shows no effect of the command")

        try:
            return await self._retrying(what, attempt, self._backoff)
        except PanelBusy:
            if in_session:
                raise VerifyFailed(f"{what}: the panel acknowledged it but shows no effect") from None
            raise

    async def _b0(self, what: str, request: bytes, wanted: Callable[[bytes], bool]) -> bytes | None:
        """One session-less attempt: one B0 frame out, the frame ``wanted`` accepts back (or None)."""
        await self._before_attempt()
        link = self._link()
        try:
            await link.open(self._connect_timeout)
            if not await link.wait_idle(self._b0_quiet, self._b0_idle_timeout):
                return self._failed(what, "the line was never idle")
            async with contextlib.AsyncExitStack() as stack:
                if not await self._enter_guard(stack, what):
                    return None
                # the guard may have made us wait: the line must still be quiet
                if not await link.wait_idle(self._b0_quiet, self._b0_quiet):
                    return self._failed(what, "the line was not idle")
                self.stats["b0_requests"] += 1
                if request[2] in (frames.B0_WRITE, frames.B0_DELETE):
                    self.stats["b0_writes"] += 1
                await link.send(request)
                reply = await link.expect(
                    lambda f: wanted(f) or frames.is_busy(f) or frames.frame_type(f) == frames.T_DENIED,
                    self._b0_timeout,
                )
        finally:
            await link.close()
        if reply is None:
            return self._failed(what, "no reply")
        if wanted(reply):
            return reply
        if frames.is_busy(reply):
            return self._failed(what, "the panel is busy (B0 03 06)")
        raise PanelDenied(f"{what}: the panel refused the request (0x08)")

    async def _b0_write(
        self, what: str, request: bytes, read_back: Callable[[], Awaitable[bytes]], value: bytes
    ) -> None:
        """A B0 write: ACKed (any ACK: the line is shared), then read back. Sent again on a mismatch."""
        differs = False

        async def attempt() -> bool | None:
            nonlocal differs
            if await self._b0(what, request, frames.is_ack) is None:
                return None
            try:
                got = await read_back()  # one attempt: this loop owns the retries
            except PanelBusy:
                return self._failed(what, "the read-back did not get through")
            if got == value:
                return True
            differs = True
            return self._failed(what, "the read-back differs")

        try:
            await self._retrying(what, attempt, self._b0_backoff)
        except PanelBusy:
            if differs:
                raise VerifyFailed(f"{what}: the panel does not hold the written value") from None
            raise

    # ------------------------------------------------------------------ raw EEPROM

    async def _read(self, addr: int, n: int, attempts: int | None = None) -> bytes:
        """Raw read: one session per chunk of at most 0xB0 bytes (``attempts`` per chunk)."""
        if n < 1 or addr < 0 or addr + n > 0x10000:
            raise ValueError("a read needs at least 1 byte inside 0x0000..0xFFFF")
        out = bytearray()
        while len(out) < n:
            start, count = addr + len(out), min(n - len(out), frames.MAX_BLOCK)

            def ours(frame: bytes, start: int = start, count: int = count) -> bool:
                # another master may be reading too: only our address and length count
                if frames.frame_type(frame) != frames.T_DATA:
                    return False
                try:
                    got, data = frames.parse_3f(frame)
                except ValueError:
                    return False
                return got == start and len(data) == count

            reply = await self._command(f"read 0x{start:04X}+{count}", frames.read_req(start, count), ours, attempts)
            out += frames.parse_3f(reply)[1]
        return bytes(out)

    async def _write(self, addr: int, data: bytes) -> None:
        """Raw write in a session (the session ACK ``0D 02 FD 0A`` is required), then a read-back.

        One loop owns the retries: an attempt is the write (until it is ACKed, never again
        after) and then ONE read-back session. A read-back that does not get through is tried
        again by the next attempt; one that differs raises ``VerifyFailed``.
        """
        what = f"write 0x{addr:04X}+{len(data)}"
        request = frames.write_req(addr, data)
        acked = False

        async def attempt() -> bool | None:
            nonlocal acked
            if not acked:
                if (await self._session(what, request, frames.is_session_ack))[1] is None:
                    return None
                acked = True
            try:
                got = await self._read(addr, len(data), attempts=1)
            except PanelBusy:
                return self._failed(what, "the read-back did not get through")
            if got != data:
                raise VerifyFailed(f"{what}: the panel does not hold the written bytes")
            return True

        await self._retrying(what, attempt, self._backoff)

    @_serial
    async def read(self, addr: int, n: int, *, allow_sensitive: bool = False) -> bytes:
        """Read ``n`` EEPROM bytes at ``addr``. Refuses the sensitive ranges of the map."""
        if not allow_sensitive and (await self._ensure()).is_sensitive(addr, n):
            raise SensitiveRead(f"0x{addr:04X}+{n} holds a code or another secret")
        return await self._read(addr, n)

    @_serial
    async def write(
        self, addr: int, data: bytes, *, allow_sensitive: bool = False, allow_unmapped: bool = False
    ) -> None:
        """Write EEPROM bytes and read them back (``VerifyFailed`` when they differ).

        Refuses sensitive ranges (``SensitiveWrite``) and bytes that no map entry describes
        (``UnmappedWrite``) unless told otherwise.
        """
        m = await self._ensure()
        data = bytes(data)
        frames.write_req(addr, data)  # argument check only
        if not allow_sensitive and m.is_sensitive(addr, len(data)):
            raise SensitiveWrite(f"0x{addr:04X}+{len(data)} holds a code or another secret")
        if not allow_unmapped and not all(m.by_addr(a) for a in range(addr, addr + len(data))):
            raise UnmappedWrite(f"0x{addr:04X}+{len(data)} is not fully described by the settings map")
        await self._write(addr, data)
        if addr < DOWNLOAD_CODE_ADDR + 2 and addr + len(data) > DOWNLOAD_CODE_ADDR:
            self._dc = None  # the code itself was changed: read it again when it is next needed

    async def _download_code(self) -> bytes:
        """The download code: given by the caller, or read once through B0 index 0x0F. Never logged.

        There is deliberately no fallback to a raw read of EEPROM 0x20E in a download session:
        on the shared line that reply would reach every other listener in clear.

        Byte order: the two bytes go into B0 frames exactly as index 0x0F answers them (and as
        pyvisonic's hex string spells them). That this is the order the panel checks is NOT
        verified on a real panel.
        """
        if self._dc is None:
            if not self._use_b0:
                raise PanelConfigError("no download code was given and the B0 path is switched off")
            # index 0x0F (IND_DOWNLOAD_CODE) holds the same two bytes as EEPROM 0x20E and is
            # read without a download session (proven live). Its reply is masked in logs.
            _, value = await self._index_read(0x0F)  # PanelBusy ends the operation
            if len(value) != 2:
                raise PanelConfigError("the panel did not answer the download code index in the expected form")
            self._dc = bytes(value)
        return self._dc

    # ------------------------------------------------------------------ B0 index / table

    @staticmethod
    def _check_index(index: int, error: type[PanelConfigError]) -> None:
        if index in SENSITIVE_INDEXES:
            raise error(f"index 0x{index:X} holds a code or another secret")

    async def _index_read(self, idx: int, attempts: int | None = None) -> tuple[int, bytes]:
        def ours(frame: bytes) -> bool:
            found = frames.parse_index_reply(frame)
            return found is not None and found[0] == idx

        reply = await self._retrying(
            f"index 0x{idx:X} read",
            lambda: self._b0(f"index 0x{idx:X} read", frames.index_read_req(idx), ours),
            self._b0_backoff,
            attempts,
        )
        _, dtype, value = frames.parse_index_reply(reply)  # type: ignore[misc]
        return dtype, value

    async def _table_read(self, tbl: int, first: int, last: int, attempts: int | None = None) -> frames.TableReply:
        want = last - first + 1

        def ours(frame: bytes) -> bool:
            # other masters read whole tables: table, start and count must all be ours
            found = frames.parse_table_reply(frame)
            return (
                found is not None
                and found.table == tbl
                and found.first == first
                and (found.count == want or (found.count < want and first + found.count == found.total))
            )

        what = f"table 0x{tbl:X} read {first}..{last}"
        request = frames.table_read_req(tbl, first, last)
        reply = await self._retrying(what, lambda: self._b0(what, request, ours), self._b0_backoff, attempts)
        return frames.parse_table_reply(reply)  # type: ignore[return-value]

    async def _index_write(self, idx: int, value: bytes) -> None:
        async def read_back() -> bytes:
            return (await self._index_read(idx, attempts=1))[1]

        request = frames.index_write_req(await self._download_code(), idx, value)
        await self._b0_write(f"index 0x{idx:X} write", request, read_back, value)

    async def _table_write(self, tbl: int, element: int, value: bytes) -> None:
        async def read_back() -> bytes:
            return (await self._table_read(tbl, element, element, attempts=1)).values

        request = frames.table_write_req(await self._download_code(), tbl, element, value)
        await self._b0_write(f"table 0x{tbl:X} element {element} write", request, read_back, value)

    @_serial
    async def index_read(self, idx: int) -> tuple[int, bytes]:
        """Read settings index ``idx`` without a session: ``(dtype, value bytes)``."""
        self._check_index(idx, SensitiveRead)
        return await self._index_read(idx)

    b0_read_index = index_read

    @_serial
    async def index_write(self, idx: int, value: bytes) -> None:
        """Write settings index ``idx`` without a session and read it back."""
        self._check_index(idx, SensitiveWrite)
        await self._index_write(idx, bytes(value))

    @_serial
    async def table_read(self, tbl: int, first: int, last: int) -> frames.TableReply:
        """Read elements ``first..last`` (0-based) of table ``tbl`` without a session."""
        self._check_index(tbl, SensitiveRead)
        return await self._table_read(tbl, first, last)

    @_serial
    async def table_write(self, tbl: int, element: int, value: bytes) -> None:
        """Write 0-based ``element`` of table ``tbl`` without a session and read it back."""
        self._check_index(tbl, SensitiveWrite)
        await self._table_write(tbl, element, bytes(value))

    # ------------------------------------------------------------------ the panel and its map

    def _load_maps(self, ptype: int, rev: int) -> tuple[SettingsMap, dict[str, dict[str, Any]]] | None:
        """The settings map and, next to it, the B0 index map (a missing file means no B0 path)."""
        try:
            found = SettingsMap.for_panel(self._map_dir, ptype, rev)
        except MapChainError as err:
            self._log.warning("panel_config engine: the settings map is broken: %s", err)
            return None
        if found is None:
            return None
        index: dict[str, dict[str, Any]] = {}
        try:
            with (self._map_dir / f"b0_index_{map_filename(ptype, rev)}").open(encoding="utf-8") as fh:
                loaded = json.load(fh)
            index = {k: v for k, v in loaded.items() if isinstance(v, dict) and isinstance(v.get("index"), int)}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError):
            self._log.warning("panel_config engine: the B0 index map is not readable, using sessions only")
        return found, index

    def _load_maps_exists(self, ptype: int, rev: int) -> bool:
        from .settings_map import map_filename  # noqa: PLC0415

        return (self._map_dir / map_filename(ptype, rev)).is_file()

    async def _identify(self) -> tuple[int, int]:
        if self._map is None:
            if self._panel is None and self._identify_by_index and self._use_b0:
                # Index 0x24 answers with the same two bytes the 3C login reply carries
                # (revision, panel type: 3f 08 on a PowerMaster-30), without a download session.
                # A session puts the panel into "installer programming" for some seconds, which
                # makes it answer busy and reads as not disarmed. Seen live.
                try:
                    _, value = await self._index_read(0x24)
                    if len(value) == 2 and self._load_maps_exists(value[1], value[0]):
                        self._panel = (value[1], value[0])
                except PanelBusy:
                    pass
            if self._panel is None:
                self._panel = frames.parse_3c(await self._command("identify", None, _is(frames.T_INFO)))
            ptype, rev = self._panel
            loaded = await asyncio.to_thread(self._load_maps, ptype, rev)
            if loaded is None:
                raise UnknownPanel(f"no settings map for panel type {ptype} revision {rev}")
            self._map, self._index = loaded
        assert self._panel is not None
        return self._panel

    async def _ensure(self) -> SettingsMap:
        await self._identify()
        assert self._map is not None
        return self._map

    @_serial
    async def identify(self) -> tuple[int, int]:
        """Log in once, read the 3C and load the map: ``(panel type, revision)``. Cached.

        ``UnknownPanel`` when there is no map for it.
        """
        return await self._identify()

    def _setting(self, key: str | Setting) -> Setting:
        assert self._map is not None
        found = self._map.get(key)  # type: ignore[arg-type]
        if found is None:
            raise UnknownSetting(f"the settings map has no key {key!r}")
        return found

    def _secret(self, setting: Setting) -> bool:
        assert self._map is not None
        return setting.sensitive or self._map.is_sensitive(setting.addr, setting.nbytes)

    def _record_addr(self, kind: str, number: int) -> int:
        assert self._map is not None
        for setting in self._map.for_device(kind, number):
            if setting.type == "RFID":
                return setting.addr
        raise ValueError(f"the panel has no {kind} {number}")

    def _describe(self, kind: str, record: bytes) -> dict[str, Any]:
        """What a 10 byte device record says. ``enrol_id`` only means something when present."""
        assert self._map is not None
        state = record[9] & 0x03
        info = self._map.rf_class_info(record[5], kind) or {}
        present = any(record)
        prefix = info.get("prefix")
        low13 = int.from_bytes(record[:4], "little") & ID_MASK
        return {
            "present": present,
            "enrolled": state == STATE_ENROLLED,
            "pre_enrolled": state == STATE_PRE_ENROLLED,
            "rf_class": record[5],
            "class_prefix": prefix,
            "class_name": info.get("name"),
            "enrol_id": f"{prefix}-{low13:04d}" if present and prefix else None,
        }

    # ------------------------------------------------------------------ reading settings

    def _route(self, setting: Setting) -> tuple[str, int, int] | None:
        """``(kind, index, element)`` when the setting can go by B0 index, else None.

        Only whole-byte BYTE settings whose base key the index map lists as verified; a table
        element is the device number minus one.
        """
        entry = self._index.get(setting.base) if self._use_b0 else None
        if (
            not entry
            or not (entry.get("verified") or self._trust_unverified)
            or setting.type != "BYTE"
            or setting.bits != 8
            or setting.bitoff
            or self._secret(setting)
            or entry["index"] in SENSITIVE_INDEXES
        ):
            return None
        if entry.get("kind") == "scalar" and setting.device is None:
            return "scalar", entry["index"], 0
        if entry.get("kind") == "table" and setting.device is not None:
            return "table", entry["index"], setting.device.number - 1
        return None

    def _plan(self, settings: Iterable[Setting], merge_gap: int = MAX_GAP) -> list[tuple[int, int]]:
        """Merge spans into raw reads: at most 0xB0 bytes each, gaps of at most ``merge_gap`` bridged.

        A gap is never bridged over a sensitive byte, so a read holds a secret only when a
        setting in ``settings`` is itself one (the caller has checked that it may). A wider
        ``merge_gap`` reads more bytes in fewer sessions.
        """
        assert self._map is not None
        chunks: list[list[int]] = []
        for addr, end in sorted({(s.addr, s.end) for s in settings}):
            if chunks:
                start, stop = chunks[-1]
                gap = addr - stop
                if (
                    gap <= merge_gap
                    and max(end, stop) - start <= frames.MAX_BLOCK
                    and (gap <= 0 or not self._map.is_sensitive(stop, gap))
                ):
                    chunks[-1][1] = max(stop, end)
                    continue
            chunks.append([addr, end])
        return [(start, stop - start) for start, stop in chunks]

    async def _fetch(
        self, settings: Iterable[Setting], *, allow_session: bool = True, merge_gap: int = MAX_GAP
    ) -> dict[Setting, bytes]:
        """The bytes of each setting's span, by B0 index where one is proven, else by raw reads.

        A B0 read that fails or answers in an unexpected shape falls back to the raw path.
        With ``allow_session=False`` there is no raw path: what would need a download session
        (no proven index, or a B0 read that failed) is left out of the result.
        """
        out: dict[Setting, bytes] = {}
        raw: list[Setting] = []
        tables: dict[int, list[tuple[int, Setting]]] = {}
        scalars: list[tuple[int, Setting]] = []
        for setting in dict.fromkeys(settings):
            route = self._route(setting)
            if route is None:
                raw.append(setting)
            elif route[0] == "table":
                tables.setdefault(route[1], []).append((route[2], setting))
            else:
                scalars.append((route[1], setting))

        for index, members in tables.items():
            first, last = min(e for e, _ in members), max(e for e, _ in members)
            try:
                reply = await self._table_read(index, first, last)
            except PanelBusy:
                reply = None
            if reply is None or reply.bits != 8 or reply.count != last - first + 1 or len(reply.values) != reply.count:
                raw.extend(s for _, s in members)
                continue
            for element, setting in members:
                out[setting] = reply.values[element - first : element - first + 1]
        for index, setting in scalars:
            try:
                value = (await self._index_read(index))[1]
            except PanelBusy:
                value = b""
            if len(value) == 1:
                out[setting] = value
            else:
                raw.append(setting)

        if not allow_session:
            return out
        plan = self._plan(raw, merge_gap)
        memory: dict[int, int] = {}
        for done, (addr, count) in enumerate(plan, 1):
            memory.update(zip(range(addr, addr + count), await self._read(addr, count)))
            self._tick(done, len(plan), f"read 0x{addr:04X}+{count}")
        for setting in raw:
            out[setting] = bytes(memory[a] for a in range(setting.addr, setting.end))
        return out

    def _decode(self, setting: Setting, raw: bytes) -> int | str:
        assert self._map is not None
        try:
            return self._map.decode(setting, raw)
        except (NotImplementedError, ValueError):
            return raw.hex()

    async def _values(
        self,
        settings: list[Setting],
        allow_sensitive: bool,
        *,
        allow_session: bool = True,
        merge_gap: int = MAX_GAP,
    ) -> dict[Setting, int | str]:
        if not allow_sensitive:
            for setting in settings:
                if self._secret(setting):
                    raise SensitiveRead(f"{setting.key} is a code or another secret")
        data = await self._fetch(settings, allow_session=allow_session, merge_gap=merge_gap)
        return {s: self._decode(s, data[s]) for s in settings if s in data}

    @_serial
    async def read_settings(
        self,
        settings: Iterable[str | Setting],
        *,
        allow_sensitive: bool = False,
        allow_session: bool = True,
        merge_gap: int = MAX_GAP,
    ) -> dict[str, int | str]:
        """Current values as ``{setting.key: value}`` (the integer for BYTE / BITS / BYTES).

        Table settings are grouped by index (one range read each), scalars with an index are
        read one by one, the rest in raw batches whose gaps of up to ``merge_gap`` bytes are
        bridged. With ``allow_session=False`` no download session is opened: a setting that
        would need one is missing from the result.
        """
        await self._ensure()
        found = [self._setting(s) for s in settings]
        values = await self._values(found, allow_sensitive, allow_session=allow_session, merge_gap=merge_gap)
        return {s.key: v for s, v in values.items()}

    @_serial
    async def get_many(self, keys: Iterable[str], *, allow_sensitive: bool = False) -> dict[str, int | str]:
        """Decoded values of several settings, keyed as asked. Batched like ``read_settings``."""
        await self._ensure()
        keys = list(keys)
        found = [self._setting(k) for k in keys]
        values = await self._values(found, allow_sensitive)
        return {(k if isinstance(k, str) else s.key): values[s] for k, s in zip(keys, found)}

    read_keys = get_many

    @_serial
    async def get(self, key: str, *, allow_sensitive: bool = False) -> int | str:
        """The decoded value of one setting (``SensitiveRead`` for a code unless allowed)."""
        await self._ensure()
        setting = self._setting(key)
        return (await self._values([setting], allow_sensitive))[setting]

    @_serial
    async def dump(self, include_sensitive: bool = False) -> dict[str, int | str]:
        """``{key: value}`` of every setting the map shows. Codes only when asked for."""
        m = await self._ensure()
        settings = [
            s for s in m.settings if s.show and m.get(s.key) is s and (include_sensitive or not self._secret(s))
        ]
        values = await self._values(settings, include_sensitive)
        return {s.key: v for s, v in values.items()}

    # ------------------------------------------------------------------ changing settings

    async def _set(self, key: str | Setting, value: Any, allow_sensitive: bool = False) -> dict[str, Any]:
        m = await self._ensure()
        setting = self._setting(key)
        secret = self._secret(setting)
        if secret and not allow_sensitive:
            raise SensitiveWrite(f"{setting.key} is a code or another secret")
        if _RECORD_FIELD.search(setting.base):
            raise ValueError(f"{setting.key} is part of a device record: enrol or remove the device instead")
        route = self._route(setting)
        current = (await self._fetch([setting]))[setting]
        new = m.encode(setting, value, current)  # BITS: only the setting's own bits change
        if new != current:
            # each of these reads back what it wrote and raises VerifyFailed when it differs
            if route is None:
                await self._write(setting.addr, new)
            elif route[0] == "table":
                await self._table_write(route[1], route[2], new)
            else:
                await self._index_write(route[1], new)
        old_value, new_value = self._decode(setting, current), self._decode(setting, new)
        shown = not secret  # a code is never returned, not even to the caller who set it
        return {
            "key": setting.key,
            "old": old_value if shown else None,
            "new": new_value if shown else None,
            "old_label": m.label_for(setting, old_value) if shown else None,
            "new_label": m.label_for(setting, new_value) if shown else None,
            "changed": new != current,
            "verified": True,
            "path": "session" if route is None else "b0",
        }

    @_serial
    async def set(self, key: str, value: Any, *, allow_sensitive: bool = False) -> dict[str, Any]:
        """Change one setting and verify it: ``{key, old, new, old_label, new_label, verified, ...}``.

        ``value`` is the number or an option label. A setting with a proven B0 index is
        written without a session; the rest by read-modify-write of its EEPROM bytes.
        Raises ``VerifyFailed`` when the panel does not hold the new value afterwards.
        """
        return await self._set(key, value, allow_sensitive)

    # ------------------------------------------------------------------ devices

    async def _enrol(self, prefix: str, id4: str, zone: int) -> bytes:
        """Send the enrol and return the device record once it holds the ID."""
        addr = self._record_addr("zone", zone)

        async def done() -> bytes | None:
            record = await self._read(addr, RECORD_SIZE, attempts=1)
            holds = any(record) and int.from_bytes(record[:2], "little") & ID_MASK == int(id4) & ID_MASK
            return record if holds else None

        request = frames.enrol_req(await self._download_code(), prefix, id4, zone)
        return await self._device_command(f"enrol zone {zone}", request, done)

    async def _delete(self, kind: str, number: int) -> None:
        addr = self._record_addr(kind, number)

        async def done() -> bool:
            return not any(await self._read(addr, RECORD_SIZE, attempts=1))

        devtype = frames.DEVICE_TYPES[DEVICE_KINDS[kind]]
        request = frames.delete_req(await self._download_code(), devtype, number)
        await self._device_command(f"delete {kind} {number}", request, done)

    async def _set_partitions(self, kind: str, number: int, mask: int) -> None:
        table = frames.PARTITION_TABLES.get(DEVICE_KINDS[kind])
        if table is None:
            raise ValueError(f"no partition table is known for a {kind}")

        async def done() -> bool:
            return (await self._table_read(table, number - 1, number - 1, attempts=1)).values[:1] == bytes([mask])

        request = frames.partition_req(await self._download_code(), table, number, mask)
        await self._device_command(f"partitions of {kind} {number}", request, done)

    def _kind(self, kind: str) -> str:
        kind = str(kind).strip().lower()
        if kind not in DEVICE_KINDS:
            raise ValueError(f"device kind must be one of: {', '.join(DEVICE_KINDS)}")
        return kind

    @_serial
    async def enrol(self, prefix: str, id4: str, zone: int) -> None:
        """Primitive: enrol device ``prefix-id4`` on ``zone`` and check the record holds the ID."""
        await self._ensure()
        await self._enrol(prefix, id4, zone)

    @_serial
    async def delete_device(self, kind: str, number: int) -> None:
        """Primitive: delete a device and check its record reads all zero."""
        await self._ensure()
        await self._delete(self._kind(kind), number)

    @_serial
    async def set_partitions(self, kind: str, number: int, mask: int) -> None:
        """Primitive: set the partition bit mask of a device (B0 00 42) and check it by table read."""
        await self._ensure()
        await self._set_partitions(self._kind(kind), number, mask)

    @_serial
    async def zone_snapshot(self, zone: int) -> dict[str, Any]:
        """The zone's settings that apply to its device class, and the device itself.

        ``{base_key: {value, label, setting_label, options}, ..., "device": {present,
        enrolled, pre_enrolled, rf_class, class_prefix, class_name, enrol_id}}``.
        """
        m = await self._ensure()
        addr = self._record_addr("zone", zone)
        settings = [s for s in m.for_zone(zone) if not self._secret(s)]
        record = await self._read(addr, RECORD_SIZE)
        data = {  # the settings that live in the record need no further read
            s: record[s.addr - addr : s.end - addr] for s in settings if addr <= s.addr and s.end <= addr + RECORD_SIZE
        }

        # what the show_if conditions ask about: the device class (in the record) and panel switches
        asked = {m.get(key) for s in settings for key, _ in s.show_if}
        data.update(await self._fetch([c for c in asked if c is not None and c not in data and not self._secret(c)]))

        def lookup(key: str) -> int | None:
            other = m.get(key)
            value = self._decode(other, data[other]) if other in data else None
            return value if isinstance(value, int) else None

        applies = [s for s in settings if m.applies(s, lookup)]
        data.update(await self._fetch([s for s in applies if s not in data]))
        out: dict[str, Any] = {}
        for setting in applies:
            value = self._decode(setting, data[setting])
            out[setting.base] = {
                "value": value,
                "label": m.label_for(setting, value),
                "setting_label": setting.label,
                "options": dict(setting.options) if setting.options else None,
            }
        out["device"] = self._describe("zone", record)
        return out

    @_serial
    async def enrol_device(
        self,
        enrol_id: str,
        zone: int,
        *,
        partitions: int = 0x01,
        zone_type: Any = None,
        location: Any = None,
        chime: Any = None,
    ) -> dict[str, Any]:
        """Pre-enrol a device ("104-6329" or 7 digits) on an empty zone, then set the zone up.

        Steps: the zone record must be empty (``ZoneOccupied``); enrol; the record must hold
        the ID; partitions (bit mask, table 0x36); zone type, location and chime when given
        (the enrol resets the first two). Once the enrol itself is through, a later step
        that fails does not raise: the result has ``complete: False`` and the reason under
        ``errors``, because the device is on the panel by then.
        """
        m = await self._ensure()
        found = _ENROL_ID.fullmatch(str(enrol_id).strip())
        if not found:
            raise ValueError("the enrolment ID must look like 104-6329 (seven digits)")
        prefix, id4 = found.groups()
        rf_class = m.rf_class_for_prefix(prefix, "zone")
        if rf_class is None or prefix == "000":
            raise ValueError(f"{prefix} is not a zone device type of this panel")
        if isinstance(partitions, bool) or not isinstance(partitions, int) or not 1 <= partitions <= 7:
            raise ValueError("partitions is a bit mask from 1 to 7")
        addr = self._record_addr("zone", zone)
        wanted = {}
        for (name, base), value in zip(_ZONE_BASICS, (zone_type, location, chime)):
            if value is None:
                continue
            try:
                wanted[name] = (m.zone(base, zone), value)
            except KeyError:
                raise ValueError(f"this panel has no {name} setting for zone {zone}") from None
        for setting, value in wanted.values():
            m.encode(setting, value, bytes(setting.nbytes))  # a bad value is refused before the panel is touched
        if any(await self._read(addr, RECORD_SIZE)):
            raise ZoneOccupied(f"zone {zone} already holds a device")

        record = await self._enrol(prefix, id4, zone)
        device = self._describe("zone", record)
        result: dict[str, Any] = {
            "zone": zone,
            "enrol_id": f"{prefix}-{id4}",
            "pre_enrolled": device["pre_enrolled"],
            "device": device,
            "partitions": None,
            "settings": {},
            "complete": True,
            "errors": {},
            "note": ENROL_NOTE,
        }
        steps: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
            ("partitions", lambda: self._set_partitions("zone", zone, partitions))
        ]
        steps += [(name, lambda s=setting, v=value: self._set(s, v)) for name, (setting, value) in wanted.items()]
        for name, step in steps:
            try:
                outcome = await step()
            except Exception as exc:  # noqa: BLE001  the device is enrolled by now: report, never raise
                result["complete"] = False
                result["errors"][name] = f"{type(exc).__name__}: {exc}"
                if isinstance(exc, PanelDenied) or not isinstance(exc, PanelConfigError):
                    break  # the panel or the caller's guard refuses: nothing further will get through
                continue
            if name == "partitions":
                result["partitions"] = partitions
            else:
                result["settings"][name] = outcome
        return result

    @_serial
    async def remove_device(self, kind: str, number: int) -> dict[str, Any]:
        """Delete a device (zone, keyfob, keypad, siren, pendant) and check its record is empty.

        ``removed`` in the result is what was there, so it can be enrolled again: enrol ID,
        device class and, for a zone, zone type, location, chime and partitions.
        """
        m = await self._ensure()
        kind = self._kind(kind)
        record = await self._read(self._record_addr(kind, number), RECORD_SIZE)
        result: dict[str, Any] = {"kind": kind, "number": number, "removed": None, "verified": True}
        if not any(record):
            result["note"] = "the slot was already empty, nothing was sent"
            return result
        removed = self._describe(kind, record)
        if kind == "zone":
            basics = {}
            for name, base in _ZONE_BASICS:
                with contextlib.suppress(KeyError):  # not every panel model has all three
                    basics[name] = m.zone(base, number)
            data = await self._fetch(basics.values()) if basics else {}
            for name, setting in basics.items():
                value = self._decode(setting, data[setting])
                removed[name] = value
                removed[f"{name}_label"] = m.label_for(setting, value)
            try:
                table = frames.PARTITION_TABLES["sensor"]
                removed["partitions"] = (await self._table_read(table, number - 1, number - 1)).values[0]
            except (PanelBusy, IndexError):
                removed["partitions"] = None
        await self._delete(kind, number)
        result["removed"] = removed
        return result
