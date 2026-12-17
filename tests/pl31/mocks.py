"""Local mocks: a PL3.1 cloud replaying the 15 Dec 2026 capture, and an ESP stream_server with a panel."""

from __future__ import annotations

import asyncio
import contextlib

from pl31.codec import (
    DISCONNECT_PAYLOAD,
    PANEL_ACK,
    PANEL_ACK_PLINK,
    VIS_ACK,
    VIS_BBA,
    PanelFrameReassembler,
    Pl31Reassembler,
    build_frame,
    build_panel_frame,
)

PANEL_ID = "1A2B3C"
A2_STATUS = bytes.fromhex("0d a2 00 00 08 00 00 00 00 00 00 00 43 12 0a")
# A5 status frames as a PowerMaster sends them after A2; the first carries 0a and 0d inside its data.
A5_STATUS = build_panel_frame(bytes.fromhex("a5 00 04 00 61 0a 0d 00 00 00 00 43"))
A5_ZONES = build_panel_frame(bytes.fromhex("a5 00 02 00 00 00 00 00 00 00 00 43"))
AB_KEEPALIVE = build_panel_frame(bytes.fromhex("ab 03 00 1e 00 31 2e 30 00 00 43 2a"))


async def write_chunked(writer: asyncio.StreamWriter, data: bytes, sizes=(3, 7, 1, 11)) -> None:
    """Write in odd-sized pieces so the reader sees split and merged frames."""
    i = 0
    n = 0
    while i < len(data):
        step = sizes[n % len(sizes)]
        writer.write(data[i : i + step])
        await writer.drain()
        await asyncio.sleep(0)
        i += step
        n += 1


class CloudConn:
    def __init__(self, cloud: MockCloud, reader, writer) -> None:
        self.cloud = cloud
        self.reader = reader
        self.writer = writer
        self.frames = []
        self.next_id = 0
        self.acked: set[int] = set()
        self.closed = asyncio.Event()
        self.lock = asyncio.Lock()

    async def send(self, msg_type: str, msg_id: int, payload: bytes) -> None:
        async with self.lock:
            await write_chunked(self.writer, build_frame(msg_type, msg_id, "0", PANEL_ID, payload))

    async def send_bba(self, payload: bytes, resend: bool = True) -> int:
        self.next_id += 1
        msg_id = self.next_id
        await self.send(VIS_BBA, msg_id, payload)
        if resend:
            asyncio.create_task(self._resend(msg_id, payload))
        return msg_id

    async def _resend(self, msg_id: int, payload: bytes) -> None:
        for _ in range(self.cloud.resends):
            await asyncio.sleep(self.cloud.resend_after)
            if self.closed.is_set() or (msg_id in self.acked and not self.cloud.ignore_acks):
                return
            with contextlib.suppress(Exception):
                await self.send(VIS_BBA, msg_id, payload)

    async def run(self) -> None:
        reasm = Pl31Reassembler()
        try:
            while True:
                data = await self.reader.read(4096)
                if not data:
                    break
                for f in reasm.feed(data):
                    self.frames.append(f)
                    self.cloud.received.append((self, f))
                    self.cloud.event.set()
                    await self.handle(f)
        finally:
            self.closed.set()
            self.writer.close()

    async def handle(self, f) -> None:
        if f.type == VIS_ACK:
            self.acked.add(f.msg_id)
            return
        self.next_id = max(self.next_id, f.msg_id)
        if not self.cloud.ack_bbas:
            return
        ack = PANEL_ACK_PLINK if f.panel_cmd is not None and f.panel_cmd >= 0x40 else PANEL_ACK
        await self.send(VIS_ACK, f.msg_id, ack)
        if f.payload == bytes.fromhex("0d06f90a") and self.cloud.poll_after_hello:
            await self.send_bba(A2_STATUS)


class MockCloud:
    """ACKs HELLO, then polls with A2 (resent twice when unanswered), as captured live."""

    def __init__(self, resend_after: float = 0.3, resends: int = 2) -> None:
        self.resend_after = resend_after
        self.resends = resends
        self.ignore_acks = False
        self.ack_bbas = True
        self.poll_after_hello = True
        self.conns: list[CloudConn] = []
        self.received = []
        self.event = asyncio.Event()
        self.server: asyncio.base_events.Server | None = None
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _client(self, reader, writer) -> None:
        conn = CloudConn(self, reader, writer)
        self.conns.append(conn)
        await conn.run()

    async def close(self) -> None:
        for c in self.conns:
            c.writer.close()
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    def frames(self, msg_type: str | None = None):
        return [f for _, f in self.received if msg_type is None or f.type == msg_type]

    async def wait_for(self, pred, timeout: float = 5.0):
        async def _w():
            while True:
                hit = pred()
                if hit:
                    return hit
                self.event.clear()
                await self.event.wait()

        return await asyncio.wait_for(_w(), timeout)

    async def disconnect(self, conn: CloudConn) -> int:
        return await conn.send_bba(DISCONNECT_PAYLOAD, resend=False)


class MockEsp:
    """ESP32 stream_server: every client gets all panel RX; client writes go to the panel only."""

    def __init__(self, answer_a2: bool = True) -> None:
        self.answer_a2 = answer_a2
        self.clients: list[asyncio.StreamWriter] = []
        self.written = bytearray()
        self.panel_frames: list[bytes] = []
        self.connected = asyncio.Event()
        self.lock = asyncio.Lock()
        self.server = None
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _client(self, reader, writer) -> None:
        self.clients.append(writer)
        self.connected.set()
        reasm = PanelFrameReassembler()
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                self.written.extend(data)
                for frame in reasm.feed(data):
                    self.panel_frames.append(frame)
                    await self._panel(frame)
        finally:
            self.clients.remove(writer)
            writer.close()

    async def broadcast(self, data: bytes) -> None:
        async with self.lock:
            for w in list(self.clients):
                await write_chunked(w, data, sizes=(5, 2, 9))

    async def _panel(self, frame: bytes) -> None:
        if frame[1] == 0xA2 and self.answer_a2:
            await asyncio.sleep(0.05)
            await self.broadcast(PANEL_ACK_PLINK + b"\x99" + A5_STATUS + AB_KEEPALIVE)
            await asyncio.sleep(0.05)
            await self.broadcast(A5_ZONES)

    async def close(self) -> None:
        for w in list(self.clients):
            w.close()
        if self.server:
            self.server.close()
            await self.server.wait_closed()
