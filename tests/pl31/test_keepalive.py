"""update.php JSON keep-alive (SPEC 13): the cloud shows the panel online only while it is polled.

A local fake HTTP server on 127.0.0.1 stands in for https://<cloud host>:8443/scripts/update.php.
The cloud_uplink.py wiring tests reuse the Home Assistant stand-ins from test_cloud_uplink.py.
"""

import asyncio
import base64
import contextlib
import json
import logging

import pytest

from pl31 import keepalive as ka
from test_cloud_uplink import _entry, _options, _reset, _servers, cu, FakeHass  # noqa: F401  fixtures

PANEL = "1A2B3C"


class FakeUpdatePhp:
    """Minimal HTTP/1.1 server: records each POST, answers with the next canned reply."""

    def __init__(self, replies=None, status=200, chunked=False):
        self.requests: list[tuple[str, dict, bytes]] = []
        self.replies = list(replies or [])
        self.status = status
        self.chunked = chunked
        self.server = None
        self.event = asyncio.Event()

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/scripts/update.php"

    async def _handle(self, r, w):
        try:
            head = await r.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, _, v = line.partition(":")
                    headers[k.strip().lower()] = v.strip()
            body = await r.readexactly(int(headers.get("content-length", "0")))
            self.requests.append((lines[0], headers, body))
            reply = self.replies.pop(0) if self.replies else {"ka_time": 10, "version": 3}
            data = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
            if self.chunked:
                mid = len(data) // 2
                payload = b"".join(f"{len(p):x}\r\n".encode() + p + b"\r\n" for p in (data[:mid], data[mid:])) + b"0\r\n\r\n"
                hdr = "Transfer-Encoding: chunked\r\n"
            else:
                payload = data
                hdr = f"Content-Length: {len(data)}\r\n"
            w.write(f"HTTP/1.1 {self.status} X\r\nContent-Type: application/json\r\n{hdr}Connection: close\r\n\r\n".encode() + payload)
            await w.drain()
        finally:
            self.event.set()
            w.close()

    async def wait(self, n, timeout=5):
        async def _w():
            while len(self.requests) < n:
                self.event.clear()
                await self.event.wait()

        await asyncio.wait_for(_w(), timeout)

    def close(self):
        self.server.close()


# ------------------------------------------------------------------ pure helpers


def test_body_has_every_field_in_the_live_order_and_a_fresh_token():
    a, b = json.loads(ka.build_body("1a2b3c")), json.loads(ka.build_body("1A2B3C"))
    assert list(a) == ["account", "hw_ver", "iface", "panel_id", "sw_ver", "token", "upgrade_status", "var_ver", "version"]
    assert {k: v for k, v in a.items() if k != "token"} == {
        "account": "000000", "hw_ver": "plink3_1", "iface": "eth0", "panel_id": "1A2B3C",
        "sw_ver": "7.6.94.14", "upgrade_status": 21, "var_ver": "uk", "version": 3,
    }
    assert len(base64.b64decode(a["token"]["value"])) == 32 and a["token"] != b["token"]
    assert b" " not in ka.build_body(PANEL)  # compact, as jq -c sends it


@pytest.mark.parametrize(
    ("reply", "want"),
    [
        ({"ka_time": 10}, 10), ({"ka_time": 1}, 5), ({"ka_time": 600}, 60), ({"ka_time": "20"}, 20),
        ({}, 10), (None, 10), ({"ka_time": "x"}, 10), ({"ka_time": float("nan")}, 10),
        ({"ka_time": -3}, 10), ({"ka_time": 0}, 10), ({"ka_time": True}, 10), ([], 10),
    ],
)
def test_interval_from_ka_time_is_clamped(reply, want):
    assert ka.next_interval(reply) == want


def test_connect_command_is_recognised():
    assert ka.wants_connect({"cmds": [{"name": "connect", "params": {"port": 5001}}], "ka_time": 10})
    assert not ka.wants_connect({"ka_time": 10}) and not ka.wants_connect({"cmds": "junk"})


