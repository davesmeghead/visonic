"""End to end: mock cloud (replaying the live capture) <-> Uplink <-> mock ESP/panel, all on 127.0.0.1."""

import asyncio
import contextlib
import logging
import http.server
import threading
import urllib.parse

import pytest

from mocks import A2_STATUS, A5_STATUS, A5_ZONES, AB_KEEPALIVE, MockCloud, MockEsp
from pl31 import CloudSession, Uplink
from pl31.codec import (
    DISCONNECT_PAYLOAD,
    HELLO_PAYLOAD,
    PANEL_ACK,
    PANEL_ACK_PLINK,
    VIS_ACK,
    VIS_BBA,
    build_panel_frame,
)
from pl31.esp import EspStreamTransport

pytestmark = pytest.mark.asyncio


@contextlib.asynccontextmanager
async def rig(cloud_kwargs=None, esp_kwargs=None, uplink_kwargs=None, session_kwargs=None, start_session=True):
    cloud = MockCloud(**(cloud_kwargs or {}))
    esp = MockEsp(**(esp_kwargs or {}))
    await cloud.start()
    await esp.start()
    transport = EspStreamTransport("127.0.0.1", esp.port, reconnect_delay=0.1)
    skw = dict(backoff_initial=0.1, backoff_max=0.4, ack_timeout=1.0, tick=0.02, connect_timeout=2.0, resume_delay=0.05)
    skw.update(session_kwargs or {})
    session = CloudSession("127.0.0.1", cloud.port, "1A2B3C", **skw)
    ukw = dict(window=0.3, max_window=2.0, ack_wait=0.2, quiet_rx=0.0, quiet_after_frame=0.05)
    ukw.update(uplink_kwargs or {})
    uplink = Uplink(session, transport, **ukw)
    transport.start()
    await asyncio.wait_for(transport.connected_event.wait(), 2)
    await asyncio.wait_for(esp.connected.wait(), 2)
    if start_session:
        session.start()
    try:
        yield cloud, esp, session, uplink
    finally:
        await session.stop()
        await transport.stop()
        await cloud.close()
        await esp.close()


def bbas_with(cloud, payload):
    return [f for f in cloud.frames(VIS_BBA) if f.payload == payload]


async def test_a2_poll_reaches_panel_and_a5_reaches_cloud():
    async with rig() as (cloud, esp, session, uplink):
        await cloud.wait_for(lambda: bbas_with(cloud, A5_ZONES))
        await asyncio.sleep(0.4)

        hello = cloud.frames()[0]
        assert (hello.type, hello.msg_id, hello.account, hello.panel_id, hello.payload) == (
            VIS_BBA, 1, "000000", "1A2B3C", HELLO_PAYLOAD,
        )
        acks = [f for f in cloud.frames(VIS_ACK) if f.msg_id == 2]
        assert [a.payload for a in acks] == [PANEL_ACK_PLINK]

        a5 = [f for f in cloud.frames(VIS_BBA) if f.panel_cmd == 0xA5]
        assert [f.payload for f in a5] == [A5_STATUS, A5_ZONES]
        assert [f.msg_id for f in a5] == [3, 4]
        assert all(f.account == "000000" and f.panel_id == "1A2B3C" for f in a5)
        assert not bbas_with(cloud, AB_KEEPALIVE)
        assert not [f for f in cloud.frames(VIS_BBA) if f.panel_cmd == 0x02]

        assert bytes(esp.written) == A2_STATUS
        assert esp.panel_frames == [A2_STATUS]
        assert b"VIS" not in esp.written
        assert uplink.transactions == 1


async def test_cloud_acks_never_written_to_serial():
    async with rig() as (cloud, esp, session, uplink):
        await cloud.wait_for(lambda: bbas_with(cloud, A5_ZONES))
        conn = cloud.conns[0]
        await conn.send(VIS_ACK, 4, PANEL_ACK_PLINK)
        await conn.send(VIS_ACK, 77, PANEL_ACK)
        await asyncio.sleep(0.3)
        assert bytes(esp.written) == A2_STATUS
        assert PANEL_ACK not in esp.written and PANEL_ACK_PLINK not in esp.written


