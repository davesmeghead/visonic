"""CloudSession: ACK matching, update.php pacing, reconnect backoff and shutdown."""

import asyncio
import http.server
import math
import socket
import threading
import time

import pytest

from mocks import MockCloud
from pl31 import CloudSession, Uplink
from pl31.codec import PANEL_ACK, VIS_ACK, Pl31Reassembler, build_frame, build_panel_frame
from pl31.esp import EspStreamTransport

pytestmark = pytest.mark.asyncio

A5 = build_panel_frame(bytes.fromhex("a5 00 02 00 00 00 00 00 00 00 00 43"))


async def _raw_cloud():
    got, ev, conn = [], asyncio.Event(), {}

    async def client(r, w):
        conn["w"] = w
        reasm = Pl31Reassembler()
        while data := await r.read(4096):
            for f in reasm.feed(data):
                got.append(f)
                ev.set()

    srv = await asyncio.start_server(client, "127.0.0.1", 0)

    async def wait(n):
        while len(got) < n:
            ev.clear()
            await ev.wait()

    return srv, srv.sockets[0].getsockname()[1], got, wait, conn


async def test_duplicate_ack_of_retransmitted_id_does_not_clear_another_bba():
    srv, port, got, wait, conn = await _raw_cloud()
    s = CloudSession("127.0.0.1", port, "1A2B3C", ack_timeout=0.3, tick=0.02, max_retries=5)
    s.start()
    try:
        await asyncio.wait_for(wait(2), 3)
        assert [f.msg_id for f in got[:2]] == [1, 1]
        w = conn["w"]
        w.write(build_frame(VIS_ACK, 1, "0", "1A2B3C", PANEL_ACK))
        await w.drain()
        await asyncio.sleep(0.05)
        s.send_bba(A5)
        await asyncio.sleep(0.02)
        w.write(build_frame(VIS_ACK, 1, "0", "1A2B3C", PANEL_ACK))
        await w.drain()
        await asyncio.sleep(0.05)
        assert 2 in s._pending
        await asyncio.sleep(0.5)
        assert len([f for f in got if f.msg_id == 2]) >= 2
        w.write(build_frame(VIS_ACK, 2, "0", "1A2B3C", PANEL_ACK))
        await w.drain()
        await asyncio.sleep(0.05)
        assert not s._pending
    finally:
        await s.stop()
        srv.close()


async def test_ack_with_unknown_later_id_still_clears_oldest():
    srv, port, got, wait, conn = await _raw_cloud()
    s = CloudSession("127.0.0.1", port, "1A2B3C", ack_timeout=5, tick=0.02)
    s.start()
    try:
        await asyncio.wait_for(wait(1), 3)
        conn["w"].write(build_frame(VIS_ACK, 7, "0", "1A2B3C", PANEL_ACK))
        await conn["w"].drain()
        await asyncio.sleep(0.1)
        assert not s._pending
    finally:
        await s.stop()
        srv.close()


@pytest.mark.parametrize(
    "ka,expect",
    [(None, 7.0), (0.0, 7.0), (-5.0, 7.0), (math.nan, 7.0), (math.inf, 7.0), (0.001, 5.0), (5.0, 5.0), (60.0, 60.0), (1e6, 300.0)],
)
async def test_poll_delay_is_clamped(ka, expect):
    s = CloudSession.__new__(CloudSession)
    s.ka_time, s.ka_min, s.backoff_max = ka, 5.0, 300.0
    assert s._poll_delay(7.0) == expect


def _update_server(body: str):
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, hits


@pytest.mark.parametrize("ka", ["-5", "0.001", "nan", "inf"])
async def test_bad_ka_time_does_not_hot_loop_or_stall(ka):
    srv, hits = _update_server(f"status =4&ka_time ={ka}&request_for_connection =&allow =0&")
    url = f"http://127.0.0.1:{srv.server_address[1]}/scripts/update.php"
    s = CloudSession("127.0.0.1", 1, "1A2B3C", update_url=url, ka_min=0.4, backoff_max=0.4)
    task = asyncio.create_task(s._wait_for_summons(0.4))
    await asyncio.sleep(1.0)
    s._stop.set()
    s._kick.set()
    assert await asyncio.wait_for(task, 2) is False
    srv.shutdown()
    assert 2 <= len(hits) <= 4


async def test_stop_does_not_wait_for_a_hung_update_fetch():
    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    lsock.listen()
    url = f"http://127.0.0.1:{lsock.getsockname()[1]}/scripts/update.php"
    s = CloudSession("127.0.0.1", 1, "1A2B3C", update_url=url, update_timeout=30)
    s.start()
    await asyncio.sleep(0.3)
    t0 = time.monotonic()
    await s.stop()
    assert time.monotonic() - t0 < 1.0
    lsock.close()


async def test_stop_survives_a_failed_task():
    s = CloudSession("127.0.0.1", 1, "1A2B3C")

    async def boom():
        raise RuntimeError("boom")

    s.run = boom
    s.start()
    await asyncio.sleep(0.05)
    await s.stop()


