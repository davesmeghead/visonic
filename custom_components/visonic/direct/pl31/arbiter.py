"""Uplink: shares the panel serial link between its owner (HA) and the PL3.1 cloud.

The cloud is a second requester. Its requests are checked against an allowlist, queued (at most
max_queue), held until the panel line is quiet, then written one at a time. A request is VIS-ACKed
only once it has been written. Panel frames of the class the request asks for, seen inside the
response window, go back to the cloud as VIS-BBA; unsolicited event classes go up at any time.
Cloud VIS-ACKs never reach serial (the session consumes them).

The bridge cannot see HA's writes, so the quiet-line gate lowers but does not remove the risk of a
collision with HA's traffic (SPEC 9.2, 9.3). Until HA's despatcher carries the cloud's writes, use
it against a spare panel.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import logging
import random
from typing import Any, NamedTuple, Protocol

from .codec import (
    PANEL_ACK,
    PANEL_ACK_PLINK,
    PANEL_MAX_SIZE,
    PanelFrameReassembler,
    hexs,
    panel_checksum,
    panel_frame_valid,
    redact_panel,
)
from .film import FilmCollector, f4_crc16
from .session import CloudSession, synth_ack

log = logging.getLogger(__name__)

# Panel ACK, Powerlink (AB, stays local), download/EPROM traffic, F1, proxy/redirect and F4 images.
DEFAULT_NEVER_FORWARD = frozenset({0x02, 0xAB, 0x25, 0x33, 0x3C, 0x3F, 0xC0, 0xE0, 0xE1, 0xF1, 0xF4})
# Panel status change events are never a reply to an HA poll. A5 and B0 03 can be, so they are not here.
DEFAULT_UNSOLICITED: frozenset[int] = frozenset()  # the cloud answers raw A7 with DUH: events must go as *ADM-CID
DOWNLOAD_TYPES = frozenset({0x25, 0x33, 0x3C, 0x3F})
EXIT_DOWNLOAD = 0x0F
# after another local master releases its hold, its late replies are still its own for this long
HOLD_GRACE = 3.0
EEPROM_WRITE = 0x3D  # never allowed from the cloud today; listed so a write always expires the download cache
DOWNLOAD_BUSY = 0x25  # the panel's "download busy, retry" answer to a download request
# Panel frames HA does not ACK (pyvisonic ackneeded False).
NO_HOST_ACK = frozenset({0x02, 0x0B, 0xC0, 0xE1, 0xF4})
ACCESS_DENIED = 0x08
B0_ASK_LIST = 0x17
B0_INVALID_COMMAND = 0x06
B0_SETTINGS = 0x35
B0_TABLE = 0x42
# B0 setting indexes that hold a code, a password or a key (user codes, download, installer,
# master, guard, repository / GPRS / Wi-Fi passwords, SIM PIN, encryption keys). A 35 reply
# carrying one goes to the cloud only when the cloud's own request listed that index.
SENSITIVE_B0_INDEXES = frozenset(
    {0x08, 0x0F, 0x1F, 0x3F, 0x40, 0x54, 0x55, 0x56, 0x82, 0x83, 0x9F, 0xA2, 0xAA, 0xE5, 0x11D, 0x13D}
)
# Camera images: after the cloud asks for one (AD 0B), the panel streams F4 frames for tens of seconds,
# often several pictures about 37 s apart. While that window is open the bridge acks each picture and
# rebuilds it; the files go up to pir_film.php (film.py). Raw F4 never goes to the cloud (it answers DUH).
IMAGE_FRAME = 0xF4
IMAGE_FIRST = 60.0  # the first F4 came 12 s after the request live
IMAGE_GAP = 45.0  # each F4 keeps the window open this long
IMAGE_CAP = 1500.0  # hard limit after the request (an unacked 11-image capture takes about 20 min)
F4_10_FALLBACK = 1.5  # F4-10 after the panel's ACK of F4-07, or after this many seconds
IMAGE_ACK_DELAY = 0.1  # a real PowerLink acks about 0.1 s after an image's last F4-05
B0_REPLY_TAIL = 1.5  # multi-setting B0 reads arrive as frames up to ~1.5 s apart
DOWNLOAD_CYCLE_IDLE = 3.0  # a cloud download cycle counts as open this long after its last frame
LOCAL_BUSY_RETRY = 0.2  # while HA sends a command, a cloud arm or write waits in steps of this


def f4_image_acks(zone_bcd: int, uid: int, image_id: int) -> tuple[bytes, bytes]:
    """F4-07 (image received OK) and F4-10 (send the next one) for one camera image."""
    b07 = bytes([0xF4, 0x07, 0x00, 0x01, 0x04, zone_bcd, uid, image_id, 0x00])
    b10 = bytes([0xF4, 0x10, 0x00, 0x01, 0x04, 0x00, zone_bcd, uid, image_id])
    return (b"\x0d" + b07 + f4_crc16(b07) + b"\x0a", b"\x0d" + b10 + f4_crc16(b10) + b"\x0a")

READ, ARM, WRITE, DOWNLOAD = "read", "arm", "write", "download"
DOWNLOAD_REQUESTS = frozenset({0x09, 0x0A, 0x0B, 0x0F, 0x24, 0x3E})
# Download-mode requests have fixed lengths: 0d t cs 0a for the one byte commands (09, 0a, 0b, 0f;
# 09 and 0f are 4 bytes in the live captures), 0d t + 10 bytes + cs 0a for 24 (pyvisonic DOWNLOAD_DL)
# and 3e (14 bytes in the live captures).
DOWNLOAD_SHORT_MAX = 0x1F
DOWNLOAD_SHORT_LEN = 4
DOWNLOAD_LONG_LEN = 14
NO_REPLY_REQUESTS = frozenset({0x0A, 0x0B, 0x0F, 0x24})
# after a reply (or the panel ACK of a no-reply request) wait this long for more frames, not the full window
REPLY_TAIL = 0.5


class PanelTransport(Protocol):
    """Raw panel serial link: write bytes (True if sent); on_panel_frame gets each complete 0d..0a frame."""

    on_panel_frame: Callable[[bytes], None] | None

    def write(self, data: bytes) -> bool | None: ...


def classify_cloud_payload(payload: bytes) -> tuple[str | None, str]:
    """Return (kind, label) for an allowed cloud command, or (None, reason) when it must not be written.

    Each allowed class has a known length, and the payload must read back as exactly one panel
    frame, so a payload carrying a second frame (arm, write, EEPROM write) is refused.
    """
    n = len(payload)
    if n < 4 or n > PANEL_MAX_SIZE or payload[0] != 0x0D or payload[-1] != 0x0A:
        return None, "not a panel frame"
    cls = payload[1]
    if cls == 0xB0 and n >= 6:
        kind = {0x01: READ, 0x00: WRITE, 0x04: WRITE}.get(payload[2])  # 0x04 = delete/clear (remove device, clear bypass)
        expected, label = 8 + payload[4], f"b0 {payload[2]:02x} {payload[3]:02x}"
    elif cls == 0xA2:
        kind, expected, label = READ, 15, "a2"
    elif cls == 0xAD and n >= 3 and payload[2] == 0x0B:
        kind, expected, label = READ, 15, "ad 0b"
    elif cls == 0xA1:
        kind, expected, label = ARM, 15, "a1"
    elif cls in DOWNLOAD_REQUESTS:
        expected = DOWNLOAD_SHORT_LEN if cls <= DOWNLOAD_SHORT_MAX else DOWNLOAD_LONG_LEN
        kind, label = DOWNLOAD, f"{cls:02x} (download)"
    else:
        return None, f"class {cls:02x} is not allowed"
    if kind is None:
        return None, f"{label} is not allowed"
    if n != expected:
        return None, f"{label} is {n} bytes, expected {expected}"
    if not panel_frame_valid(payload):
        return None, f"{label} checksum"
    if not is_single_frame(payload):
        return None, f"{label} does not read as one panel frame"
    return kind, label


def is_single_frame(payload: bytes) -> bool:
    """True when the panel frame reassembler reads payload as exactly this one frame.

    The checksum is normalised first: the reassembler checks unknown classes strictly, while
    panel_frame_valid tolerates pyvisonic's alternate and off-by-one checksums.
    """
    body = payload[1:-2]
    exact = payload[:1] + body + bytes([panel_checksum(body)]) + payload[-1:]
    return PanelFrameReassembler(max_gap=None).feed(exact) == [exact]


def _b0_data(frame: bytes) -> bytes | None:
    """The bytes a B0 frame's length byte covers (0d b0 f1 cmd len data...), None when short."""
    if len(frame) < 6:
        return None
    data = frame[5 : 5 + frame[4]]
    return data if len(data) == frame[4] else None