async def test_dry_run_writes_acks_and_forwards_nothing():
    async with rig(uplink_kwargs={"dry_run": True}) as (cloud, esp, session, uplink):
        await cloud.wait_for(lambda: cloud.frames(VIS_BBA))
        await asyncio.sleep(0.4)
        a7 = build_panel_frame(bytes.fromhex("a7 ff 00 00 00 00 00 00 00 00 00 43"))
        await esp.broadcast(A5_STATUS + PANEL_ACK + a7)
        await asyncio.sleep(0.5)
        assert bytes(esp.written) == b""
        assert not [f for f in cloud.frames(VIS_ACK) if f.msg_id == 2]
        assert [f.payload for f in cloud.frames(VIS_BBA)] == [HELLO_PAYLOAD]


async def test_cloud_resend_is_reacked_but_written_once():
    async with rig(cloud_kwargs={"resend_after": 0.15, "resends": 3}) as (cloud, esp, s, u):
        cloud.ignore_acks = True
        await cloud.wait_for(lambda: len([f for f in cloud.frames(VIS_ACK) if f.msg_id == 2]) >= 4)
        await asyncio.sleep(0.2)
        assert bytes(esp.written) == A2_STATUS
        assert u.transactions == 1


async def test_resend_after_unanswered_request_is_written_again():
    async with rig(cloud_kwargs={"resend_after": 0.5, "resends": 1}, esp_kwargs={"answer_a2": False}) as (c, esp, s, u):
        c.ignore_acks = True
        await asyncio.sleep(0.9)
        assert bytes(esp.written) == A2_STATUS * 2
        assert u.transactions == 2


async def test_queued_request_not_acked_and_dropped_when_cloud_link_goes():
    b0_24 = bytes.fromhex("0d b0 01 24 01 05 43 e0 0a")
    async with rig(esp_kwargs={"answer_a2": False}, uplink_kwargs={"window": 1.0}) as (cloud, esp, s, u):
        cloud.poll_after_hello = False
        await cloud.wait_for(lambda: cloud.frames(VIS_BBA))
        await asyncio.sleep(0.1)
        conn = cloud.conns[0]
        a2_id = await conn.send_bba(A2_STATUS, resend=False)
        b0_id = await conn.send_bba(b0_24, resend=False)
        await cloud.wait_for(lambda: a2_id in {f.msg_id for f in cloud.frames(VIS_ACK)})
        assert len(uplink_queue := u._queue) == 1 and uplink_queue[0].msg_id == b0_id
        await cloud.disconnect(conn)
        await asyncio.wait_for(conn.closed.wait(), 2)
        await asyncio.sleep(1.2)
        assert bytes(esp.written) == A2_STATUS
        assert [f.payload for f in cloud.frames(VIS_ACK) if f.msg_id == a2_id] == [PANEL_ACK_PLINK]
        assert not [f for f in cloud.frames(VIS_ACK) if f.msg_id == b0_id]


async def test_window_closes_and_unsolicited_not_forwarded():
    async with rig() as (cloud, esp, session, uplink):
        await cloud.wait_for(lambda: bbas_with(cloud, A5_ZONES))
        await asyncio.sleep(0.5)
        before = len(cloud.frames(VIS_BBA))
        late = build_panel_frame(bytes.fromhex("a5 00 04 01 00 00 00 00 00 00 00 43"))
        await esp.broadcast(late)
        await asyncio.sleep(0.3)
        assert len(cloud.frames(VIS_BBA)) == before