async def test_esp_flapping_does_not_bypass_cloud_backoff():
    cloud = MockCloud()
    cloud.poll_after_hello = False
    await cloud.start()

    async def client(r, w):
        await asyncio.sleep(0.1)
        w.close()

    srv = await asyncio.start_server(client, "127.0.0.1", 0)
    t = EspStreamTransport("127.0.0.1", srv.sockets[0].getsockname()[1], reconnect_delay=0.2)
    s = CloudSession("127.0.0.1", cloud.port, "1A2B3C", backoff_initial=30, backoff_max=300, tick=0.02, resume_delay=0.05)
    Uplink(s, t)
    t.start()
    s.start()
    await asyncio.sleep(3.0)
    n = len(cloud.conns)
    await s.stop()
    await t.stop()
    await cloud.close()
    srv.close()
    assert n <= 1


async def test_esp_up_longer_than_resume_delay_still_keeps_the_cloud_backoff():
    """Review loop 4: a panel link that stays up past resume_delay, then drops, must not redial
    the cloud on every flap (a pause grows the backoff like any other close)."""
    cloud = MockCloud()
    cloud.poll_after_hello = False
    await cloud.start()

    async def client(r, w):
        await asyncio.sleep(1.0)  # the ESP / pyvisonic link stays up 1 s, then drops
        w.close()

    srv = await asyncio.start_server(client, "127.0.0.1", 0)
    t = EspStreamTransport("127.0.0.1", srv.sockets[0].getsockname()[1], reconnect_delay=0.2)
    s = CloudSession("127.0.0.1", cloud.port, "1A2B3C", backoff_initial=30, backoff_max=300, tick=0.02, resume_delay=0.5)
    Uplink(s, t)
    t.start()
    s.start()
    await asyncio.sleep(8.0)
    n = len(cloud.conns)
    await s.stop()
    await t.stop()
    await cloud.close()
    srv.close()
    assert n <= 1


async def test_esp_blip_does_not_cut_cloud_disconnect_backoff_short():
    cloud = MockCloud()
    cloud.poll_after_hello = False
    await cloud.start()

    async def client(r, w):
        await r.read()

    srv = await asyncio.start_server(client, "127.0.0.1", 0)
    t = EspStreamTransport("127.0.0.1", srv.sockets[0].getsockname()[1], reconnect_delay=0.1)
    s = CloudSession("127.0.0.1", cloud.port, "1A2B3C", backoff_initial=60, backoff_max=300, tick=0.02, resume_delay=0.05)
    u = Uplink(s, t)
    t.start()
    await asyncio.wait_for(t.connected_event.wait(), 2)
    s.start()
    await cloud.wait_for(lambda: cloud.conns)
    await asyncio.sleep(0.2)
    await cloud.disconnect(cloud.conns[0])
    await asyncio.sleep(0.5)
    u.on_panel_connection(False)
    u.on_panel_connection(True)
    await asyncio.sleep(1.0)
    n = len(cloud.conns)
    await s.stop()
    await t.stop()
    await cloud.close()
    srv.close()
    assert n == 1


async def test_resume_waits_for_the_panel_link_to_settle():
    cloud = MockCloud()
    cloud.poll_after_hello = False
    await cloud.start()

    class Panel:
        connected = False
        on_panel_frame = on_connection = None

        def write(self, d):
            return True

    s = CloudSession("127.0.0.1", cloud.port, "1A2B3C", tick=0.02, resume_delay=0.5)
    u = Uplink(s, Panel())
    s.start()
    await asyncio.sleep(0.1)
    u.on_panel_connection(True)
    await asyncio.sleep(0.3)
    assert not cloud.conns
    await cloud.wait_for(lambda: cloud.conns, 2)
    await s.stop()
    await cloud.close()