def _u16s(raw: bytes) -> list[int]:
    return [raw[i] | raw[i + 1] << 8 for i in range(0, len(raw) - 1, 2)]


def b0_request_items(request: bytes) -> tuple[str, object] | None:
    """What a cloud B0 read asks for, from its one record ``r0 ff 08 sub n items...``.

    ("indexes", {idx, ...}) for 35 (a list of 2-byte setting indexes, up to 14 in one request
    live); ("range", (table, first, last)) for 42 with r0 02 and 6 bytes; ("tables", {id, ...})
    for 42 with any other record (live: ``06 ff 08 0c 08`` and four 2-byte ids, assumed to be
    table ids); ("subs", {cmd, ...}) for the 17 ask list (one byte per B0 sub-command).
    None when the request does not have that shape.
    """
    data = _b0_data(request)
    if data is None or len(data) < 5 or data[1] != 0xFF or data[2] != 0x08:
        return None
    items = data[5 : 5 + data[4]]
    if len(items) != data[4] or not items:
        return None
    cmd = request[3]
    if cmd == B0_SETTINGS:
        return ("indexes", frozenset(_u16s(items))) if len(items) % 2 == 0 else None
    if cmd == B0_TABLE:
        if data[0] == 0x02 and len(items) == 6:
            table, first, last = _u16s(items)
            return "range", (table, first, last)
        return ("tables", frozenset(_u16s(items))) if len(items) % 2 == 0 else None
    if cmd == B0_ASK_LIST:
        return "subs", frozenset(items)
    return None