def test_certificate_is_not_verified_by_default():
    k = ka.UpdateKeepAlive("https://52.58.105.181:8443/scripts/update.php", PANEL)
    assert k.verify_ssl is False


# ------------------------------------------------------------------ against a fake update.php


@pytest.mark.asyncio
async def test_poll_posts_the_body_and_records_the_reply(caplog):
    caplog.set_level(logging.DEBUG)
    srv = await FakeUpdatePhp([{"cmds": [{"name": "connect", "params": {"port": 5001}}], "ka_time": 7, "version": 3, "echo": PANEL}]).start()
    ok = []
    k = ka.UpdateKeepAlive(srv.url, "1a2b3c", on_success=lambda: ok.append(1))
    try:
        reply = await k.poll_once()
        assert reply["ka_time"] == 7 and k.last_success is not None and ok == [1]
        line, headers, body = srv.requests[0]
        assert line == "POST /scripts/update.php HTTP/1.1"
        assert headers["content-type"] == "application/x-www-form-urlencoded"
        assert "user-agent" not in headers  # curl -A '' sends none
        assert headers["host"].startswith("127.0.0.1")
        assert json.loads(body)["panel_id"] == PANEL
        assert PANEL not in caplog.text and "****3C" in caplog.text  # DEBUG shows the reply, masked
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_chunked_reply_is_read():
    srv = await FakeUpdatePhp([{"ka_time": 9, "version": 3}], chunked=True).start()
    try:
        assert (await ka.UpdateKeepAlive(srv.url, PANEL).poll_once())["ka_time"] == 9
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_run_polls_again_after_ka_time_with_a_new_token(monkeypatch):
    monkeypatch.setattr(ka, "KA_MIN", 0.01)
    srv = await FakeUpdatePhp([{"ka_time": 0.05}, {"ka_time": 0.05}, {"ka_time": 0.05}]).start()
    k = ka.UpdateKeepAlive(srv.url, PANEL)
    task = k.start()
    try:
        assert task.get_name() == "pl31-keepalive"
        await srv.wait(3)
        tokens = {json.loads(b)["token"]["value"] for _, _, b in srv.requests}
        assert len(tokens) == 3 and k.polls >= 3
    finally:
        await k.stop()
        srv.close()
    assert task.done() and k._task is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["status", "json", "refused", "timeout"])
async def test_failures_never_raise_and_warn_only_after_n_in_a_row(bad, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    srv = await FakeUpdatePhp([b"not json"] * 10, status=500 if bad == "status" else 200).start()
    url = srv.url
    if bad == "refused":
        srv.close()
        await srv.server.wait_closed()
    hang = None
    if bad == "timeout":
        async def _hang(r, w):
            await asyncio.sleep(10)
        hang = await asyncio.start_server(_hang, "127.0.0.1", 0)
        url = f"http://127.0.0.1:{hang.sockets[0].getsockname()[1]}/scripts/update.php"
    k = ka.UpdateKeepAlive(url, PANEL, timeout=0.2, warn_after=3)
    try:
        for i in range(2):
            assert await k.poll_once() is None
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert await k.poll_once() is None
        warns = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warns) == 1 and "3" in warns[0] and k.failures == 3 and k.last_success is None
        assert await k.poll_once() is None  # no new warning for every further failure
        assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1
        assert PANEL not in caplog.text
    finally:
        srv.close()
        if hang:
            hang.close()


