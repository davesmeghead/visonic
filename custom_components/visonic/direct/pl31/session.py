"""PowerLink 3.1 cloud session: optional update.php poll, then a VIS-* TCP link with reconnect."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
import contextlib
import inspect
import logging
import math
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request

from . import dc09
from .codec import (
    HELLO_PAYLOAD,
    NAK,
    PANEL_ACK,
    PANEL_ACK_PLINK,
    VIS_ACK,
    VIS_BBA,
    Pl31Frame,
    Pl31Reassembler,
    build_encrypted_frame,
    build_frame,
    decrypt_frame,
    hexs,
    mask_panel_id,
    msg_id_ahead,
    next_msg_id,
    redact_panel,
)

log = logging.getLogger(__name__)

CLOUD_DISCONNECT = "disconnect requested by cloud"
PAUSED = "paused"  # close reason when the uplink pauses the link itself
# The cloud asks for a disconnect after each poll (live: 388 times in 5 h while the app showed the
# panel ONLINE): that is its normal cadence, not a failure. Redial after this fixed delay and leave
# the backoff alone; a longer wait would outlast the cloud's offline timer (about 4 min).
CLOUD_DISCONNECT_RECONNECT = 10.0
# Closes that say nothing good about the link: the backoff keeps growing even after a long session.
KEEP_BACKOFF_REASONS = ("no ACK", "NAK")
REPLAY_WINDOW = 60.0  # seconds an encrypted (msg id, timestamp) pair is remembered, across reconnects
MAX_CLOCK_OFFSET = 3600.0  # a NAK claiming a larger clock difference is not believed
# Frames that must arrive encrypted while a key is set (NAK is clear by design: it carries the time)
MUST_BE_ENCRYPTED = frozenset({VIS_BBA, VIS_ACK, "ACK", "DUH"})


def synth_ack(payload: bytes) -> bytes:
    """ACK payload for a panel-style frame: PL ACK for message class >= 0x40, else plain ACK."""
    return PANEL_ACK_PLINK if len(payload) > 1 and payload[1] >= 0x40 else PANEL_ACK


def is_disconnect(payload: bytes) -> bool:
    """Cloud 'ad 0a' disconnect (ad 0b is an image request, not a disconnect)."""
    return len(payload) >= 3 and payload[0] == 0x0D and payload[1] == 0xAD and payload[2] == 0x0A


def _mask_raw(raw: bytes, *panel_ids: str | None) -> bytes:
    """raw with the panel id after '#' masked as INFO shows it (same length, so the hex lines up)."""
    out = bytes(raw)
    for pid in panel_ids:
        if not pid:
            continue
        for form in {pid, pid.upper(), pid.lower()}:
            out = out.replace(f"#{form}[".encode("ascii", "replace"), f"#{mask_panel_id(form)}[".encode("ascii", "replace"))
    return out


def _raw_for_log(payload: bytes, raw: bytes, panel_id: str | None = None) -> str:
    """A whole frame in hex (panel id masked) only when its payload is clear to log (see redact_panel)."""
    return hexs(_mask_raw(raw, panel_id)) if redact_panel(payload) == hexs(payload) else "<redacted>"


def parse_update_reply(text: str) -> dict[str, str]:
    """Parse 'status =4&ka_time =5&request_for_connection =SCM&allow =0&', tolerant of spaces."""
    out: dict[str, str] = {}
    for part in text.strip().split("&"):
        if "=" not in part:
            continue
        k, _, v = part.partition("=")
        if k.strip():
            out[k.strip()] = v.strip()
    return out


async def _call(cb: Callable | None, *args) -> None:
    if cb is None:
        return
    try:
        res = cb(*args)
        if inspect.isawaitable(res):
            await res
    except Exception:
        log.exception("[cloud] callback %s failed", getattr(cb, "__name__", cb))


class CloudSession:
    """One PL3.1 module identity talking VIS-* to a cloud endpoint.

    on_cloud_request(panel_bytes, cloud_msg_id) gets every cloud VIS-BBA except the disconnect
    frame. With auto_ack the session answers each one at once; otherwise the owner must call
    send_ack(). Cloud VIS-ACKs are consumed here and never handed on.
    """

    def __init__(
        self,
        host: str,
        port: int,
        panel_id: str,
        *,
        account: str = "000000",
        update_url: str | None = None,
        update_params: dict[str, str] | None = None,
        ssl_verify: bool = True,
        on_cloud_request: Callable | None = None,
        on_connected: Callable | None = None,
        on_disconnected: Callable | None = None,
        auto_ack: bool = True,
        connect_timeout: float = 10.0,
        ack_timeout: float = 5.0,
        max_retries: int = 2,
        max_in_flight: int = 1,
        rx_watchdog: float = 120.0,
        keepalive_interval: float | None = None,
        keepalive_payload: bytes = HELLO_PAYLOAD,
        backoff_initial: float = 10.0,
        backoff_max: float = 300.0,
        stable_after: float = 60.0,
        resume_delay: float = 5.0,
        start_id: int = 1,
        persist_ids: bool = False,
        update_timeout: float = 10.0,
        ka_min: float = 5.0,
        tick: float = 0.25,
        aes_key: bytes | None = None,
        on_state_change: Callable | None = None,
        on_msg_id: Callable | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.panel_id = panel_id.upper()
        self.account = account
        self.update_url = update_url
        self.update_params = update_params or {}
        self.ssl_verify = ssl_verify
        self.on_cloud_request = on_cloud_request
        self.on_connected = on_connected
        self.on_disconnected = on_disconnected
        self.auto_ack = auto_ack
        self.connect_timeout = connect_timeout
        self.ack_timeout = ack_timeout
        self.max_retries = max_retries
        self.max_in_flight = max_in_flight
        self.rx_watchdog = rx_watchdog
        self.keepalive_interval = keepalive_interval
        self.keepalive_payload = keepalive_payload
        self.backoff_initial = backoff_initial
        self.backoff_max = backoff_max
        self.stable_after = stable_after
        self.resume_delay = resume_delay
        self.update_timeout = update_timeout
        self.ka_min = ka_min
        self.tick = tick
        self.ka_time: float | None = None
        self.connections = 0

        self._writer: asyncio.StreamWriter | None = None
        self.persist_ids = persist_ids
        self._last_id = (start_id - 1) % 10000
        self._queue: deque[bytes] = deque()
        self._pending: dict[int, list] = {}
        self._acked: deque[int] = deque(maxlen=32)
        self._last_acked = 0
        self._not_before = 0.0
        self._last_rx = 0.0
        self._last_tx = 0.0
        self._stop = asyncio.Event()
        self._resume = asyncio.Event()
        self._resume.set()
        self._kick = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._close_reason: str | None = None
        self._session_requests = 0
        # DC-09 AES (off unless a key is given). The key itself is not kept on the session.
        self._cipher = dc09.AesCbc(aes_key) if aes_key else None
        self._clock_offset = 0.0  # receiver GMT minus ours, from its timestamp NAK
        # replay cache, kept across reconnects: (msg id, timestamp) -> (monotonic time, connection number)
        self._seen: dict[tuple[int, bytes], tuple[float, int]] = {}
        self.nak_count = 0
        self.on_state_change = on_state_change
        self.on_msg_id = on_msg_id
        self.last_request_time: float | None = None  # wall clock of the last cloud request

    @property
    def encrypted(self) -> bool:
        return self._cipher is not None

    @property
    def last_msg_id(self) -> int:
        """The last VIS message id used on the link (ours or the cloud's)."""
        return self._last_id

    @property
    def state(self) -> str:
        """connected, paused, backing_off or disconnected (also while connecting)."""
        if self._writer is not None:
            return "connected"
        if self.paused:
            return "paused"
        if self._task is not None and time.monotonic() < self._not_before:
            return "backing_off"
        return "disconnected"

    def _state_changed(self) -> None:
        if self.on_state_change is not None:
            try:
                self.on_state_change()
            except Exception:
                log.exception("[cloud] state callback failed")

    def _id_used(self) -> None:
        if self.on_msg_id is not None:
            try:
                self.on_msg_id(self._last_id)
            except Exception:
                log.exception("[cloud] msg id callback failed")

    @property
    def connected(self) -> bool:
        return self._writer is not None

    @property
    def paused(self) -> bool:
        return not self._resume.is_set()

    def start(self) -> asyncio.Task:
        self._stop.clear()
        self._task = asyncio.create_task(self.run(), name="pl31-cloud")
        return self._task

    async def stop(self, grace: float = 2.0) -> None:
        self._stop.set()
        self._resume.set()
        self._kick.set()
        task, self._task = self._task, None
        if task is None:
            return
        await asyncio.wait({task}, timeout=grace)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("[cloud] session task had failed")

    def set_paused(self, paused: bool, reason: str = "") -> None:
        """Drop the link and stay offline while paused (stealth)."""
        if paused and not self.paused:
            log.warning("[cloud] pausing uplink: %s", reason or "requested")
            self._resume.clear()
            self._request_close(PAUSED)
            self._state_changed()
        elif not paused and self.paused:
            log.warning("[cloud] resuming uplink: %s", reason or "requested")
            self._resume.set()
            self._kick.set()
            self._state_changed()

    def _request_close(self, reason: str) -> None:
        if self._writer is not None and self._close_reason is None:
            self._close_reason = reason
            self._kick.set()

    async def _sleep(self, delay: float) -> None:
        """Sleep, waking early on stop, pause or resume (callers re-check their deadline)."""
        self._kick.clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._kick.wait(), delay)

    def _update_query(self) -> str:
        params = {
            "serial": self.panel_id.lower(),
            "id": self.panel_id.upper(),
            "account": self.account,
            "ver_sw": "",
            "ver_hw": "",
            "ver_var": "",
            "upgrade_status": "0",
            "configuration_status": "0",
        }
        params.update(self.update_params)
        return urllib.parse.urlencode(params)

    def _fetch_update(self, url: str) -> str:
        ctx = None
        if url.startswith("https"):
            ctx = ssl.create_default_context()
            if not self.ssl_verify:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen(url, timeout=self.update_timeout, context=ctx) as resp:
            return resp.read(4096).decode("ascii", errors="replace")

    async def _fetch_update_async(self, url: str) -> str | None:
        """Fetch in a daemon thread so stop() never waits on a slow DNS or TLS exchange. None if stopping."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()

        def settle(ok: bool, value) -> None:
            if not fut.done():
                fut.set_result(value) if ok else fut.set_exception(value)

        def work() -> None:
            try:
                res, ok = self._fetch_update(url), True
            except Exception as ex:
                res, ok = ex, False
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(settle, ok, res)

        threading.Thread(target=work, name="pl31-update", daemon=True).start()
        stopping = asyncio.ensure_future(self._stop.wait())
        try:
            await asyncio.wait({fut, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopping.cancel()
        if not fut.done():
            fut.cancel()
            return None
        return fut.result()

    async def poll_update(self) -> dict[str, str]:
        """GET update.php once; returns the parsed reply and records ka_time."""
        assert self.update_url
        sep = "&" if "?" in self.update_url else "?"
        url = f"{self.update_url}{sep}{self._update_query()}"
        shown_url = url.replace(self.panel_id.upper(), mask_panel_id(self.panel_id)).replace(self.panel_id.lower(), mask_panel_id(self.panel_id))
        log.debug("[cloud] update.php GET %s", shown_url)
        text = await self._fetch_update_async(url)
        if text is None:
            return {}
        reply = parse_update_reply(text)
        log.debug("[cloud] update.php reply %r", text.strip())
        with contextlib.suppress(KeyError, ValueError):
            self.ka_time = float(reply["ka_time"])
        return reply

    def _poll_delay(self, backoff: float) -> float:
        ka = self.ka_time
        if ka is None or not math.isfinite(ka) or ka <= 0:
            return backoff
        return min(max(ka, self.ka_min), max(self.backoff_max, self.ka_min))

    async def _wait_until(self, when: float) -> bool:
        """Sleep until the monotonic time when; False if stopping or paused first."""
        while not (self._stop.is_set() or self.paused):
            left = when - time.monotonic()
            if left <= 0:
                return True
            await self._sleep(left)
        return False

    async def _wait_for_summons(self, backoff: float) -> bool:
        """Poll update.php until it asks for a connection. False if stopping or paused."""
        while not (self._stop.is_set() or self.paused):
            try:
                reply = await self.poll_update()
                if self._stop.is_set() or self.paused:
                    return False
                if reply.get("request_for_connection"):
                    return True
                delay = self._poll_delay(backoff)
            except Exception as ex:
                log.warning("[cloud] update.php failed: %s", ex)
                delay = backoff
            if not await self._wait_until(time.monotonic() + delay):
                return False
        return False

    def _backoff_base(self, backoff: float, reason: str, stable: bool) -> float:
        """The backoff for this close: back to the start only after a stable link that ended normally."""
        if stable and not str(reason).startswith(KEEP_BACKOFF_REASONS):
            return self.backoff_initial
        return backoff

    def _next_backoff(self, backoff: float, reason: str, stable: bool) -> float:
        """The backoff to use after the next close."""
        return min(self._backoff_base(backoff, reason, stable) * 2, self.backoff_max)

    def _hold_off(self, delay: float) -> None:
        self._not_before = max(self._not_before, time.monotonic() + delay)
        self._state_changed()

    async def run(self) -> None:
        backoff = self.backoff_initial
        try:
            while not self._stop.is_set():
                if self.paused:
                    await self._resume.wait()
                    self._hold_off(self.resume_delay)
                    continue
                if not await self._wait_until(self._not_before):
                    continue
                if self.update_url and not await self._wait_for_summons(backoff):
                    continue
                try:
                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(self.host, self.port), self.connect_timeout
                    )
                except (OSError, asyncio.TimeoutError) as ex:
                    log.warning("[cloud] connect %s:%s failed: %s; retry in %.1fs", self.host, self.port, ex, backoff)
                    self._hold_off(backoff)
                    backoff = min(backoff * 2, self.backoff_max)
                    continue
                if self._stop.is_set() or self.paused:
                    writer.close()
                    continue
                started = time.monotonic()
                reason = await self._serve(reader, writer)
                stable = time.monotonic() - started >= self.stable_after
                await _call(self.on_disconnected, reason)
                if self._stop.is_set():
                    break
                base = self._backoff_base(backoff, reason, stable)
                if reason == CLOUD_DISCONNECT and self._session_requests:
                    # The cloud polls, then hangs up, all day (SPEC 13p): a session in which it made
                    # a request proves the link, so the backoff starts again from the beginning.
                    # A hang-up with no request first (a cloud that rejects us) takes the normal,
                    # growing backoff below.
                    log.info("[cloud] reconnecting in %.1fs or later", CLOUD_DISCONNECT_RECONNECT)
                    self._hold_off(CLOUD_DISCONNECT_RECONNECT)
                    backoff = self.backoff_initial
                    continue
                log.info("[cloud] reconnecting in %.1fs or later", base)
                self._hold_off(base)
                backoff = self._next_backoff(backoff, reason, stable)
        finally:
            await self._close()
            self._state_changed()

    async def _close(self) -> None:
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> str:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.connections += 1
        self._writer = writer
        self._close_reason = None
        self._session_requests = 0  # cloud requests served on this connection (a poll proves the link)
        if not self.persist_ids:
            self._last_id = 0
        self._queue.clear()
        self._pending.clear()
        self._acked.clear()
        self._last_acked = 0
        self._last_rx = self._last_tx = time.monotonic()
        reasm = Pl31Reassembler()
        log.info(
            "[cloud] connected to %s:%s as L%s#%s%s",
            self.host, self.port, self.account, mask_panel_id(self.panel_id), " (DC-09 AES)" if self._cipher else "",
        )
        self._state_changed()
        self.send_bba(HELLO_PAYLOAD)
        await _call(self.on_connected)

        read_task = asyncio.create_task(self._read_loop(reader, reasm))
        timer_task = asyncio.create_task(self._timer_loop())
        try:
            done, _ = await asyncio.wait({read_task, timer_task}, return_when=asyncio.FIRST_COMPLETED)
            reason = next(iter(done)).result()
        except asyncio.CancelledError:
            reason = "cancelled"
            raise
        except Exception as ex:
            reason = f"error: {ex}"
            log.exception("[cloud] link error")
        finally:
            for t in (read_task, timer_task):
                t.cancel()
            for t in (read_task, timer_task):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            await self._close()
            self._pending.clear()
            self._queue.clear()
        log.info("[cloud] disconnected: %s", reason)
        self._state_changed()
        return reason

    async def _read_loop(self, reader: asyncio.StreamReader, reasm: Pl31Reassembler) -> str:
        while True:
            try:
                data = await reader.read(4096)
            except (ConnectionError, OSError) as ex:
                return f"read error: {ex}"
            if not data:
                return "closed by cloud"
            self._last_rx = time.monotonic()
            for frame in reasm.feed(data):
                reason = await self._handle(frame)
                if reason:
                    return reason

    async def _timer_loop(self) -> str:
        while True:
            self._kick.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._kick.wait(), self.tick)
            if self._stop.is_set():
                return "stopped"
            if self._close_reason:
                return self._close_reason
            if self.paused:
                return PAUSED
            now = time.monotonic()
            if self.rx_watchdog and now - self._last_rx > self.rx_watchdog:
                return f"rx watchdog ({self.rx_watchdog:.0f}s without data)"
            for msg_id, entry in list(self._pending.items()):
                _raw, sent, tries, _payload = entry
                if now - sent < self.ack_timeout:
                    continue
                if tries > self.max_retries:
                    return f"no ACK for {msg_id:04d} after {tries} attempts"
                log.warning("[cloud] no ACK for %04d, resending (attempt %d)", msg_id, tries + 1)
                self._resend(msg_id, entry, now)
            if self.keepalive_interval and now - self._last_tx >= self.keepalive_interval and not self._pending:
                log.debug("[cloud] idle %.0fs, sending keepalive", now - self._last_tx)
                self.send_bba(self.keepalive_payload)

    def _open(self, frame: Pl31Frame) -> Pl31Frame | None:
        """Decrypt a '*' frame, or refuse clear frames that must be encrypted. None means drop it."""
        if frame.type.startswith("*"):
            if self._cipher is None:
                log.warning("[cloud] encrypted %s %04d but encryption is off, dropped", frame.type, frame.msg_id)
                return None
            try:
                clear = decrypt_frame(frame, self._cipher)
            except dc09.Dc09Error as ex:
                # DC-09 5.6.2.4: discard what does not decrypt, send nothing back
                log.warning("[cloud] %s %04d does not decrypt (%s), dropped", frame.type, frame.msg_id, ex)
                return None
            stamp = dc09.parse_timestamp(clear.trailer)
            if stamp is None or not dc09.skew_ok(stamp, dc09.now_utc(self._clock_offset)):
                # DC-09 5.5.1.9: outside +20/-40 s of our (receiver-corrected) clock
                log.warning("[cloud] %s %04d timestamp is outside the DC-09 window, dropped", frame.type, frame.msg_id)
                return None
            now = time.monotonic()
            for k in [k for k, (t, _c) in self._seen.items() if now - t > REPLAY_WINDOW]:
                del self._seen[k]
            key = (clear.msg_id, bytes(clear.trailer))
            seen = self._seen.get(key)
            if seen is not None and seen[1] != self.connections:
                # DC-09 resends keep the id and the timestamp (it is the time the message was queued),
                # so a repeat on the same link is a resend and goes on (the arbiter dedupes resends).
                # The same frame on a later link is a playback.
                log.warning("[cloud] %s %04d replayed from an earlier connection, dropped", frame.type, frame.msg_id)
                return None
            if seen is None:
                self._seen[key] = (now, self.connections)
            return clear
        if self._cipher is not None and frame.type in MUST_BE_ENCRYPTED:
            log.warning("[cloud] clear %s %04d while encryption is on, dropped and not acknowledged", frame.type, frame.msg_id)
            return None
        return frame

    async def _handle(self, frame: Pl31Frame) -> str | None:
        shown = redact_panel(frame.payload) if frame.type.startswith("VIS-") else hexs(frame.payload)
        if frame.type.startswith("*"):
            shown = "<encrypted>"
        log.debug(
            "[cloud] RX %s %04d L%s#%s [%s] raw=%s",
            frame.type, frame.msg_id, frame.account, mask_panel_id(frame.panel_id), shown,
            hexs(_mask_raw(frame.raw, frame.panel_id, self.panel_id)) if shown == hexs(frame.payload) else "<redacted>",
        )
        if frame.panel_id and frame.panel_id.upper() != self.panel_id:
            log.warning("[cloud] frame for panel %s, we are %s", mask_panel_id(frame.panel_id), mask_panel_id(self.panel_id))
        frame = self._open(frame)
        if frame is None:
            return None
        if frame.type in (VIS_ACK, "ACK"):
            if self._pending.pop(frame.msg_id, None) is not None:
                self._note_acked(frame.msg_id)
            elif frame.msg_id in self._acked:
                log.debug("[cloud] duplicate ACK %04d ignored", frame.msg_id)
            elif self._pending and (self._last_acked == 0 or msg_id_ahead(frame.msg_id, self._last_acked)):
                oldest = min(self._pending, key=lambda k: self._pending[k][1])
                log.debug("[cloud] ACK %04d matches nothing, clearing oldest %04d", frame.msg_id, oldest)
                self._pending.pop(oldest)
                self._note_acked(oldest)
            else:
                log.debug("[cloud] stale ACK %04d ignored", frame.msg_id)
            self._pump()
            return None
        if frame.type == VIS_BBA:
            if self._last_id == 0 or msg_id_ahead(frame.msg_id, self._last_id):
                self._last_id = frame.msg_id
                self._id_used()
            self.last_request_time = time.time()
            if is_disconnect(frame.payload):
                log.info("[cloud] disconnect request %04d, acknowledging and closing", frame.msg_id)
                self.send_ack(frame.msg_id, PANEL_ACK)
                if self._writer is not None:
                    with contextlib.suppress(Exception):
                        await self._writer.drain()
                return CLOUD_DISCONNECT
            self._session_requests += 1
            if self.auto_ack:
                self.send_ack(frame.msg_id, synth_ack(frame.payload))
            await _call(self.on_cloud_request, frame.payload, frame.msg_id)
            return None
        if frame.type == "DUH":
            if self._pending.pop(frame.msg_id, None) is not None:
                log.warning("[cloud] DUH for our %04d (id clash or unwanted frame), dropped", frame.msg_id)
                self._note_acked(frame.msg_id)
                self._pump()
            else:
                log.debug("[cloud] DUH %04d for nothing pending", frame.msg_id)
            return None
        if frame.type == NAK:
            return self._on_nak(frame)
        log.warning("[cloud] ignoring %s frame %04d [%s] %s", frame.type, frame.msg_id, redact_panel(frame.payload), frame.trailer)
        return None

    def _on_nak(self, frame: Pl31Frame) -> str | None:
        """DC-09 5.5.3.2 / 5.6.1.2: a NAK carries the receiver's GMT; resync and resend at once."""
        self.nak_count += 1
        stamp = dc09.parse_timestamp(frame.trailer)
        if stamp is None:
            log.warning("[cloud] NAK without a timestamp")
        elif not self._pending:
            log.warning("[cloud] NAK with nothing of ours waiting, clock offset unchanged")
        else:
            offset = (stamp - dc09.now_utc()).total_seconds()
            if abs(offset) < MAX_CLOCK_OFFSET:
                self._clock_offset = offset
                log.warning("[cloud] NAK with receiver time, clock offset now %+.0fs", self._clock_offset)
            else:
                log.warning("[cloud] NAK claims a clock offset of %+.0fs, not believed", offset)
        if self._cipher is None or not self._pending:
            return None
        # The NAK's sequence is 0000, so it answers the oldest frame still waiting.
        oldest = min(self._pending, key=lambda k: self._pending[k][1])
        entry = self._pending[oldest]
        if entry[2] > self.max_retries:
            return f"NAK for {oldest:04d} after {entry[2]} attempts"
        log.info("[cloud] resending %04d with a corrected timestamp", oldest)
        self._resend(oldest, entry, time.monotonic())
        return None

    def _note_acked(self, msg_id: int) -> None:
        self._acked.append(msg_id)
        if self._last_acked == 0 or msg_id_ahead(msg_id, self._last_acked):
            self._last_acked = msg_id

    def _write(self, raw: bytes) -> bool:
        if self._writer is None or self._writer.is_closing():
            return False
        self._writer.write(raw)
        self._last_tx = time.monotonic()
        return True

    def _build(self, msg_type: str, msg_id: int, payload: bytes) -> bytes:
        """A clear frame, or with a key a DC-09 encrypted one stamped with the (corrected) time now."""
        if self._cipher is None:
            return build_frame(msg_type, msg_id, self.account, self.panel_id, payload)
        stamp = dc09.format_timestamp(dc09.now_utc(self._clock_offset))
        return build_encrypted_frame(msg_type, msg_id, self.account, self.panel_id, payload, self._cipher, stamp)

    def _resend(self, msg_id: int, entry: list, now: float) -> None:
        """Resend a pending BBA (re-encrypted with a fresh timestamp when encrypting) and count the attempt."""
        if self._cipher is not None:
            entry[0] = self._build(VIS_BBA, msg_id, entry[3])
        self._write(entry[0])
        entry[1], entry[2] = now, entry[2] + 1

    def send_ack(self, msg_id: int, payload: bytes = PANEL_ACK) -> bool:
        """VIS-ACK a cloud BBA, echoing its id. Never queued behind our own BBAs."""
        raw = self._build(VIS_ACK, msg_id, payload)
        log.debug("[cloud] TX VIS-ACK %04d [%s] raw=%s", msg_id, redact_panel(payload), _raw_for_log(payload, raw, self.panel_id))
        return self._write(raw)

    def send_bba(self, payload: bytes) -> bool:
        """Queue a VIS-BBA; ids are assigned when it is put on the wire."""
        if self._writer is None:
            log.warning("[cloud] not connected, dropping BBA [%s]", redact_panel(payload))
            return False
        self._queue.append(bytes(payload))
        self._pump()
        return True

    def _pump(self) -> None:
        while self._queue and len(self._pending) < self.max_in_flight and self._writer is not None:
            payload = self._queue.popleft()
            self._last_id = next_msg_id(self._last_id)
            self._id_used()
            raw = self._build(VIS_BBA, self._last_id, payload)
            log.debug("[cloud] TX VIS-BBA %04d [%s] raw=%s", self._last_id, redact_panel(payload), _raw_for_log(payload, raw, self.panel_id))
            if self._write(raw):
                self._pending[self._last_id] = [raw, time.monotonic(), 1, payload]