def b0_reply_records(frame: bytes) -> list[bytes] | None:
    """The record payloads of a B0 reply (``r0 type sub n payload`` records, then a counter byte).

    None when the data does not split into at least one whole record.
    """
    data = _b0_data(frame)
    if data is None:
        return None
    out: list[bytes] = []
    pos = 0
    while pos + 4 <= len(data):
        stop = pos + 4 + data[pos + 3]
        if stop > len(data):
            break
        out.append(bytes(data[pos + 4 : stop]))
        pos = stop
    return out or None


def _b0_reply_matches(request: bytes, frame: bytes) -> bool:
    """A B0 02 / 03 frame answers this B0 request: same sub-command, and for 35, 42 and 17
    only the indexes, tables or sub-commands the request lists."""
    req_cmd, cmd = request[3], frame[3]
    if cmd == B0_INVALID_COMMAND:
        return True
    asked = b0_request_items(request)
    records = b0_reply_records(frame)
    if cmd == B0_SETTINGS:
        # Several settings hold codes: a 35 reply goes up only for an index the cloud listed.
        if records is None or any(len(r) < 2 for r in records):
            return False
        indexes = {r[0] | r[1] << 8 for r in records}
        if req_cmd == B0_SETTINGS and asked is not None:
            return indexes <= asked[1]  # type: ignore[operator]
        if indexes & SENSITIVE_B0_INDEXES:
            return False
    if req_cmd == B0_ASK_LIST:
        return asked is None or cmd in asked[1]  # type: ignore[operator]
    if cmd != req_cmd:
        return False
    if asked is None or records is None or req_cmd != B0_TABLE or frame[2] == 0x02:
        return True  # 35 checked above; other sub-commands and chunked 02 frames by sub-command only
    if any(len(r) < 2 for r in records):
        return False
    if asked[0] == "tables":
        return all((r[0] | r[1] << 8) in asked[1] for r in records)  # type: ignore[operator]
    table, first, last = asked[1]  # type: ignore[misc]
    for r in records:
        if (r[0] | r[1] << 8) != table:
            return False
        if len(r) >= 14:
            r_first, count = r[10] | r[11] << 8, r[12] | r[13] << 8
            if count and (r_first > last or r_first + count - 1 < first):
                return False
    return True


def is_reply(request: bytes, frame: bytes) -> bool:
    """True when a panel frame is the kind of answer the cloud request asks for."""
    req, cls = request[1], frame[1]
    if cls == ACCESS_DENIED:
        return True
    if req in (0xA2, 0xA1):
        return cls == 0xA5
    if req == 0xB0:
        if cls != 0xB0 or len(frame) < 4 or frame[2] not in (0x02, 0x03) or len(request) < 4:
            return False
        return _b0_reply_matches(request, frame)
    if req == 0xAD:
        return cls == 0xAD
    if req in (0x09, 0x24):
        return cls == 0x3C  # only the first one: see Uplink._txn_reply
    if req == 0x3E:
        # 3f <addr lo> <addr hi> <length> data: the address and length must be the ones asked for
        return cls == 0x3F and len(frame) >= 5 and len(request) >= 5 and frame[2:5] == request[2:5]
    return False


class _Queued(NamedTuple):
    msg_id: int
    payload: bytes
    kind: str
    label: str
    queued: float


class _Recent(NamedTuple):
    payload: bytes
    ack: bytes | None
    when: float
    kind: str
    answered: bool


@dataclass
class _Txn:
    msg_id: int
    payload: bytes
    kind: str
    started: float
    deadline: float
    hard_deadline: float
    ack: bytes | None = None
    ack_source: str = ""
    frames: list[bytes] = field(default_factory=list)


