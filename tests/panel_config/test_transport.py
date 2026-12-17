"""Tests for panel_config.transport.PanelLink against a scripted TCP peer on 127.0.0.1.

The peer is driven from the test body, step by step, so each test reads as the exchange
on the wire. conftest runs the async tests and fails any that leave a task running, which
is the check behind "the link must not leak tasks".
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from typing import Self

import pytest
from panel_config import frames as F
from panel_config.transport import PanelLink

HOST = "127.0.0.1"


def h(text: str) -> bytes:
    return bytes.fromhex(text.replace(" ", ""))


INFO = h("0d 3c fd 0a 00 00 3f 08 01 00 00 00 73 0a")
DATA = h("0d 3f ea b8 0a b9 f8 bf 00 01 2d 13 00 14 01 4a 0a")
STATUS = h("0d a5 00 04 00 44 00 00 20 01 00 00 43 ae 0a")
BUSY = h("0d b0 03 06 02 0d 00 43 f3 0a")
ACK_PL2 = h("0d 02 43 bb 0a")


def is_type(ftype: int):
    return lambda frame: F.frame_type(frame) == ftype


class FakePanel:
    """A TCP server on a free local port. The test reads and writes the accepted connection."""

    def __init__(self) -> None:
        self.port = 0
        self.accepted = 0
        self._server: asyncio.Server | None = None
        self._pending: asyncio.Queue[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = asyncio.Queue()
        self._closing = asyncio.Event()
        self._handlers: set[asyncio.Task] = set()
        self._writers: list[asyncio.StreamWriter] = []
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._on_client, HOST, 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self._closing.set()
        self._server.close()
        for writer in self._writers:
            writer.close()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        try:
            await asyncio.wait_for(self._server.wait_closed(), 2)
        except TimeoutError:
            pass

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._handlers.add(asyncio.current_task())
        self._writers.append(writer)
        self.accepted += 1
        self._pending.put_nowait((reader, writer))
        try:
            await self._closing.wait()
        finally:
            writer.close()

    async def accept(self) -> None:
        """Take the next client connection; read/write then talk to that one."""
        self.reader, self.writer = await asyncio.wait_for(self._pending.get(), 2)

    async def write(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    async def read(self, count: int) -> bytes:
        return await asyncio.wait_for(self.reader.readexactly(count), 2)

    async def read_quiet(self, wait: float = 0.15) -> bytes:
        """Return whatever the client sends within ``wait`` seconds (b"" for nothing)."""
        try:
            return await asyncio.wait_for(self.reader.read(4096), wait)
        except TimeoutError:
            return b""

    async def drop(self) -> None:
        """Close the connection from the panel side."""
        self.writer.close()
        try:
            await asyncio.wait_for(self.writer.wait_closed(), 2)
        except (OSError, TimeoutError):
            pass


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def capture_logger(name: str) -> tuple[logging.Logger, list[str]]:
    logger = logging.getLogger(f"panel_config_test.{name}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.handlers.clear()
    handler = Capture()
    logger.addHandler(handler)
    return logger, handler.lines


async def until(condition, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition was not met in time"
        await asyncio.sleep(0.005)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


# ------------------------------------------------------------------- the basic exchange


async def test_login_exchange_and_auto_ack() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        assert link.is_open
        await link.send(F.LOGIN)
        assert await panel.read(4) == F.LOGIN
        await panel.write(F.ACK)
        await panel.write(INFO)
        assert await link.expect(is_type(0x3C), 2) == INFO
        assert await panel.read(4) == F.ACK  # the 3C was ACKed, the panel's own ACK was not
        await link.send(F.read_req(0xB8EA, 10))
        assert await panel.read(14) == F.read_req(0xB8EA, 10)
        await panel.write(F.ACK + DATA)
        reply = await link.expect(is_type(0x3F), 2)
        assert F.parse_3f(reply) == (0xB8EA, h("b9 f8 bf 00 01 2d 13 00 14 01"))
        assert await panel.read(4) == F.ACK
        await link.send(F.LOGOUT)
        assert await panel.read(4) == F.LOGOUT
        assert await panel.read_quiet() == b""  # nothing was ACKed twice


async def test_ack_and_reply_in_one_segment_are_both_seen() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await link.send(F.LOGIN)
        await panel.read(4)
        await panel.write(F.ACK + INFO)  # one write, so both are parsed in one go
        assert await link.expect(F.is_ack, 2) == F.ACK
        assert await link.expect(is_type(0x3C), 2) == INFO


async def test_expect_takes_the_first_match_and_does_not_replay_what_it_skipped() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await panel.write(STATUS + F.ACK_PL + INFO + BUSY + DATA)
        assert await link.expect(is_type(0x3C), 2) == INFO  # skips the status and the ACK
        assert await link.expect(is_type(0x3F), 2) == DATA  # later frames are still there
        for skipped in (is_type(0xA5), F.is_ack, F.is_busy, is_type(0x3C), is_type(0x3F)):
            assert await link.expect(skipped, 0.03) is None  # skipped or taken: gone either way


async def test_an_expect_that_times_out_has_used_up_what_it_looked_at() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await panel.write(STATUS + DATA)
        assert await link.expect(is_type(0x3C), 0.15) is None
        assert await link.expect(is_type(0x3F), 0.05) is None


async def test_expect_returns_frames_in_arrival_order() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        first = F.build(0x3F, bytes([0x00, 0x01, 1, 0xAA]))
        second = F.build(0x3F, bytes([0x00, 0x02, 1, 0xBB]))
        await panel.write(first + second)
        assert await link.expect(is_type(0x3F), 2) == first
        assert await link.expect(is_type(0x3F), 2) == second


async def test_expect_times_out_with_none() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        started = time.monotonic()
        assert await link.expect(lambda frame: True, 0.2) is None
        assert 0.18 <= time.monotonic() - started < 1.0
        await panel.write(STATUS)
        started = time.monotonic()
        assert await link.expect(is_type(0x3C), 0.2) is None  # traffic that does not match
        assert 0.18 <= time.monotonic() - started < 1.0
        assert await link.expect(lambda frame: True, 0) is None
        assert link.is_open


async def test_expect_wakes_as_soon_as_the_frame_arrives() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        waiter = asyncio.create_task(link.expect(is_type(0x3C), 5))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        started = time.monotonic()
        await panel.write(STATUS)
        await panel.write(INFO)
        assert await waiter == INFO
        assert time.monotonic() - started < 1.0


async def test_a_predicate_that_raises_does_not_break_the_link() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await panel.write(STATUS + INFO)

        def boom(frame: bytes) -> bool:
            raise KeyError("predicate bug")

        with pytest.raises(KeyError):
            await link.expect(boom, 1)
        assert await link.expect(is_type(0x3C), 1) == INFO


# ------------------------------------------------------------------------------ ACKs


async def _sent_once(link: PanelLink, panel: FakePanel) -> None:
    """Our first frame: only from here on does the link ACK what the panel sends."""
    await link.send(F.LOGIN)
    assert await panel.read(4) == F.LOGIN


async def test_nothing_is_acked_before_our_first_send() -> None:
    """Frames before our first send answer another master on the line, which ACKs them itself."""
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await panel.write(STATUS + INFO + BUSY + DATA)
        assert await link.expect(is_type(0x3F), 1) == DATA
        assert await panel.read_quiet() == b""
        await _sent_once(link, panel)
        await panel.write(INFO)
        assert await panel.read(4) == F.ACK
        await link.close()
        await link.open()  # a new connection (attempt) starts unsent again
        await panel.accept()
        await panel.write(INFO)
        assert await link.expect(is_type(0x3C), 1) == INFO
        assert await panel.read_quiet() == b""


async def test_frames_ha_does_not_ack_are_never_acked() -> None:
    images = F.build(0xF4, bytes(10))
    others = [h("0d 0b f4 0a"), F.build(0xC0, bytes(10)), F.build(0xE1, bytes(10))]
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await _sent_once(link, panel)
        await panel.write(b"".join(others) + images + INFO)
        assert await link.expect(is_type(0x3C), 2) == INFO
        assert await panel.read(4) == F.ACK  # the 3C only
        assert await panel.read_quiet() == b""


async def test_every_non_ack_frame_is_acked_exactly_once() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await _sent_once(link, panel)
        # Nobody is waiting in expect(): the ACK must not depend on it.
        await panel.write(STATUS + F.ACK_PL + ACK_PL2 + F.ACK + INFO + BUSY + F.LOGOUT + DATA)
        assert await panel.read(20) == F.ACK * 5  # status, info, busy, logout, data
        assert await panel.read_quiet() == b""
        # Looking at the frames afterwards does not ACK them again.
        assert await link.expect(is_type(0x3F), 1) == DATA
        assert await panel.read_quiet() == b""


async def test_ack_goes_out_before_the_callers_next_frame() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await link.send(F.LOGIN)
        await panel.read(4)
        await panel.write(F.ACK + INFO)
        await link.expect(is_type(0x3C), 2)
        command = F.write_req(0x90C, b"\x00")
        await link.send(command)
        assert await panel.read(4 + len(command)) == F.ACK + command


async def test_garbage_is_not_acked() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await _sent_once(link, panel)
        await panel.write(b"\x00\x11\x0d\x0a\x43" + INFO[:-2] + b"\x00\x0a")  # junk and a bad checksum
        assert await panel.read_quiet() == b""
        await panel.write(INFO)
        assert await link.expect(is_type(0x3C), 2) == INFO
        assert await panel.read(4) == F.ACK


# ------------------------------------------------------------------------ reassembly


async def test_frames_split_across_tcp_segments() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await _sent_once(link, panel)
        for value in INFO + DATA:
            await panel.write(bytes([value]))
            await asyncio.sleep(0.001)
        assert await link.expect(is_type(0x3C), 2) == INFO
        assert await link.expect(is_type(0x3F), 2) == DATA
        assert await panel.read(8) == F.ACK * 2


async def test_a_stale_partial_frame_cannot_swallow_what_follows() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port, partial_timeout=0.1) as link:
        await panel.accept()
        await panel.write(h("0d b0 03 35 f0 01 02"))  # promises 240 more bytes and stops
        await asyncio.sleep(0.25)
        await panel.write(F.ACK + INFO)
        assert await link.expect(is_type(0x3C), 1) == INFO


async def test_a_frame_that_pauses_briefly_is_still_put_together() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port, partial_timeout=1.0) as link:
        await panel.accept()
        await panel.write(DATA[:6])
        await asyncio.sleep(0.15)
        await panel.write(DATA[6:])
        assert await link.expect(is_type(0x3F), 1) == DATA


# -------------------------------------------------------------------------- on_frame


async def test_on_frame_sees_every_frame_in_order() -> None:
    seen: list[bytes] = []
    async with FakePanel() as panel, PanelLink(HOST, panel.port, on_frame=seen.append) as link:
        await panel.accept()
        sent = [STATUS, F.ACK_PL, INFO, BUSY, DATA]
        await panel.write(b"".join(sent))
        assert await link.expect(is_type(0x3F), 2) == DATA
        assert seen == sent  # including the ones expect() skipped, and the ACK
        assert all(type(frame) is bytes for frame in seen)


async def test_a_failing_on_frame_hook_does_not_stop_the_link() -> None:
    logger, lines = capture_logger("hook")
    calls: list[bytes] = []

    def hook(frame: bytes) -> None:
        calls.append(frame)
        raise RuntimeError("hook bug")

    async with FakePanel() as panel, PanelLink(HOST, panel.port, on_frame=hook, logger=logger) as link:
        await panel.accept()
        await _sent_once(link, panel)
        await panel.write(STATUS)
        await panel.write(INFO)
        assert await link.expect(is_type(0x3C), 2) == INFO
        assert calls == [STATUS, INFO]
        assert await panel.read(8) == F.ACK * 2
        assert any("on_frame hook failed" in line for line in lines)


# ------------------------------------------------------------- send clears the inbox


async def test_send_forgets_frames_that_arrived_before_it() -> None:
    seen: list[bytes] = []
    async with FakePanel() as panel, PanelLink(HOST, panel.port, on_frame=seen.append) as link:
        await panel.accept()
        await panel.write(F.ACK_PL + STATUS)  # somebody else's ACK, long before our command
        await until(lambda: len(seen) == 2)
        command = F.write_req(0x90C, b"\x00")
        await link.send(command)
        # No answer from the panel: the old ACK must not pass for one.
        assert await link.expect(F.is_ack, 0.15) is None
        await panel.write(F.ACK)
        assert await link.expect(F.is_ack, 1) == F.ACK


# -------------------------------------------------------------------- failure modes


async def test_not_open_raises_connection_error() -> None:
    link = PanelLink(HOST, 1)
    assert not link.is_open and link.last_rx_time is None
    with pytest.raises(ConnectionError):
        await link.send(F.LOGIN)
    with pytest.raises(ConnectionError):
        await link.expect(lambda frame: True, 0.1)
    with pytest.raises(ConnectionError):
        await link.wait_idle(0.01, 0.1)
    await link.close()  # closing a link that was never opened is fine
    await link.close()


async def test_open_refused_raises_connection_error() -> None:
    link = PanelLink(HOST, free_port())
    with pytest.raises(ConnectionError) as caught:
        await link.open(timeout=2)
    assert isinstance(caught.value.__cause__, OSError)
    assert not link.is_open
    await link.close()


async def test_open_timeout_raises_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*args: object, **kwargs: object):
        await asyncio.sleep(3600)

    monkeypatch.setattr(asyncio, "open_connection", never)
    link = PanelLink("192.0.2.1", 4001)
    started = time.monotonic()
    with pytest.raises(ConnectionError):
        await link.open(timeout=0.1)
    assert time.monotonic() - started < 1.0
    assert not link.is_open


async def test_peer_close_raises_from_expect_send_and_wait_idle() -> None:
    async with FakePanel() as panel:
        link = PanelLink(HOST, panel.port)
        await link.open()
        await panel.accept()
        await panel.drop()
        started = time.monotonic()
        with pytest.raises(ConnectionError):
            await link.expect(lambda frame: True, 5)
        assert time.monotonic() - started < 2.0  # it did not sit out the timeout
        assert not link.is_open
        with pytest.raises(ConnectionError):
            await link.send(F.LOGIN)
        with pytest.raises(ConnectionError):
            await link.wait_idle(0.01, 1)
        with pytest.raises(ConnectionError):
            await link.expect(lambda frame: True, 0)
        await link.close()
        await link.close()


async def test_peer_close_while_expect_is_waiting() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        waiter = asyncio.create_task(link.expect(is_type(0x3C), 5))
        await asyncio.sleep(0.05)
        await panel.drop()
        with pytest.raises(ConnectionError):
            await waiter


async def test_a_frame_that_arrived_before_the_peer_closed_is_still_returned() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await panel.write(STATUS + DATA)
        await panel.drop()
        await until(lambda: not link.is_open)
        assert await link.expect(is_type(0x3F), 1) == DATA
        with pytest.raises(ConnectionError):
            await link.expect(is_type(0x3F), 1)


async def test_local_close_wakes_a_waiting_expect() -> None:
    async with FakePanel() as panel:
        link = PanelLink(HOST, panel.port)
        await link.open()
        await panel.accept()
        waiter = asyncio.create_task(link.expect(is_type(0x3C), 5))
        await asyncio.sleep(0.05)
        await link.close()
        with pytest.raises(ConnectionError):
            await waiter


# ------------------------------------------------------------------ open, close, tasks


async def test_close_is_idempotent_and_leaves_no_task() -> None:
    before = asyncio.all_tasks()
    async with FakePanel() as panel:
        link = PanelLink(HOST, panel.port)
        await link.open()
        await panel.accept()
        assert len(asyncio.all_tasks() - before) >= 1  # the receiver is running
        await link.close()
        assert not link.is_open
        await link.close()
        await link.close()
        assert await panel.read_quiet(1) == b""  # the panel sees the connection end
        assert panel.reader.at_eof()
    await asyncio.sleep(0)
    assert asyncio.all_tasks() == before


async def test_open_twice_keeps_the_one_connection() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        await link.open()
        await link.open(timeout=1)
        await asyncio.sleep(0.05)
        assert panel.accepted == 1


async def test_reopen_after_close_and_after_a_lost_connection() -> None:
    async with FakePanel() as panel:
        link = PanelLink(HOST, panel.port)
        await link.open()
        await panel.accept()
        await panel.write(STATUS)
        assert await link.expect(is_type(0xA5), 1) == STATUS
        assert link.last_rx_time is not None
        await link.close()

        await link.open()
        await panel.accept()
        assert link.is_open and link.last_rx_time is None  # a clean start
        assert await link.expect(lambda frame: True, 0) is None
        await panel.write(INFO)
        assert await link.expect(is_type(0x3C), 1) == INFO

        await panel.drop()
        await until(lambda: not link.is_open)
        await link.open()  # no close() needed in between
        await panel.accept()
        await link.send(F.LOGIN)
        assert await panel.read(4) == F.LOGIN
        assert panel.accepted == 3
        await link.close()


async def test_close_flushes_the_last_frame() -> None:
    async with FakePanel() as panel:
        link = PanelLink(HOST, panel.port)
        await link.open()
        await panel.accept()
        await link.send(F.LOGOUT)
        await link.close()
        assert await panel.read(4) == F.LOGOUT


async def test_cancelling_expect_leaves_the_link_usable() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        waiter = asyncio.create_task(link.expect(is_type(0x3C), 5))
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await panel.write(INFO)
        assert await link.expect(is_type(0x3C), 1) == INFO


def test_a_link_can_be_reused_from_a_second_event_loop() -> None:
    link: PanelLink | None = None

    async def one_round() -> None:
        nonlocal link
        async with FakePanel() as panel:
            link = link or PanelLink(HOST, panel.port)
            link._port = panel.port  # the second server listens on another port
            await link.open()
            await panel.accept()
            waiter = asyncio.create_task(link.expect(is_type(0x3C), 2))
            await asyncio.sleep(0.02)
            await link.send(F.LOGIN)
            await panel.write(INFO)
            assert await waiter == INFO
            await link.close()

    asyncio.run(one_round())
    asyncio.run(one_round())


# -------------------------------------------------------------------------- wait_idle


async def test_wait_idle_on_a_quiet_line() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        started = time.monotonic()
        assert await link.wait_idle(quiet=0.2, timeout=2) is True
        assert 0.15 <= time.monotonic() - started < 1.0  # quiet is counted from open()
        started = time.monotonic()
        assert await link.wait_idle(quiet=0.2, timeout=2) is True  # already quiet for that long
        assert time.monotonic() - started < 0.1
        assert link.last_rx_time is None


async def test_wait_idle_waits_for_traffic_to_stop() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()

        async def chatter() -> None:
            for _ in range(8):
                await panel.write(STATUS)
                await asyncio.sleep(0.05)

        talker = asyncio.create_task(chatter())
        await asyncio.sleep(0.02)
        started = time.monotonic()
        assert await link.wait_idle(quiet=0.2, timeout=5) is True
        elapsed = time.monotonic() - started
        await talker
        assert 0.45 <= elapsed < 2.0  # about 0.35 s of chatter, then 0.2 s of quiet
        assert time.monotonic() - link.last_rx_time >= 0.2


async def test_wait_idle_gives_up_on_a_busy_line() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        stop = asyncio.Event()

        async def chatter() -> None:
            while not stop.is_set():
                await panel.write(b"\x55")  # not even a frame: any byte counts
                await asyncio.sleep(0.03)

        talker = asyncio.create_task(chatter())
        started = time.monotonic()
        assert await link.wait_idle(quiet=0.2, timeout=0.5) is False
        assert 0.45 <= time.monotonic() - started < 1.5
        stop.set()
        await talker
        assert await link.wait_idle(quiet=0.1, timeout=2) is True


async def test_last_rx_time_follows_received_bytes() -> None:
    async with FakePanel() as panel, PanelLink(HOST, panel.port) as link:
        await panel.accept()
        assert link.last_rx_time is None
        before = time.monotonic()
        await panel.write(b"\x00")
        await until(lambda: link.last_rx_time is not None)
        first = link.last_rx_time
        assert before <= first <= time.monotonic()
        await asyncio.sleep(0.05)
        await panel.write(INFO)
        await until(lambda: link.last_rx_time != first)
        assert link.last_rx_time > first


# ---------------------------------------------------------------------------- logging

CODE = b"\xc7\x5e"
SECRET_DATA = b"\x9a\x9b\x9c\x9d"


async def test_log_lines_never_carry_a_code() -> None:
    logger, lines = capture_logger("default")
    async with FakePanel() as panel, PanelLink(HOST, panel.port, logger=logger) as link:
        await panel.accept()
        for frame in (
            F.delete_req(CODE, 0x03, 13),
            F.enrol_req(CODE, "104", "6329", 13),
            F.partition_req(CODE, 0x36, 13, 0x01),
            F.write_req(0x20E, SECRET_DATA),
        ):
            await link.send(frame)
            assert await panel.read(len(frame)) == frame  # the wire gets the real bytes
        # EEPROM data, then noise that holds the same bytes, then a frame cut short.
        await panel.write(F.build(0x3F, bytes([0x0E, 0x02, 4]) + SECRET_DATA))
        await panel.write(b"\x00" + SECRET_DATA + CODE + b"\x00")
        await panel.write(INFO)
        assert await link.expect(is_type(0x3C), 2) == INFO
    text = "\n".join(lines)
    assert "TX 0d b0 04 25 09 ** ** 01 ff 08 03 02 0c 00 43 ** 0a" in text
    assert "TX 0d b0 00 25 10 ** ** 01 ff 08 ff 09 31 30 34 36 33 32 39 0c 00 43 ** 0a" in text
    assert "TX 0d b0 00 42 0c ** ** 01 ff 08 0c 05 36 00 0c 00 01 43 ** 0a" in text
    assert "TX 0d 3d 0e 02 04 ** ** ** ** ** 0a" in text
    assert "RX 0d 3f 0e 02 04 ** ** ** ** ** 0a (acked)" in text
    assert "RX 0d 3c fd 0a 00 00 3f 08 01 00 00 00 73 0a (acked)" in text
    for secret in ("c7", "5e", "9a", "9b", "9c", "9d"):
        assert secret not in text, secret
    assert "not part of a frame" in text  # the noise is counted, not printed


async def test_log_shows_eeprom_data_outside_the_given_sensitive_ranges() -> None:
    logger, lines = capture_logger("ranges")
    ranges = [(0x200, 0x21F)]
    async with FakePanel() as panel, PanelLink(HOST, panel.port, logger=logger, sensitive_ranges=ranges) as link:
        await panel.accept()
        await link.send(F.write_req(0x90C, b"\x00"))
        await link.send(F.write_req(0x20E, SECRET_DATA))
        await panel.write(DATA + F.build(0x3F, bytes([0x0E, 0x02, 4]) + SECRET_DATA))
        assert await link.expect(lambda frame: frame[2:4] == b"\x0e\x02", 2) is not None
    text = "\n".join(lines)
    assert "TX 0d 3d 0c 09 01 00 ac 0a" in text
    assert "TX 0d 3d 0e 02 04 ** ** ** ** ** 0a" in text
    assert "RX 0d 3f ea b8 0a b9 f8 bf 00 01 2d 13 00 14 01 4a 0a (acked)" in text
    assert "RX 0d 3f 0e 02 04 ** ** ** ** ** 0a (acked)" in text
    assert "9a" not in text and "9d" not in text


async def test_no_frame_formatting_when_debug_is_off() -> None:
    logger, lines = capture_logger("quiet")
    logger.setLevel(logging.INFO)
    async with FakePanel() as panel, PanelLink(HOST, panel.port, logger=logger) as link:
        await panel.accept()
        await link.send(F.LOGIN)
        await panel.write(INFO)
        assert await link.expect(is_type(0x3C), 2) == INFO
    assert lines == []