async def test_unsolicited_class_forwarded_when_configured():
    async with rig(uplink_kwargs={"unsolicited_types": {0xA5}}) as (cloud, esp, session, uplink):
        await cloud.wait_for(lambda: bbas_with(cloud, A5_ZONES))
        await asyncio.sleep(0.5)
        late = build_panel_frame(bytes.fromhex("a5 00 04 01 00 00 00 00 00 00 00 43"))
        await esp.broadcast(AB_KEEPALIVE + late)
        await cloud.wait_for(lambda: bbas_with(cloud, late))
        assert not bbas_with(cloud, AB_KEEPALIVE)


async def test_cloud_disconnect_is_acked_then_closed_and_reconnects(monkeypatch):
    import pl31.session

    monkeypatch.setattr(pl31.session, "CLOUD_DISCONNECT_RECONNECT", 0.2)  # 10 s in production
    async with rig() as (cloud, esp, session, uplink):
        await cloud.wait_for(lambda: bbas_with(cloud, A5_ZONES))
        await asyncio.sleep(0.4)
        conn = cloud.conns[0]
        cloud.poll_after_hello = False
        disc_id = await cloud.disconnect(conn)
        await asyncio.wait_for(conn.closed.wait(), 2)
        ack = [f for f in conn.frames if f.type == VIS_ACK and f.msg_id == disc_id]
        assert [f.payload for f in ack] == [PANEL_ACK]
        assert conn.frames[-1] == ack[0]
        assert DISCONNECT_PAYLOAD not in esp.written

        await cloud.wait_for(lambda: len(cloud.conns) == 2 and cloud.conns[1].frames)
        hello2 = cloud.conns[1].frames[0]
        assert (hello2.type, hello2.msg_id, hello2.payload) == (VIS_BBA, 1, HELLO_PAYLOAD)
        assert session.connections == 2


async def test_no_ack_from_cloud_resends_then_drops():
    async with rig(session_kwargs={"ack_timeout": 0.1, "max_retries": 2, "backoff_initial": 5}) as (cloud, e, s, u):
        cloud.ack_bbas = False
        await cloud.wait_for(lambda: cloud.conns)
        await asyncio.wait_for(cloud.conns[0].closed.wait(), 2)
        hellos = [f for f in cloud.conns[0].frames if f.payload == HELLO_PAYLOAD]
        assert [f.msg_id for f in hellos] == [1, 1, 1]
        assert not s.connected


async def test_stealth_on_download_traffic_and_resume():
    async with rig(uplink_kwargs={"stealth_idle": 5.0}) as (cloud, esp, session, uplink):
        await cloud.wait_for(lambda: bbas_with(cloud, A5_ZONES))
        await esp.broadcast(build_panel_frame(bytes.fromhex("3c 00 00 00 00 00 00 00 00 00 00")))
        await asyncio.wait_for(cloud.conns[0].closed.wait(), 2)
        assert uplink.stealth and session.paused
        await asyncio.sleep(0.4)
        assert len(cloud.conns) == 1
        await esp.broadcast(bytes.fromhex("0d 0f f0 0a"))
        await cloud.wait_for(lambda: len(cloud.conns) == 2 and cloud.conns[1].frames)
        assert not uplink.stealth


async def test_manual_stealth_blocks_reconnect():
    async with rig() as (cloud, esp, session, uplink):
        await cloud.wait_for(lambda: cloud.conns and cloud.conns[0].frames)
        uplink.set_stealth(True, "test")
        await asyncio.wait_for(cloud.conns[0].closed.wait(), 2)
        await asyncio.sleep(0.4)
        assert len(cloud.conns) == 1
        uplink.set_stealth(False, "test")
        await cloud.wait_for(lambda: len(cloud.conns) == 2)


async def test_stop_is_clean_while_connected():
    async with rig() as (cloud, esp, session, uplink):
        await cloud.wait_for(lambda: cloud.conns and cloud.conns[0].frames)
    assert not session.connected