class Uplink:
    """Join a CloudSession to a PanelTransport under request/response arbitration.

    Cloud commands outside the read allowlist (A2, B0 01, AD 0B) are refused unless allow_arm (A1)
    or allow_write (B0 00 writes, B0 04 deletes) is set; refused, invalid, overflowing and dry-run requests get no ACK.
    In dry_run nothing is written and nothing is forwarded (unless dry_run_forward). The cloud link
    is held down while the panel transport reports it is disconnected and while in stealth.
    """

    def __init__(
        self,
        session: CloudSession,
        panel: PanelTransport,
        *,
        window: float = 2.0,
        max_window: float = 10.0,
        ack_wait: float = 0.5,
        dry_run: bool = False,
        dry_run_forward: bool = False,
        unsolicited_types: Iterable[int] = DEFAULT_UNSOLICITED,
        never_forward: Iterable[int] = DEFAULT_NEVER_FORWARD,
        allow_arm: bool = False,
        allow_write: bool = False,
        allow_download: bool = False,
        auto_stealth: bool = True,
        foreign_download_stealth: bool = False,
        stealth_idle: float = 45.0,
        dedupe_for: float = 30.0,
        max_queue: int = 2,
        quiet_rx: float = 0.3,
        quiet_after_frame: float = 1.0,
        max_defer: float = 10.0,
        forward_images: bool = True,
        download_cache_ttl: float = 0.0,
        local_busy: Callable[[], bool] | None = None,
        film_uploader: Any = None,
    ) -> None:
        self.session = session
        self.panel = panel
        self.window = window
        self.max_window = max_window
        self.ack_wait = ack_wait
        self.dry_run = dry_run
        self.dry_run_forward = dry_run_forward
        self.unsolicited_types = frozenset(unsolicited_types)
        self.never_forward = frozenset(never_forward)
        self.allowed = {READ} | ({ARM} if allow_arm else set()) | ({WRITE} if allow_write else set()) | ({DOWNLOAD} if allow_download else set())
        self.auto_stealth = auto_stealth
        self.foreign_download_stealth = foreign_download_stealth
        self.stealth_idle = stealth_idle
        self.dedupe_for = dedupe_for
        self.max_queue = max_queue
        self.quiet_rx = quiet_rx
        self.quiet_after_frame = quiet_after_frame
        self.max_defer = max_defer
        self.forward_images = forward_images
        # True while HA itself is sending a command (its command lock): cloud arms and writes wait
        self.local_busy = local_busy
        # hold(): another local master in the integration owns the line for one attempt
        self._held = False
        self._dl_cycle_last: float | None = None  # last frame of an open real cloud download cycle
        self._image_until = 0.0
        self._image_cap = 0.0
        self.image_frames = 0
        self.images_acked = 0
        # Download-mode cache: the cloud re-enters download mode every few minutes (09, 3E read, 0F),
        # and each entry logs an installer-programming event in the panel. After one real cycle,
        # answer repeats from cache for download_cache_ttl seconds (0 = off).
        self.download_cache_ttl = download_cache_ttl
        self._dl_cache: dict[bytes, tuple[bytes, float]] = {}
        self._dl_local = False
        self._pending_f10: tuple[bytes, asyncio.TimerHandle] | None = None
        self._hold_grace_until = float("-inf")
        self._dl_local_last: float | None = None  # last cloud frame of a cycle answered from cache
        self.download_cache_hits = 0
        self._img: list | None = None  # [zone_bcd, uid, image_id, size, received]
        self._img_ack_timers: set[asyncio.TimerHandle] = set()
        # Rebuild the cloud's capture and upload it (pir_film.php) when it ends; None = no uploads
        self._film = FilmCollector(film_uploader.submit) if film_uploader is not None else None
        self._image_timer: asyncio.TimerHandle | None = None

        self.stealth = False
        self._stealth_auto = False
        self._last_download = 0.0
        self._last_host_ack_frame: float | None = None
        self._txn: _Txn | None = None
        self._queue: deque[_Queued] = deque()
        self._recent: dict[int, _Recent] = {}
        self._timer: asyncio.TimerHandle | None = None
        self._ack_timer: asyncio.TimerHandle | None = None
        self._gate_timer: asyncio.TimerHandle | None = None
        self._stealth_timer: asyncio.TimerHandle | None = None
        self.transactions = 0
        self.refused = 0
        self.panel_up = getattr(panel, "connected", True)

        session.auto_ack = False
        session.on_cloud_request = self._on_cloud_request
        session.on_disconnected = self._on_cloud_down
        panel.on_panel_frame = self.on_panel_frame
        if hasattr(panel, "on_connection"):
            panel.on_connection = self.on_panel_connection
        if not self.panel_up:
            session.set_paused(True, "panel link down")

    @staticmethod
    def _now() -> float:
        return asyncio.get_running_loop().time()

    # cloud -> panel

    def _on_cloud_request(self, payload: bytes, msg_id: int) -> None:
        payload = bytes(payload)
        txn = self._txn
        if txn is not None and txn.msg_id == msg_id and txn.payload == payload:
            log.info("[uplink] cloud resent %04d while in flight", msg_id)
            if txn.ack is not None:
                self.session.send_ack(msg_id, txn.ack)
            else:
                self._send_txn_ack(synth_ack(payload), "synth (cloud resent)")
            return
        if any(q.msg_id == msg_id and q.payload == payload for q in self._queue):
            log.info("[uplink] cloud resent %04d while queued, ACK follows the write", msg_id)
            return
        recent = self._recent.get(msg_id)
        if recent is not None and recent.payload == payload:
            if recent.kind != READ or (recent.answered and self._now() - recent.when < self.dedupe_for):
                log.info("[uplink] cloud resent completed %04d, re-acknowledging, not rewriting", msg_id)
                self.session.send_ack(msg_id, recent.ack or synth_ack(payload))
                return
        kind, label = classify_cloud_payload(payload)
        if kind == DOWNLOAD and self.download_cache_ttl > 0 and self._serve_download_locally(payload, msg_id, label):
            return
        if kind is None or kind not in self.allowed:
            self.refused += 1
            log.warning("[uplink] refusing cloud %04d (%s), not acknowledged: %s", msg_id, label, redact_panel(payload))
            return
        if self.stealth or not self.panel_up:
            log.info("[uplink] panel unavailable: dropping cloud %04d %s, not acknowledged", msg_id, label)
            return
        if self.dry_run:
            log.warning("[uplink] DRY-RUN would write cloud %04d %s: %s (not acknowledged)", msg_id, label, redact_panel(payload))
            return
        if len(self._queue) >= self.max_queue:
            log.warning("[uplink] queue full, dropping cloud %04d %s unacknowledged so it is resent", msg_id, label)
            return
        if self._txn is not None:
            log.info("[uplink] cloud %04d queued behind %04d", msg_id, self._txn.msg_id)
        self._queue.append(_Queued(msg_id, payload, kind, label, self._now()))
        self._pump()

    def _gate_delay(self, now: float) -> float:
        """Seconds until the panel line is quiet enough for a cloud write."""
        need = 0.0
        last_rx = getattr(self.panel, "last_rx", None)
        if last_rx:
            need = max(need, last_rx + self.quiet_rx - now)
            if getattr(self.panel, "rx_partial", False) and now - last_rx < 2.0:
                need = max(need, self.quiet_rx)
        if self._last_host_ack_frame is not None:
            need = max(need, self._last_host_ack_frame + self.quiet_after_frame - now)
        return need

    def _cancel_gate(self) -> None:
        if self._gate_timer is not None:
            self._gate_timer.cancel()
            self._gate_timer = None

    def _gate_fired(self) -> None:
        self._gate_timer = None
        self._pump()

    def _pump(self) -> None:
        while self._txn is None and self._queue:
            if self.stealth or not self.panel_up or not self.session.connected:
                self._queue.clear()
                self._cancel_gate()
                return
            now = self._now()
            head = self._queue[0]
            if now - head.queued > self.max_defer:
                self._queue.popleft()
                log.warning("[uplink] cloud %04d %s waited over %.1fs, dropping it unacknowledged", head.msg_id, head.label, self.max_defer)
                continue
            if self._held:
                return  # hold() release pumps again; the queue is kept, stale entries go then
            if head.kind != READ and self._local_busy_now():
                if self._gate_timer is None:
                    self._gate_timer = asyncio.get_running_loop().call_later(LOCAL_BUSY_RETRY, self._gate_fired)
                return
            delay = self._gate_delay(now)
            if delay > 0:
                if now + delay - head.queued > self.max_defer:
                    self._queue.popleft()
                    log.warning("[uplink] panel line busy for %.1fs, dropping cloud %04d %s unacknowledged", self.max_defer, head.msg_id, head.label)
                    continue
                if self._gate_timer is None:
                    self._gate_timer = asyncio.get_running_loop().call_later(delay + random.uniform(0, 0.1), self._gate_fired)
                return
            self._cancel_gate()
            self._queue.popleft()
            level = logging.INFO if head.kind == READ else logging.WARNING
            log.log(level, "[uplink] cloud %04d %s (%s) -> panel: %s", head.msg_id, head.label, head.kind, redact_panel(head.payload))
            if self.panel.write(head.payload) is False:
                log.warning("[uplink] panel write failed, cloud %04d not acknowledged", head.msg_id)
                continue
            self._txn = _Txn(head.msg_id, head.payload, head.kind, now, now + self.window, now + self.max_window)
            if head.kind == DOWNLOAD and (head.payload[1] == 0x09 or self._dl_cycle_last is not None):
                self._dl_cycle_last = now  # a real cloud download cycle opens with its 09
            if head.kind == WRITE or head.payload[1] == EEPROM_WRITE:
                self._expire_download_cache("cloud write")
            if self.forward_images and head.payload[1] == 0xAD and head.payload[2] == 0x0B:
                self._image_cap = now + IMAGE_CAP
                self._image_until = min(now + IMAGE_FIRST, self._image_cap)
                log.info(
                    "[uplink] cloud asked for a camera image: acking its pictures for up to %.0fs%s",
                    IMAGE_CAP, ", then uploading them" if self._film is not None else "",
                )
            self.transactions += 1
            self._ack_timer = asyncio.get_running_loop().call_later(self.ack_wait, self._ack_fallback)
            self._arm(self._txn.deadline)

    def _send_txn_ack(self, ack: bytes, source: str) -> None:
        txn = self._txn
        if txn is None or txn.ack is not None:
            return
        if self._ack_timer is not None:
            self._ack_timer.cancel()
            self._ack_timer = None
        txn.ack, txn.ack_source = ack, source
        self.session.send_ack(txn.msg_id, ack)

    def _ack_fallback(self) -> None:
        self._ack_timer = None
        if self._txn is not None:
            self._send_txn_ack(synth_ack(self._txn.payload), "synth")

    def _arm(self, when: float) -> None:
        if self._timer is not None:
            self._timer.cancel()
        loop = asyncio.get_running_loop()
        self._timer = loop.call_at(when, self._check_window)

    def _check_window(self) -> None:
        self._timer = None
        txn = self._txn
        if txn is None:
            return
        if self._now() < txn.deadline:
            self._arm(txn.deadline)
            return
        self._finish("window closed")

    def _finish(self, why: str) -> None:
        txn, self._txn = self._txn, None
        for t in (self._timer, self._ack_timer):
            if t is not None:
                t.cancel()
        self._timer = self._ack_timer = None
        if txn is None:
            return
        if txn.payload[1] == EXIT_DOWNLOAD:
            self._dl_cycle_last = None
        if txn.ack is None and self.session.connected:
            txn.ack, txn.ack_source = synth_ack(txn.payload), "synth"
            self.session.send_ack(txn.msg_id, txn.ack)
        self._recent[txn.msg_id] = _Recent(txn.payload, txn.ack, self._now(), txn.kind, bool(txn.frames))
        if len(self._recent) > 32:
            self._recent.pop(next(iter(self._recent)))
        classes = " ".join(f"{f[1]:02x}" for f in txn.frames) or "none"
        log.info(
            "[uplink] cloud %04d %02x -> panel: ack %s, %d frame(s) to cloud [%s], %.2fs, %s",
            txn.msg_id, txn.payload[1], txn.ack_source or "none", len(txn.frames), classes, self._now() - txn.started, why,
        )
        self._pump()

    def _on_cloud_down(self, reason: str) -> None:
        self._queue.clear()
        self._cancel_gate()
        if self._txn is not None:
            self._finish(f"cloud link lost ({reason})")
        self._recent.clear()

    def on_panel_connection(self, up: bool) -> None:
        """Hold the cloud link down while the panel transport is disconnected."""
        if up == self.panel_up:
            return
        self.panel_up = up
        if not up:
            self._queue.clear()
            self._cancel_gate()
            self._cancel_image_acks()
            if self._txn is not None:
                self._finish("panel link lost")
        self._apply_pause("panel link up" if up else "panel link down")

    # panel -> cloud

    def on_panel_frame(self, frame: bytes) -> None:
        if len(frame) < 4:
            return
        cls = frame[1]
        now = self._now()
        log.debug("[uplink] RX panel %02x: %s", cls, redact_panel(frame))
        if cls not in NO_HOST_ACK:
            self._last_host_ack_frame = now
        if cls == 0x02 and self._pending_f10 is not None:
            self._send_pending_f10()
        if cls == EXIT_DOWNLOAD:
            self._dl_cycle_last = None
        if self._held or (now < self._hold_grace_until and cls in DOWNLOAD_TYPES):
            # Another local master owns the line (hold), or released it under HOLD_GRACE seconds
            # ago (its last reply can arrive after it gave up, seen live): its download frames
            # are not HA's EPROM read (no stealth) and nothing it causes goes to the cloud.
            return
        if self.auto_stealth or self.foreign_download_stealth:
            # With cloud downloads allowed (auto_stealth off) only download traffic that is NOT
            # the answer to one of the cloud's own requests counts: that is HA (pyvisonic)
            # reading the EPROM, typically at its start-up. Cloud requests sent into that
            # download make the panel end it early and HA then stays in Standard mode (seen
            # live, 16 Dec 2026).
            if cls in DOWNLOAD_TYPES and (self.auto_stealth or self.stealth or not self._own_download(frame, now)):
                self._last_download = now
                if not self.stealth:
                    self.set_stealth(True, f"panel download traffic ({cls:02x})", auto=True)
                return
            if cls == EXIT_DOWNLOAD and self.stealth and self._stealth_auto:
                self.set_stealth(False, "panel exit download (0f)")
                return
        if self.stealth or (self.dry_run and not self.dry_run_forward):
            return
        txn = self._txn
        if txn is not None and now <= txn.deadline:
            if cls == 0x02:
                # The panel sometimes sends 0d 02 43 bb 0a (checksum off by one). HA tolerates it,
                # the cloud answers it with DUH, so relay the canonical form of the panel's own ACK.
                if frame not in (PANEL_ACK, PANEL_ACK_PLINK):
                    frame = PANEL_ACK_PLINK if len(frame) == 5 else PANEL_ACK
                self._send_txn_ack(frame, "relayed")
                if txn.payload[1] in NO_REPLY_REQUESTS:
                    txn.deadline = min(now + REPLY_TAIL, txn.hard_deadline)
                    self._arm(txn.deadline)
                return
            if cls not in self.never_forward and self._txn_reply(txn, frame):
                self._send_txn_ack(synth_ack(txn.payload), "synth (before reply)")
                if txn.kind == DOWNLOAD and self._dl_cycle_last is not None:
                    self._dl_cycle_last = now
                if txn.kind == DOWNLOAD and txn.payload[1] in (0x09, 0x3E) and self.download_cache_ttl > 0:
                    self._dl_cache[self._dl_key(txn.payload)] = (frame, now)
                txn.frames.append(frame)
                self.session.send_bba(frame)
                tail = B0_REPLY_TAIL if txn.payload[1] == 0xB0 else REPLY_TAIL
                txn.deadline = min(now + tail, txn.hard_deadline)
                self._arm(txn.deadline)
                return
        if cls == IMAGE_FRAME:
            if now <= self._image_until:
                self._image_until = min(now + IMAGE_GAP, self._image_cap)
                self._on_image_frame(frame)
                self._film_frame(frame)
            return
        if cls in self.unsolicited_types and cls not in self.never_forward:
            log.info("[uplink] unsolicited panel %02x -> cloud", cls)
            self.session.send_bba(frame)

    # hold: another local master in the integration on the same line

    def _local_busy_now(self) -> bool:
        if self.local_busy is None:
            return False
        try:
            return bool(self.local_busy())
        except Exception:  # noqa: BLE001  a faulty hook must not stop the uplink
            log.exception("[uplink] local busy check failed")
            return False

    @property
    def busy(self) -> str | None:
        """Why another local master must not take the line now, None when it may."""
        now = self._now()
        if self._txn is not None:
            return "a cloud request is in flight"
        if self._queue:
            return "cloud requests are queued"
        if self._gate_timer is not None:
            return "a cloud request is waiting for a quiet line"
        if now <= self._image_until or self._img_ack_timers:
            return "a camera image the cloud asked for is on its way"
        local = self._dl_local and self._dl_local_last is not None and now - self._dl_local_last < DOWNLOAD_CYCLE_IDLE
        # a cycle the cloud abandoned (it hung up between 09 and 0F) stops counting after the idle time
        if local or (self._dl_cycle_last is not None and now - self._dl_cycle_last < DOWNLOAD_CYCLE_IDLE):
            return "the cloud is in a download cycle"
        return None

    @property
    def held(self) -> bool:
        return self._held

    def hold(self, on: bool) -> None:
        """Hold cloud writes to the panel (and forwarding) while another local master has the line.

        Cloud requests that arrive meanwhile stay queued unacknowledged; those older than
        max_defer at release are dropped, so the cloud resends them.
        """
        on = bool(on)
        if on == self._held:
            return
        self._held = on
        if not on:
            self._hold_grace_until = self._now() + HOLD_GRACE
        log.debug("[uplink] %s", "held for another local master" if on else "hold released")
        if not on:
            self._pump()

    def expire_download_cache(self, why: str) -> None:
        """Forget the cached download answers: the panel settings they came from may have changed."""
        self._expire_download_cache(why)

    def _expire_download_cache(self, why: str) -> None:
        """Forget the cached download answers: the panel settings they came from may have changed."""
        if self._dl_cache:
            log.info("[uplink] download cache expired (%s)", why)
        self._dl_cache.clear()
        # _dl_local stays: if the cloud is inside a cycle answered from cache, the panel is not in
        # download mode, so the rest of that cycle must not reach it. Its 3E now misses (dropped
        # unacknowledged), its 0F ends it locally, and the next 09 misses and goes to the panel.

    @staticmethod
    def _dl_key(payload: bytes) -> bytes:
        return payload[1:5] if payload[1] == 0x3E else payload[1:2]

    def _serve_download_locally(self, payload: bytes, msg_id: int, label: str) -> bool:
        """Answer a cloud download-mode request from cache. False means: do it for real."""
        cls, now = payload[1], self._now()
        if cls == 0x09:
            hit = self._dl_cache.get(b"\x09")
            if hit is None or now - hit[1] > self.download_cache_ttl:
                self._dl_local = False
                return False
            self._dl_local = True
        elif not self._dl_local:
            return False
        elif cls == 0x3E:
            hit = self._dl_cache.get(self._dl_key(payload))
            if hit is None or now - hit[1] > self.download_cache_ttl:
                # Not cached: the panel is not in download mode, so let this cycle fail and refresh next time.
                # The panel is not in download mode, so this must not reach it (resends included).
                # Drop it unacknowledged and make the next cycle go to the panel to fill the cache.
                log.warning("[uplink] cloud %04d 3e %s not cached, not acknowledged; next cycle goes to the panel", msg_id, payload[2:5].hex(" "))
                self._dl_cache.pop(b"\x09", None)
                return True
        elif cls == EXIT_DOWNLOAD:
            hit = None
            self._dl_local = False
        else:
            return False
        self.download_cache_hits += 1
        self._dl_local_last = now
        log.info("[uplink] cloud %04d %s answered from cache%s", msg_id, label, "" if hit is None else f": {redact_panel(hit[0])}")
        self.session.send_ack(msg_id, PANEL_ACK)
        self._recent[msg_id] = _Recent(payload, PANEL_ACK, now, DOWNLOAD, True)
        if hit is not None:
            asyncio.get_running_loop().call_later(0.1, self.session.send_bba, hit[0])
        return True

    def _on_image_frame(self, frame: bytes) -> None:
        """Ack each finished image of a cloud-requested capture, as the real module does.

        The cloud rejects raw F4 (DUH), and HA only acks captures it asked for itself, so without
        this the panel resends every image three times about 37 s apart (about 20 min a capture).
        """
        self.image_frames += 1
        sub = frame[2] if len(frame) > 2 else None
        if sub == 0x03 and len(frame) >= 17:
            zone, uid, img = frame[7], frame[8], frame[9]
            size = frame[14] | (frame[15] << 8)
            self._img = [zone, uid, img, size, 0]
            log.info("[uplink] camera image zone %02x uid %02x image %02x, %d bytes%s", zone, uid, img, size, ", last" if frame[13] == 1 else "")
        elif sub == 0x05 and len(frame) >= 8 and self._img is not None:
            self._img[4] += frame[5]
            if self._img[4] >= self._img[3]:
                zone, uid, img = self._img[:3]
                self._img = None
                timer: asyncio.TimerHandle | None = None

                def fire() -> None:
                    self._img_ack_timers.discard(timer)
                    self._ack_image(zone, uid, img)

                timer = asyncio.get_running_loop().call_later(IMAGE_ACK_DELAY, fire)
                self._img_ack_timers.add(timer)

    def _film_frame(self, frame: bytes) -> None:
        """Feed the capture rebuild; end the capture when the image window closes."""
        if self._film is None:
            return
        try:
            self._film.feed(frame)
        except Exception:  # noqa: BLE001  the upload side must never stop the uplink
            log.exception("[uplink] camera image rebuild failed")
        if self._image_timer is not None:
            self._image_timer.cancel()
        self._image_timer = asyncio.get_running_loop().call_at(self._image_until, self._image_window_end)

    def _image_window_end(self) -> None:
        self._image_timer = None
        if self._now() < self._image_until:
            self._image_timer = asyncio.get_running_loop().call_at(self._image_until, self._image_window_end)
            return
        if self._film is not None:
            try:
                self._film.flush("image window closed")
                self._film.forget()
            except Exception:  # noqa: BLE001
                log.exception("[uplink] camera image upload failed")

    def _cancel_image_acks(self) -> None:
        if self._pending_f10 is not None:
            self._pending_f10[1].cancel()
            self._pending_f10 = None
        for timer in self._img_ack_timers:
            timer.cancel()
        self._img_ack_timers.clear()
        self._img = None

    def _ack_image(self, zone: int, uid: int, img: int) -> None:
        if self.stealth or not self.panel_up:
            log.info("[uplink] not acking camera image %02x: %s", img, "stealth" if self.stealth else "panel link down")
            return
        f07, f10 = f4_image_acks(zone, uid, img)
        if self.panel.write(f07) is False:
            log.warning("[uplink] could not ack camera image %02x", img)
            return
        self.images_acked += 1
        log.info("[uplink] acked camera image %02x (zone %02x uid %02x): %s", img, zone, uid, hexs(f07))
        # F4-10 (send the next image) goes when the panel ACKs the F4-07, as pyvisonic does, or
        # after F4_10_FALLBACK: written back to back the panel dropped it and resent every image
        # three times (seen live 17 Dec 2026).
        self._send_pending_f10()
        timer = asyncio.get_running_loop().call_later(F4_10_FALLBACK, self._send_pending_f10)
        self._pending_f10 = (f10, timer)

    def _send_pending_f10(self) -> None:
        pending, self._pending_f10 = self._pending_f10, None
        if pending is None:
            return
        frame, timer = pending
        timer.cancel()
        if self.stealth or not self.panel_up:
            return
        if self.panel.write(frame) is not False:
            log.info("[uplink] asked the panel for the next camera image: %s", hexs(frame))

    # stealth

    @staticmethod
    def _txn_reply(txn: _Txn, frame: bytes) -> bool:
        """is_reply, and for 09/24 only the first 3C (a second one answers somebody else's 09)."""
        if not is_reply(txn.payload, frame):
            return False
        if txn.payload[1] in (0x09, 0x24) and frame[1] == 0x3C:
            return not any(f[1] == 0x3C for f in txn.frames)
        return True

    def _own_download(self, frame: bytes, now: float) -> bool:
        """True when a download frame answers the cloud download request in flight.

        Anything else (another address, a second 3C, a frame after the transaction) is HA's.
        """
        txn = self._txn
        if txn is None or txn.kind != DOWNLOAD or now > txn.deadline:
            return False
        return frame[1] == DOWNLOAD_BUSY or self._txn_reply(txn, frame)

    def set_stealth(self, on: bool, reason: str = "", auto: bool = False) -> None:
        """Drop the cloud link (and block reconnect) while HA downloads the EPROM."""
        if on == self.stealth:
            return
        self.stealth = on
        self._stealth_auto = on and auto
        if self._stealth_timer is not None:
            self._stealth_timer.cancel()
            self._stealth_timer = None
        if on:
            self._queue.clear()
            self._cancel_gate()
            self._cancel_image_acks()
            if self._txn is not None:
                self._finish("stealth")
            if auto:
                self._stealth_timer = asyncio.get_running_loop().call_later(self.stealth_idle, self._stealth_check)
        self._apply_pause(reason)

    def _apply_pause(self, reason: str) -> None:
        self.session.set_paused(self.stealth or not self.panel_up, reason)

    def _stealth_check(self) -> None:
        self._stealth_timer = None
        if not (self.stealth and self._stealth_auto):
            return
        idle = self._now() - self._last_download
        if idle >= self.stealth_idle:
            self.set_stealth(False, f"no download traffic for {idle:.0f}s")
        else:
            self._stealth_timer = asyncio.get_running_loop().call_later(self.stealth_idle - idle, self._stealth_check)