async def test_pause_during_update_poll_does_not_dial():
    class Slow(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(0.3)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"status =4&ka_time =5&request_for_connection =SCM&allow =0&")

        def log_message(self, *a):
            pass

    web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    dials = []

    async def client(r, w):
        dials.append(w)
        await r.read()

    cloud = await asyncio.start_server(client, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{web.server_address[1]}/scripts/update.php"
    s = CloudSession("127.0.0.1", cloud.sockets[0].getsockname()[1], "1A2B3C", update_url=url, tick=0.02)
    s.start()
    await asyncio.sleep(0.1)
    s.set_paused(True, "stealth")
    await asyncio.sleep(0.6)
    await s.stop()
    cloud.close()
    web.shutdown()
    assert dials == []


# --- reconnects (live: the cloud asks for a disconnect after each poll, 388 times in 5 h; the panel stays ONLINE) ---


@pytest.mark.parametrize("stable", [True, False])
async def test_cloud_requested_disconnect_reconnects_after_ten_seconds(stable):
    """The cloud hangs up after each poll: redial after CLOUD_DISCONNECT_RECONNECT (10 s), every
    time, without growing the backoff (300 s would outlast the cloud's ~4 min offline timer)."""
    from pl31.session import CLOUD_DISCONNECT, CLOUD_DISCONNECT_RECONNECT

    assert CLOUD_DISCONNECT_RECONNECT == 10.0
    s = CloudSession("127.0.0.1", 1, "1A2B3C", backoff_initial=1, backoff_max=300, stable_after=0.0 if stable else 1e9)
    reasons = [CLOUD_DISCONNECT] * 5 + ["closed by cloud", "closed by cloud"]
    holds: list[float] = []

    def hold_off(delay: float) -> None:
        holds.append(delay)  # recorded, not waited: the loop dials again at once

    async def serve(reader, writer):
        if not reasons:
            await asyncio.sleep(10)
        s._session_requests = 1  # the cloud polled before it hung up, as it does live
        return reasons.pop(0)

    async def connect(*a, **k):
        return None, None

    s._hold_off = hold_off
    s._serve = serve
    real_open = asyncio.open_connection
    asyncio.open_connection = connect
    try:
        task = asyncio.create_task(s.run())
        for _ in range(200):
            if len(holds) >= 7:
                break
            await asyncio.sleep(0.01)
        await s.stop(grace=0.1)
        task.cancel()
    finally:
        asyncio.open_connection = real_open
    assert holds[:5] == [10.0] * 5
    # the backoff did not grow meanwhile: a real failure afterwards starts at backoff_initial
    assert holds[5:7] == ([1, 1] if stable else [1, 2])


async def _run_closes(closes):
    """Drive CloudSession.run through (reason, requests) closes; return the hold-offs it chose."""
    s = CloudSession("127.0.0.1", 1, "1A2B3C", backoff_initial=5, backoff_max=300, stable_after=60.0)
    todo = list(closes)
    holds: list[float] = []

    async def serve(reader, writer):
        if not todo:
            await asyncio.sleep(10)
        reason, requests = todo.pop(0)
        s._session_requests = requests
        return reason

    async def connect(*a, **k):
        return None, None

    s._hold_off = holds.append
    s._serve = serve
    real_open = asyncio.open_connection
    asyncio.open_connection = connect
    try:
        task = asyncio.create_task(s.run())
        for _ in range(300):
            if len(holds) >= len(closes):
                break
            await asyncio.sleep(0.01)
        await s.stop(grace=0.1)
        task.cancel()
    finally:
        asyncio.open_connection = real_open
    return holds


async def test_a_served_poll_resets_a_grown_backoff():
    """Live sessions never reach stable_after (the cloud hangs up ~5 s after its poll), so a
    session in which the cloud made a request must reset the backoff, or it ratchets up for good."""
    from pl31.session import CLOUD_DISCONNECT, PAUSED

    holds = await _run_closes([(PAUSED, 0)] * 4 + [(CLOUD_DISCONNECT, 1), (PAUSED, 0)])
    assert holds[:4] == [5, 10, 20, 40]
    assert holds[4] == 10.0
    assert holds[5] == 5  # back to backoff_initial, not 80


async def test_a_cloud_that_hangs_up_without_a_request_backs_off():
    """AD 0A straight after connecting (the cloud rejects us) is not the normal poll cadence."""
    from pl31.session import CLOUD_DISCONNECT

    holds = await _run_closes([(CLOUD_DISCONNECT, 0)] * 4)
    assert holds == [5, 10, 20, 40]


@pytest.mark.parametrize("reason", ["no ACK for 0003 after 3 attempts", "NAK for 0003 after 3 attempts"])
async def test_no_ack_and_nak_do_not_reset_the_backoff(reason):
    s = CloudSession("127.0.0.1", 1, "1A2B3C", backoff_initial=1, backoff_max=300, stable_after=0.0)
    assert s._next_backoff(8.0, reason, stable=True) == 16.0
    assert s._next_backoff(8.0, "closed by cloud", stable=True) == 2.0  # a stable link that just dropped starts again


async def test_default_backoff_max_is_five_minutes():
    assert CloudSession("127.0.0.1", 1, "1A2B3C").backoff_max == 300.0


async def test_debug_raw_frames_mask_the_panel_id(caplog):
    """INFO shows ****3C; the DEBUG raw hex of every TX and RX frame must not spell the id out."""
    import logging

    from pl31.codec import parse_frame

    caplog.set_level(logging.DEBUG, logger="pl31")
    s = CloudSession("127.0.0.1", 1, "1A2B3C")

    class Writer:
        def __init__(self):
            self.data = []

        def write(self, d):
            self.data.append(d)

        def is_closing(self):
            return False

    s._writer = Writer()
    s.send_ack(5, PANEL_ACK)
    s.send_bba(A5)
    await s._handle(parse_frame(build_frame(VIS_ACK, 1, "0", "1A2B3C", PANEL_ACK)))
    await s._handle(parse_frame(build_frame("VIS-BBA", 7, "0", "1A2B3C", bytes.fromhex("0d a2 00 00 08 00 00 00 00 00 00 00 43 12 0a"))))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "raw=" in text and "****3C" in text
    assert "1A2B3C" not in text.upper()
    assert b"1A2B3C".hex(" ") not in text.lower() and b"1a2b3c".hex(" ") not in text.lower()