class _UpdateHandler(http.server.BaseHTTPRequestHandler):
    queries: list = []

    def do_GET(self):
        _UpdateHandler.queries.append(urllib.parse.urlparse(self.path))
        body = b"status =4&ka_time =5&request_for_connection =SCM&allow =0&"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


async def test_update_php_poll_then_connect():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _UpdateHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _UpdateHandler.queries.clear()
    url = f"http://127.0.0.1:{srv.server_address[1]}/scripts/update.php"
    try:
        async with rig(session_kwargs={"update_url": url, "update_params": {"ver_sw": "1"}}) as (cloud, e, session, u):
            await cloud.wait_for(lambda: cloud.conns and cloud.conns[0].frames)
            q = urllib.parse.parse_qs(_UpdateHandler.queries[0].query, keep_blank_values=True)
            assert _UpdateHandler.queries[0].path == "/scripts/update.php"
            assert q["serial"] == ["1a2b3c"] and q["id"] == ["1A2B3C"] and q["account"] == ["000000"]
            assert q["ver_sw"] == ["1"] and q["upgrade_status"] == ["0"] and q["configuration_status"] == ["0"]
            assert session.ka_time == 5
    finally:
        srv.shutdown()


async def test_stealth_ends_after_idle_without_exit_frame():
    async with rig(uplink_kwargs={"stealth_idle": 0.3}) as (cloud, esp, session, uplink):
        await cloud.wait_for(lambda: cloud.conns and cloud.conns[0].frames)
        await esp.broadcast(build_panel_frame(bytes.fromhex("3f 01 00 02 aa bb")))
        await asyncio.wait_for(cloud.conns[0].closed.wait(), 2)
        assert uplink.stealth
        await cloud.wait_for(lambda: len(cloud.conns) == 2 and cloud.conns[1].frames, timeout=3)
        assert not uplink.stealth and not session.paused


async def test_rx_watchdog_closes_silent_link():
    async with rig(session_kwargs={"rx_watchdog": 0.3, "backoff_initial": 5}) as (cloud, esp, session, uplink):
        cloud.poll_after_hello = False
        await cloud.wait_for(lambda: cloud.conns and cloud.conns[0].frames)
        await asyncio.wait_for(cloud.conns[0].closed.wait(), 2)
        assert not session.connected


async def test_keepalive_when_idle():
    async with rig(session_kwargs={"keepalive_interval": 0.2}) as (cloud, esp, session, uplink):
        cloud.poll_after_hello = False
        await cloud.wait_for(lambda: len([f for f in cloud.frames(VIS_BBA) if f.payload == HELLO_PAYLOAD]) >= 3)
        assert [f.msg_id for f in cloud.frames(VIS_BBA)][:3] == [1, 2, 3]


async def test_cloud_link_held_down_while_panel_link_down():
    async with rig(session_kwargs={"backoff_initial": 0.1}) as (cloud, esp, session, uplink):
        await cloud.wait_for(lambda: cloud.conns and cloud.conns[0].frames)
        await esp.close()
        await asyncio.wait_for(cloud.conns[0].closed.wait(), 2)
        await asyncio.sleep(0.4)
        assert session.paused and not uplink.panel_up
        assert len(cloud.conns) == 1


async def test_info_logs_mask_the_panel_id_and_update_replies_are_debug(caplog):
    caplog.set_level(logging.DEBUG)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _UpdateHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/scripts/update.php"
    try:
        async with rig(session_kwargs={"update_url": url}) as (cloud, e, session, u):
            await cloud.wait_for(lambda: cloud.conns and cloud.conns[0].frames)
            await cloud.conns[0].send(VIS_BBA, 50, A2_STATUS)  # no panel id check needed, any traffic
            await asyncio.sleep(0.2)
    finally:
        srv.shutdown()
    loud = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert any("****3C" in m for m in loud)  # the connect line names the panel by its last two characters
    assert not [m for m in loud if "1a2b3c" in m.lower()]
    assert not [m for m in loud if "update.php reply" in m]
    assert any("update.php reply" in r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG)
