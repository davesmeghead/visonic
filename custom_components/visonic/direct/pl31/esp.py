"""Panel transport over an ESP32 stream_server (raw UART over TCP), as an extra TCP client."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import logging
import socket

from .codec import PanelFrameReassembler, redact_panel

log = logging.getLogger(__name__)


def _set_keepalive(sock: socket.socket | None, idle: int = 30, interval: int = 10, count: int = 3) -> None:
    if sock is None:
        return
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (("TCP_KEEPIDLE", idle), ("TCP_KEEPALIVE", idle), ("TCP_KEEPINTVL", interval), ("TCP_KEEPCNT", count)):
            if hasattr(socket, name):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)


class EspStreamTransport:
    """Reads every UART RX byte the ESP fans out and writes raw frames to the panel.

    rx_idle seconds with no UART byte count as a dead link (0 disables it: a panel with no HA
    master may be silent). read_only refuses every write.

    may_connect, when given, is asked before each connect and every may_connect_poll seconds
    while connected: while it says False the bridge does not take one of the ESP's few client
    slots (HA's own connection comes first), and an open link is closed.
    """

    def __init__(
        self,
        host: str,
        port: int,
        *,
        reconnect_delay: float = 5.0,
        connect_timeout: float = 10.0,
        rx_idle: float = 120.0,
        read_only: bool = False,
        may_connect: Callable[[], bool] | None = None,
        may_connect_poll: float = 1.0,
    ) -> None:
        self.host = host
        self.port = port
        self.reconnect_delay = reconnect_delay
        self.connect_timeout = connect_timeout
        self.rx_idle = rx_idle
        self.read_only = read_only
        self.may_connect = may_connect
        self.may_connect_poll = may_connect_poll
        self._waiting_logged = False
        self.on_panel_frame: Callable[[bytes], None] | None = None
        self.on_connection: Callable[[bool], None] | None = None
        self.last_rx = 0.0
        self._writer: asyncio.StreamWriter | None = None
        self._reasm: PanelFrameReassembler | None = None
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self.connected_event = asyncio.Event()

    @property
    def connected(self) -> bool:
        return self._writer is not None

    @property
    def rx_partial(self) -> bool:
        """True while a panel frame is part way through arriving."""
        return bool(self._reasm is not None and self._reasm._buf)

    def write(self, data: bytes) -> bool:
        if self.read_only:
            log.warning("[esp] read-only, refusing write %s", redact_panel(data))
            return False
        if self._writer is None or self._writer.is_closing():
            log.warning("[esp] not connected, dropping write %s", redact_panel(data))
            return False
        self._writer.write(data)
        return True

    def start(self) -> asyncio.Task:
        self._stop.clear()
        self._task = asyncio.create_task(self.run(), name="pl31-esp")
        return self._task

    async def stop(self) -> None:
        self._stop.set()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("[esp] transport task had failed")

    def _notify(self, up: bool) -> None:
        if self.on_connection:
            try:
                self.on_connection(up)
            except Exception:
                log.exception("[esp] connection handler failed")

    def _allowed(self) -> bool:
        if self.may_connect is None:
            return True
        try:
            return bool(self.may_connect())
        except Exception:  # noqa: BLE001  a faulty hook must not stop the transport
            log.exception("[esp] may_connect check failed")
            return False

    async def _read(self, reader: asyncio.StreamReader) -> bytes:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.rx_idle if self.rx_idle else None
        while True:
            timeout = self.may_connect_poll if self.may_connect is not None else None
            if deadline is not None:
                left = max(0.0, deadline - loop.time())
                timeout = left if timeout is None else min(timeout, left)
            try:
                if timeout is None:
                    return await reader.read(4096)
                return await asyncio.wait_for(reader.read(4096), timeout)
            except asyncio.TimeoutError:
                pass
            if not self._allowed():
                log.info("[esp] the integration's own panel connection is down, closing the bridge link")
                return b""
            if deadline is not None and loop.time() >= deadline:
                log.warning("[esp] no UART data for %.0fs, treating the link as dead", self.rx_idle)
                return b""

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            if not self._allowed():
                if not self._waiting_logged:
                    self._waiting_logged = True
                    log.info("[esp] waiting for the integration's own panel connection before connecting")
                await asyncio.sleep(self.may_connect_poll)
                continue
            self._waiting_logged = False
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.connect_timeout)
            except (OSError, asyncio.TimeoutError) as ex:
                log.warning("[esp] connect %s:%s failed: %s", self.host, self.port, ex)
                await asyncio.sleep(self.reconnect_delay)
                continue
            log.info("[esp] connected to %s:%s", self.host, self.port)
            _set_keepalive(writer.get_extra_info("socket"))
            self._reasm = PanelFrameReassembler()
            self.last_rx = loop.time()
            self._writer = writer
            self.connected_event.set()
            self._notify(True)
            try:
                while True:
                    data = await self._read(reader)
                    if not data:
                        break
                    self.last_rx = loop.time()
                    for frame in self._reasm.feed(data):
                        if self.on_panel_frame:
                            try:
                                self.on_panel_frame(frame)
                            except Exception:
                                log.exception("[esp] frame handler failed")
            except (ConnectionError, OSError) as ex:
                log.warning("[esp] read error: %s", ex)
            finally:
                self._writer = None
                self._reasm = None
                self.connected_event.clear()
                self._notify(False)
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
            log.warning("[esp] disconnected")
            if not self._stop.is_set():
                await asyncio.sleep(self.reconnect_delay)
