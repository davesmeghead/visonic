"""PowerLink 3.1 update.php JSON keep-alive (SPEC 13).

The Visonic cloud shows the panel online only while the module POSTs a JSON keep-alive to
https://<server>:8443/scripts/update.php; about 4 minutes after the last poll it shows it offline
again. The 5001 VIS-* session alone does not keep it online. This polls alongside that session,
independent of its link state (and on through stealth, so the panel stays online).

Plain asyncio streams, no threads: stop() cancels a poll at once, whatever stage it is in.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
import contextlib
import json
import logging
import math
import os
import ssl
import time
from typing import Any
import urllib.parse

from .codec import mask_panel_id

log = logging.getLogger(__name__)

KA_MIN = 5.0  # seconds; the reply's ka_time is clamped to [KA_MIN, KA_MAX]
KA_MAX = 60.0
KA_DEFAULT = 10.0  # when the reply has no usable ka_time, and after a failed poll
WARN_AFTER = 3  # consecutive failures before a warning (each failure is logged at debug)
MAX_REPLY = 65536


def build_body(panel_id: str) -> bytes:
    """The live module's JSON body (compact, jq key order) with a fresh random token.

    The server accepts a fresh random token on every poll; a real module sends a new one each time.
    """
    token = base64.b64encode(os.urandom(32)).decode("ascii")
    body = {
        "account": "000000",
        "hw_ver": "plink3_1",
        "iface": "eth0",
        "panel_id": str(panel_id).upper(),
        "sw_ver": "7.6.94.14",
        "token": {"value": token},
        "upgrade_status": 21,
        "var_ver": "uk",
        "version": 3,
    }
    return json.dumps(body, separators=(",", ":")).encode("ascii")


def next_interval(reply: Any) -> float:
    """Seconds to the next poll: the reply's ka_time clamped to [KA_MIN, KA_MAX], else KA_DEFAULT."""
    ka = reply.get("ka_time") if isinstance(reply, dict) else None
    if isinstance(ka, bool):
        return KA_DEFAULT
    try:
        value = float(ka)
    except (TypeError, ValueError):
        return KA_DEFAULT
    if not math.isfinite(value) or value <= 0:
        return KA_DEFAULT
    return min(max(value, KA_MIN), KA_MAX)


def wants_connect(reply: Any) -> bool:
    """True when the reply carries a 'connect' command (the cloud asks for the 5001 session)."""
    cmds = reply.get("cmds") if isinstance(reply, dict) else None
    if not isinstance(cmds, list):
        return False
    return any(isinstance(c, dict) and c.get("name") == "connect" for c in cmds)


def _unverified_context() -> ssl.SSLContext:
    # No CA store is loaded, so this does not block the event loop.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def _read_reply(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    head = await reader.readuntil(b"\r\n\r\n")
    if len(head) > MAX_REPLY:
        raise ValueError("reply headers too long")
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/"):
        raise ValueError(f"bad status line {lines[0][:40]!r}")
    status = int(parts[1])
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()
    if "chunked" in headers.get("transfer-encoding", "").lower():
        body = b""
        while True:
            size = int((await reader.readuntil(b"\r\n")).split(b";")[0].strip() or b"0", 16)
            if size == 0:
                break
            if len(body) + size > MAX_REPLY:
                raise ValueError("reply too long")
            body += await reader.readexactly(size)
            await reader.readexactly(2)
        return status, body
    if "content-length" in headers:
        length = int(headers["content-length"])
        if length > MAX_REPLY:
            raise ValueError("reply too long")
        return status, await reader.readexactly(length)
    return status, await reader.read(MAX_REPLY)


