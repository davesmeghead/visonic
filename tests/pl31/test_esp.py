"""EspStreamTransport: dead-link detection, keepalive, read-only mode and callback safety."""

import asyncio
import socket

import pytest

from pl31.esp import EspStreamTransport

pytestmark = pytest.mark.asyncio


async def _server(handler):
    srv = await asyncio.start_server(handler, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1]


async def test_silent_link_is_redialled():
    conns = []

    async def client(r, w):
        conns.append(w)
        await r.read()

    srv, port = await _server(client)
    events = []
    t = EspStreamTransport("127.0.0.1", port, reconnect_delay=0.05, rx_idle=0.3)
    t.on_connection = events.append
    t.start()
    await asyncio.sleep(1.0)
    await t.stop()
    srv.close()
    assert len(conns) >= 2
    assert events[:3] == [True, False, True]


async def test_watchdog_off_keeps_quiet_link():
    conns = []

    async def client(r, w):
        conns.append(w)
        await r.read()

    srv, port = await _server(client)
    t = EspStreamTransport("127.0.0.1", port, reconnect_delay=0.05, rx_idle=0)
    t.start()
    await asyncio.sleep(0.5)
    assert t.connected
    await t.stop()
    srv.close()
    assert len(conns) == 1


async def test_keepalive_enabled_on_socket():
    async def client(r, w):
        await r.read()

    srv, port = await _server(client)
    t = EspStreamTransport("127.0.0.1", port)
    t.start()
    await asyncio.wait_for(t.connected_event.wait(), 2)
    sock = t._writer.get_extra_info("socket")
    assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
    await t.stop()
    srv.close()


async def test_read_only_refuses_writes():
    got = bytearray()

    async def client(r, w):
        while data := await r.read(100):
            got.extend(data)

    srv, port = await _server(client)
    t = EspStreamTransport("127.0.0.1", port, read_only=True)
    t.start()
    await asyncio.wait_for(t.connected_event.wait(), 2)
    assert t.write(bytes.fromhex("0d a2 00 00 08 00 00 00 00 00 00 00 43 12 0a")) is False
    await asyncio.sleep(0.1)
    await t.stop()
    srv.close()
    assert not got


async def test_link_down_reported_before_close_completes(monkeypatch):
    async def client(r, w):
        await asyncio.sleep(0.1)
        w.close()

    srv, port = await _server(client)
    seen = []
    t = EspStreamTransport("127.0.0.1", port, reconnect_delay=5)
    t.on_connection = seen.append
    real = asyncio.StreamWriter.wait_closed

    async def slow_wait_closed(self):
        seen.append("wait_closed")
        await asyncio.sleep(0.2)
        await real(self)

    monkeypatch.setattr(asyncio.StreamWriter, "wait_closed", slow_wait_closed)
    t.start()
    await asyncio.sleep(0.25)
    assert seen[:3] == [True, False, "wait_closed"]
    assert t.write(b"\x0d\x02\xfd\x0a") is False
    await t.stop()
    srv.close()


async def test_connection_callback_failure_does_not_kill_transport():
    async def client(r, w):
        await r.read()

    srv, port = await _server(client)
    t = EspStreamTransport("127.0.0.1", port)

    def bad(up):
        raise RuntimeError("handler")

    t.on_connection = bad
    task = t.start()
    await asyncio.wait_for(t.connected_event.wait(), 2)
    await asyncio.sleep(0.05)
    assert not task.done()
    await t.stop()
    srv.close()


async def test_may_connect_holds_the_slot_free_until_allowed_and_closes_when_it_turns_false():
    conns = []

    async def client(r, w):
        conns.append(w)
        await r.read()

    srv, port = await _server(client)
    allowed = {"on": False}
    events = []
    t = EspStreamTransport("127.0.0.1", port, reconnect_delay=0.05, rx_idle=0, may_connect=lambda: allowed["on"], may_connect_poll=0.05)
    t.on_connection = events.append
    t.start()
    await asyncio.sleep(0.3)
    assert conns == [] and not t.connected  # HA's own connection is not up: no slot taken
    allowed["on"] = True
    await asyncio.sleep(0.3)
    assert len(conns) == 1 and t.connected
    allowed["on"] = False
    await asyncio.sleep(0.3)
    assert not t.connected and events == [True, False] and len(conns) == 1
    await t.stop()
    srv.close()


async def test_may_connect_keeps_the_rx_idle_watchdog():
    conns = []

    async def client(r, w):
        conns.append(w)
        await r.read()

    srv, port = await _server(client)
    t = EspStreamTransport("127.0.0.1", port, reconnect_delay=0.05, rx_idle=0.3, may_connect=lambda: True, may_connect_poll=0.05)
    t.start()
    await asyncio.sleep(1.0)
    await t.stop()
    srv.close()
    assert len(conns) >= 2
