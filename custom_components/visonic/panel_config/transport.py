"""asyncio TCP link to the ESP serial stream the panel hangs off.

The stream is shared: the integration's own client and a cloud bridge can be on the same
line, so frames arrive here that answer somebody else. ``PanelLink`` reassembles frames,
ACKs panel frames once it has sent its own (see PanelLink), and lets the caller wait for the one
frame it cares about.

Standard library only. No Home Assistant imports, no pyvisonic imports.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections import deque
from collections.abc import Callable, Iterable
from typing import Self

from . import frames

_LOGGER = logging.getLogger(__name__)

_READ_SIZE = 4096
_INBOX_MAX = 512  # frames kept for expect() before the oldest are forgotten
_CLOSE_WAIT = 1.0  # seconds to wait for the socket to finish closing
# Panel frames a master does not ACK (pyvisonic ackneeded False): ACK, 0B, C0, E1, F4 (images).
NO_ACK = frozenset({0x02, 0x0B, 0xC0, 0xE1, 0xF4})


class PanelLink:
    """One TCP connection to the panel's serial stream.

    * ``open`` / ``close`` (``close`` is idempotent; the class also works with ``async with``).
    * ``send`` writes one frame. It also forgets every frame received so far, so a later
      ``expect`` can only match something that arrived after the send.
    * ``expect`` returns the first frame that satisfies a predicate. Frames it skips are gone
      for ``expect``; they are not replayed. Frames that arrived between two ``expect`` calls
      are kept, so an ACK and a reply that land in the same TCP segment are both seen.
    * Once this link has sent its first frame, every received frame is ACKed once with
      ``0D 02 FD 0A`` as it arrives, whether or not anybody is waiting for it, except ACKs and
      the classes HA does not ACK either (``NO_ACK``). Frames that arrive before our first send
      answer somebody else on the shared line, whose own master ACKs them: never ACKed here.
    * ``on_frame`` is called with every received frame (raw bytes, ACKs included).
    * A link whose peer has gone raises ``ConnectionError`` from ``send``, ``expect`` and
      ``wait_idle``. ``open`` raises ``ConnectionError`` when it cannot connect in time.

    Frames are logged at DEBUG through ``frames.redact``. ``sensitive_ranges`` is passed on
    to it: leave it at ``None`` and EEPROM data never reaches the log; give the settings
    map's ranges and only data in those ranges is masked. Bytes that are not part of a
    valid frame are counted, never logged.

    ``partial_timeout``: a partial frame that is still incomplete when the next bytes arrive
    this many seconds later is thrown away (it was the tail of a frame we connected into,
    or noise), so it cannot swallow the frames that follow.
    """

    def __init__(
        self,
        host: str,
        port: int,
        *,
        on_frame: Callable[[bytes], None] | None = None,
        logger: logging.Logger | None = None,
        sensitive_ranges: Iterable[tuple[int, int]] | None = None,
        partial_timeout: float = 1.0,
    ) -> None:
        self._host = host
        self._port = port
        self._on_frame = on_frame
        self._log = logger or _LOGGER
        self._ranges = None if sensitive_ranges is None else tuple(sensitive_ranges)
        self._partial_timeout = partial_timeout

        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None
        self._decoder = frames.FrameReader()
        self._inbox: deque[bytes] = deque(maxlen=_INBOX_MAX)
        self._news = asyncio.Event()  # set on every new frame and on every state change
        self._send_lock = asyncio.Lock()
        self._lost: str | None = None  # why the connection is unusable, once it is
        self._opened_at = 0.0
        self._last_rx: float | None = None
        self._sent = False  # this connection has sent a frame: only then are frames ACKed

    # ------------------------------------------------------------------ state

    @property
    def is_open(self) -> bool:
        """True while the connection is up and usable."""
        return self._writer is not None and self._lost is None

    @property
    def last_rx_time(self) -> float | None:
        """``time.monotonic()`` of the last received bytes on this connection, or None."""
        return self._last_rx

    def _require_open(self) -> asyncio.StreamWriter:
        if self._writer is None:
            raise ConnectionError(f"link to {self._host}:{self._port} is not open")
        if self._lost is not None:
            raise ConnectionError(self._lost)
        return self._writer

    def _fail(self, reason: str) -> None:
        if self._lost is None:
            self._lost = reason
            self._log.debug("panel link %s:%s lost: %s", self._host, self._port, reason)
        self._news.set()

    # ------------------------------------------------------------ open, close

    async def open(self, timeout: float = 5.0) -> None:
        """Connect. Does nothing when already connected; reconnects after a lost connection."""
        if self._writer is not None:
            if self._lost is None:
                return
            await self.close()
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await asyncio.open_connection(self._host, self._port)
        except (OSError, TimeoutError) as exc:
            raise ConnectionError(f"cannot connect to {self._host}:{self._port}: {exc!r}") from exc

        sock = writer.get_extra_info("socket")
        if sock is not None:
            # The command must follow our ACK of the 3C within 100 ms: never let Nagle hold it.
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

        self._decoder = frames.FrameReader()
        self._inbox.clear()
        self._news = asyncio.Event()  # fresh ones: the link may be reopened on another loop
        self._send_lock = asyncio.Lock()
        self._lost = None
        self._last_rx = None
        self._sent = False
        self._opened_at = time.monotonic()
        self._writer = writer
        self._task = asyncio.create_task(self._receive(reader, writer), name=f"visonic-panel-link-{self._host}")
        self._log.debug("panel link %s:%s open", self._host, self._port)

    async def close(self) -> None:
        """Disconnect and stop the receiver. Safe to call any number of times."""
        task, writer = self._task, self._writer
        self._task = None
        self._writer = None
        self._inbox.clear()
        self._news.set()  # anything waiting in expect() finds the link closed
        try:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        finally:
            if writer is not None:
                writer.close()  # also when this close() is itself cancelled
        if writer is not None:
            try:
                async with asyncio.timeout(_CLOSE_WAIT):
                    await writer.wait_closed()
            except (OSError, RuntimeError, TimeoutError):
                pass
            self._log.debug("panel link %s:%s closed", self._host, self._port)

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    # ---------------------------------------------------------------- receive

    async def _receive(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await reader.read(_READ_SIZE)
                if not data:
                    self._fail(f"connection to {self._host}:{self._port} closed by the peer")
                    return
                now = time.monotonic()
                if self._decoder.pending and self._last_rx is not None and now - self._last_rx >= self._partial_timeout:
                    self._log.debug("RX dropped a stale partial frame (%d bytes)", self._decoder.pending)
                    self._decoder.reset()
                self._last_rx = now
                dropped = self._decoder.dropped
                for frame in self._decoder.feed(data):
                    self._deliver(frame, writer)
                if self._decoder.dropped != dropped:
                    self._log.debug("RX dropped %d bytes that are not part of a frame", self._decoder.dropped - dropped)
        except asyncio.CancelledError:
            raise
        except OSError as exc:
            self._fail(f"connection to {self._host}:{self._port} failed: {exc!r}")
        except Exception as exc:  # noqa: BLE001 - the receiver must never die silently
            self._log.exception("panel link receiver stopped on an unexpected error")
            self._fail(f"receiver for {self._host}:{self._port} stopped: {type(exc).__name__}")

    def _deliver(self, frame: bytes, writer: asyncio.StreamWriter) -> None:
        acked = (
            self._sent
            and not frames.is_ack(frame)
            and frames.frame_type(frame) not in NO_ACK
            and not writer.is_closing()
        )
        if acked:
            try:
                writer.write(frames.ACK)
            except (OSError, RuntimeError):  # the transport went away under us
                acked = False
        if self._log.isEnabledFor(logging.DEBUG):
            self._log.debug("RX %s%s", frames.redact(frame, self._ranges), " (acked)" if acked else "")
        if self._on_frame is not None:
            try:
                self._on_frame(frame)
            except Exception:  # noqa: BLE001 - a faulty hook must not stop the link
                self._log.exception("panel link on_frame hook failed")
        self._inbox.append(frame)
        self._news.set()

    # ------------------------------------------------------------------ send

    async def send(self, frame: bytes) -> None:
        """Write one frame. Frames received before this call can no longer match ``expect``."""
        data = bytes(frame)
        self._require_open()
        async with self._send_lock:
            writer = self._require_open()
            self._inbox.clear()
            self._sent = True
            if self._log.isEnabledFor(logging.DEBUG):
                self._log.debug("TX %s", frames.redact(data, self._ranges))
            try:
                writer.write(data)
                await writer.drain()
            except (OSError, RuntimeError) as exc:  # RuntimeError: uvloop on a closed transport
                self._fail(f"connection to {self._host}:{self._port} failed on send: {type(exc).__name__}")
                raise ConnectionError(self._lost) from exc

    # ---------------------------------------------------------------- expect

    async def expect(self, pred: Callable[[bytes], bool], timeout: float) -> bytes | None:
        """Return the first received frame for which ``pred(frame)`` is true, or None on timeout.

        The frame is consumed. Frames before it that did not match are dropped for
        ``expect`` (``on_frame`` has seen them). When the connection is gone and no frame
        matches, ``ConnectionError`` is raised.
        """
        deadline = time.monotonic() + timeout
        while True:
            while self._inbox:
                frame = self._inbox.popleft()
                if pred(frame):
                    return frame
            self._require_open()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self._news.clear()
            try:
                async with asyncio.timeout(remaining):
                    await self._news.wait()
            except TimeoutError:
                pass

    # ------------------------------------------------------------- wait_idle

    async def wait_idle(self, quiet: float = 1.0, timeout: float = 15.0) -> bool:
        """Wait until nothing was received for ``quiet`` seconds. False when ``timeout`` runs out first.

        Any received byte counts, frame or not. Quiet time is measured from the last
        received byte, or from ``open`` when nothing was received yet.
        """
        deadline = time.monotonic() + timeout
        while True:
            self._require_open()
            now = time.monotonic()
            idle = now - (self._last_rx if self._last_rx is not None else self._opened_at)
            if idle >= quiet:
                return True
            if now >= deadline:
                return False
            await asyncio.sleep(max(0.001, min(quiet - idle, deadline - now)))