class UpdateKeepAlive:
    """POSTs the JSON keep-alive to update.php every ka_time seconds. Never raises out of run()."""

    def __init__(
        self,
        url: str,
        panel_id: str,
        *,
        verify_ssl: bool = False,
        timeout: float = 10.0,
        warn_after: int = WARN_AFTER,
        on_success: Callable[[], None] | None = None,
    ) -> None:
        self.url = url
        self.panel_id = str(panel_id).upper()
        # The server presents a certificate that does not match its IP, and a 'connect.*' SNI gets
        # a 405, so the live module (and curl -k) do not verify it. Internal flag, off by default.
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self.warn_after = max(1, int(warn_after))
        self.on_success = on_success
        self.last_success: float | None = None  # wall clock of the last good reply
        self.last_reply: dict | None = None
        self.polls = 0
        self.failures = 0  # consecutive
        self._task: asyncio.Task | None = None
        self._ctx: ssl.SSLContext | None = None
        parsed = urllib.parse.urlsplit(url)
        self._https = parsed.scheme == "https"
        self._host = parsed.hostname or ""
        self._port = parsed.port or (443 if self._https else 80)
        self._path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        host_header = f"[{self._host}]" if ":" in self._host else self._host
        self._host_header = host_header if parsed.port is None else f"{host_header}:{parsed.port}"

    def _mask(self, text: str) -> str:
        masked = mask_panel_id(self.panel_id)
        return text.replace(self.panel_id, masked).replace(self.panel_id.lower(), masked)

    async def _ssl_context(self) -> ssl.SSLContext | None:
        if not self._https:
            return None
        if self._ctx is None:
            if self.verify_ssl:
                # loading the CA store reads files: keep it off the event loop
                self._ctx = await asyncio.get_running_loop().run_in_executor(None, ssl.create_default_context)
            else:
                self._ctx = _unverified_context()
        return self._ctx

    async def _post(self, body: bytes) -> tuple[int, bytes]:
        ctx = await self._ssl_context()
        reader, writer = await asyncio.open_connection(self._host, self._port, ssl=ctx)
        try:
            # No User-Agent header: the live client is curl -A '', which sends none.
            request = (
                f"POST {self._path} HTTP/1.1\r\n"
                f"Host: {self._host_header}\r\n"
                "Accept: */*\r\n"
                "Content-Type: application/x-www-form-urlencoded\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1") + body
            writer.write(request)
            await writer.drain()
            return await _read_reply(reader)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), 1.0)

    async def poll_once(self) -> dict | None:
        """One POST. The parsed reply, or None after a failure (logged, never raised)."""
        self.polls += 1
        try:
            status, data = await asyncio.wait_for(self._post(build_body(self.panel_id)), self.timeout)
            if status != 200:
                raise ValueError(f"HTTP {status}")
            reply = json.loads(data.decode("utf-8", errors="replace"))
            if not isinstance(reply, dict):
                raise ValueError("reply is not a JSON object")
        except asyncio.CancelledError:
            raise
        except Exception as ex:  # noqa: BLE001  a failed poll must never stop the uplink
            self.failures += 1
            why = self._mask(f"{type(ex).__name__}: {ex}" if str(ex) else type(ex).__name__)
            log.debug("[cloud] update.php keep-alive failed (%d in a row): %s", self.failures, why)
            if self.failures == self.warn_after:
                log.warning(
                    "[cloud] update.php keep-alive failed %d times in a row (%s); the cloud shows the panel"
                    " offline about 4 minutes after the last good poll",
                    self.failures,
                    why,
                )
            return None
        if self.failures >= self.warn_after:
            log.info("[cloud] update.php keep-alive working again after %d failures", self.failures)
        self.failures = 0
        self.last_success = time.time()
        self.last_reply = reply
        log.debug("[cloud] update.php keep-alive reply %s", self._mask(json.dumps(reply, separators=(",", ":"))))
        if self.on_success is not None:
            try:
                self.on_success()
            except Exception:  # noqa: BLE001
                log.exception("[cloud] keep-alive callback failed")
        return reply

    async def run(self) -> None:
        log.debug("[cloud] update.php keep-alive started for panel %s", mask_panel_id(self.panel_id))
        while True:
            reply = await self.poll_once()
            await asyncio.sleep(next_interval(reply))

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="pl31-keepalive")
        return self._task

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