@pytest.mark.asyncio
async def test_success_resets_the_failure_count(caplog):
    srv = await FakeUpdatePhp([b"junk", b"junk", {"ka_time": 10}]).start()
    k = ka.UpdateKeepAlive(srv.url, PANEL, warn_after=2)
    try:
        await k.poll_once()
        await k.poll_once()
        assert k.failures == 2
        assert await k.poll_once() is not None and k.failures == 0
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_stop_during_a_slow_poll_leaves_no_task():
    async def _hang(r, w):
        await asyncio.sleep(10)

    hang = await asyncio.start_server(_hang, "127.0.0.1", 0)
    k = ka.UpdateKeepAlive(f"http://127.0.0.1:{hang.sockets[0].getsockname()[1]}/x", PANEL, timeout=30)
    task = k.start()
    await asyncio.sleep(0.1)
    await asyncio.wait_for(k.stop(), 1)
    assert task.done()
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "pl31-keepalive" and not t.done()]
    await k.stop()  # twice is fine
    hang.close()


# ------------------------------------------------------------------ wiring into cloud_uplink.py


def _ka_tasks():
    return [t for t in asyncio.all_tasks() if t.get_name() == "pl31-keepalive" and not t.done()]


@pytest.mark.asyncio
async def test_uplink_url_comes_from_the_cloud_host(cu):
    assert cu.KEEPALIVE_URL.format(host="visonic.tycomonitor.com") == "https://visonic.tycomonitor.com:8443/scripts/update.php"


@pytest.mark.asyncio
async def test_uplink_polls_update_php_and_shows_the_last_keepalive(cu, monkeypatch):
    php = await FakeUpdatePhp([{"ka_time": 10, "version": 3}] * 5).start()
    monkeypatch.setattr(cu, "KEEPALIVE_URL", php.url.replace("127.0.0.1", "{host}"))
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    up = cu.VisonicCloudUplink(FakeHass(), _entry(esp_port, _options(cu, cloud_port)), "x")
    states = []
    up.async_add_listener(lambda: states.append(1))
    try:
        assert up.attributes == {} or up.attributes.get("last_keepalive") is None
        assert await up.async_start()
        assert up.attributes["last_keepalive"] is None
        await php.wait(1)
        await asyncio.sleep(0.05)
        assert json.loads(php.requests[0][2])["panel_id"] == PANEL
        assert up.attributes["last_keepalive"] and len(_ka_tasks()) == 1
        n = len(states)
        up._keepalive_ok()  # a second success within ATTRIBUTE_REFRESH does not write the state again
        assert len(states) == n
        await up.async_stop()
        assert _ka_tasks() == []
    finally:
        await up.async_stop()
        php.close()
        esp_srv.close()
        cloud_srv.close()


@pytest.mark.asyncio
async def test_keepalive_runs_while_the_cloud_link_is_paused(cu, monkeypatch):
    monkeypatch.setattr(cu, "KEEPALIVE_URL", "http://{host}:9/scripts/update.php")
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    up = cu.VisonicCloudUplink(FakeHass(), _entry(esp_port, _options(cu, cloud_port)), "x")
    try:
        assert await up.async_start()
        await wait(1)
        up._session.set_paused(True, "test")
        await asyncio.sleep(0.05)
        assert len(_ka_tasks()) == 1
    finally:
        await up.async_stop()
        esp_srv.close()
        cloud_srv.close()
    assert _ka_tasks() == []


@pytest.mark.asyncio
async def test_cancelled_supervisor_takes_the_keepalive_with_it(cu, monkeypatch):
    monkeypatch.setattr(cu, "KEEPALIVE_URL", "http://{host}:9/scripts/update.php")
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    up = cu.VisonicCloudUplink(FakeHass(), _entry(esp_port, _options(cu, cloud_port)), "x")
    try:
        assert await up.async_start()
        await wait(1)
        assert len(_ka_tasks()) == 1
        sup = up._task
        sup.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sup
        assert _ka_tasks() == []
    finally:
        await up.async_stop()
        esp_srv.close()
        cloud_srv.close()


def test_docs_mention_the_keepalive():
    from test_cloud_uplink import REPO

    for doc in ("README.md", "info.md"):
        text = (REPO / doc).read_text()
        section = text[text.index("### Visonic Cloud Uplink"):]
        section = section[: section.index("\n### ", 1)]
        assert ":8443/scripts/update.php" in section and "last_keepalive" in section
