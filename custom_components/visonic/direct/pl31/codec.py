"""PowerLink 3.1 (TCP 5001) frame codec and panel serial frame reassembly.

PL3.1 frame:
    0A | CRC(4 hex) | LEN(4 hex) | "TYPE" | ID(4 dec) | [R<rcvr>]L<acct>#<panel> | [ payload ] | 0D

CRC is CRC-16/ARC and LEN is the byte count, both over everything after the 9 byte header up to,
but excluding, the final 0D. For VIS-* that is the opening quote to the closing ']'.

Panel serial frame:
    0D | cmd | data... | checksum | 0A
Lengths follow pyvisonic's pmReceiveMsg table (py_types_receiving.py); the checksum is
0xFF - (sum(cmd..data) % 0xFF), with 0xFF mapped to 0x00.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field, replace
import logging
import os
import re
import time
from typing import NamedTuple

log = logging.getLogger(__name__)

VIS_BBA = "VIS-BBA"
VIS_ACK = "VIS-ACK"
ADM_CID = "*ADM-CID"
ADM_ACK = "*ACK"
NAK = "NAK"

PL31_START = 0x0A
PL31_END = 0x0D
PL31_HEADER_LEN = 9
PL31_MAX_BUFFER = 64 * 1024
PL31_MAX_LEN = 0x400

PANEL_HEADER = 0x0D
PANEL_FOOTER = 0x0A
PANEL_MAX_SIZE = 0xF0

PANEL_ACK = bytes.fromhex("0d02fd0a")
PANEL_ACK_PLINK = bytes.fromhex("0d0243ba0a")
HELLO_PAYLOAD = bytes.fromhex("0d06f90a")
DISCONNECT_PAYLOAD = bytes.fromhex("0d ad 0a 00 00 00 00 00 00 00 00 00 43 05 0a")

MSG_ID_MAX = 9999


def hexs(data: bytes | bytearray | None) -> str:
    """Hex string with spaces for logging."""
    return "" if not data else bytes(data).hex(" ")


def mask_panel_id(panel_id: str | None) -> str:
    """A panel id for INFO and higher logs: only the last two characters."""
    return "****" + str(panel_id or "")[-2:]


def _log_clear(p: bytes) -> bool:
    if len(p) < 2 or p[0] != PANEL_HEADER:
        return False
    if p[1] in (0x02, 0x06, 0xA2):
        return True
    return len(p) > 2 and ((p[1] == 0xB0 and p[2] == 0x01) or (p[1] == 0xAD and p[2] in (0x0A, 0x0B)))


def redact_panel(payload: bytes | bytearray | None) -> str:
    """Hex of a cloud payload for logs: data bytes hidden unless the class is a known code-free read."""
    p = bytes(payload or b"")
    if _log_clear(p):
        return hexs(p)
    return f"{hexs(p[:2])} <{max(len(p) - 2, 0)} bytes redacted>"


def _crc16_arc_table() -> list[int]:
    table = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
        table.append(crc)
    return table


_CRC_TABLE = _crc16_arc_table()


def crc16_arc(data: bytes | bytearray) -> int:
    """CRC-16/ARC (poly 0x8005 reflected, init 0, xorout 0)."""
    crc = 0
    for b in data:
        crc = (crc >> 8) ^ _CRC_TABLE[(crc ^ b) & 0xFF]
    return crc


def next_msg_id(msg_id: int) -> int:
    """Next 4 digit message id, wrapping 9999 to 0001."""
    return 1 if msg_id >= MSG_ID_MAX else msg_id + 1


def msg_id_ahead(a: int, b: int) -> bool:
    """True when id a is after id b on the 1..9999 circle."""
    diff = (a - b) % MSG_ID_MAX
    return 0 < diff < MSG_ID_MAX // 2


@dataclass(frozen=True)
class Pl31Frame:
    """A decoded PL3.1 frame."""

    type: str
    msg_id: int
    header: str
    account: str | None
    panel_id: str | None
    payload: bytes
    trailer: bytes = b""
    raw: bytes = field(default=b"", repr=False)

    @property
    def is_bba(self) -> bool:
        return self.type == VIS_BBA

    @property
    def is_ack(self) -> bool:
        return self.type == VIS_ACK

    @property
    def panel_cmd(self) -> int | None:
        """Panel message class (byte after 0D) of a VIS-* payload."""
        if len(self.payload) >= 2 and self.payload[0] == PANEL_HEADER:
            return self.payload[1]
        return None


class Pl31Error(ValueError):
    """Invalid PL3.1 frame."""


def build_frame(msg_type: str, msg_id: int, account: str, panel_id: str, payload: bytes, receiver: str | None = None) -> bytes:
    """Build a VIS-* PL3.1 frame with an uppercase CRC and LEN (*ADM-CID and NAK have other trailers)."""
    if not msg_type.startswith("VIS-"):
        raise ValueError(f"build_frame only builds VIS-* frames, not {msg_type!r}")
    ident = f"R{receiver}" if receiver is not None else ""
    span = bytearray(f'"{msg_type}"{msg_id:04d}{ident}L{account}#{panel_id}['.encode("ascii"))
    span.extend(payload)
    span.extend(b"]")
    return bytes([PL31_START]) + f"{crc16_arc(span):04X}{len(span):04X}".encode("ascii") + bytes(span) + bytes([PL31_END])


def build_encrypted_frame(
    msg_type: str,
    msg_id: int,
    account: str,
    panel_id: str,
    payload: bytes,
    cipher,
    timestamp: bytes,
    receiver: str | None = None,
    rand=os.urandom,
    upper: bool = True,
) -> bytes:
    """Build a DC-09 encrypted frame: "*TYPE", then hex ciphertext after '[' and no closing ']'."""
    from .dc09 import seal  # noqa: PLC0415

    ident = f"R{receiver}" if receiver is not None else ""
    span = f'"*{msg_type}"{msg_id:04d}{ident}L{account}#{panel_id}['.encode("ascii") + seal(cipher, payload, timestamp, rand, upper)
    return bytes([PL31_START]) + f"{crc16_arc(span):04X}{len(span):04X}".encode("ascii") + span + bytes([PL31_END])


def decrypt_frame(frame: Pl31Frame, cipher) -> Pl31Frame:
    """The clear form of an encrypted ("*TYPE") frame: type without '*', data as payload, timestamp as trailer.

    Raises dc09.Dc09Error when it does not decrypt to a well formed region (wrong key, corrupt).
    """
    from .dc09 import Dc09Error, unseal  # noqa: PLC0415

    if not frame.type.startswith("*"):
        raise Dc09Error(f"{frame.type} is not an encrypted frame")
    data, stamp = unseal(cipher, frame.payload)
    return replace(frame, type=frame.type[1:], payload=data, trailer=stamp)


_HEX4_RE = re.compile(rb"[0-9A-Fa-f]{4}")
_DEC4_RE = re.compile(rb"[0-9]{4}")
_IDENT_RE = re.compile(r"^(?:R(?P<receiver>[^L#]*))?(?:L(?P<account>[^#]*))?(?:#(?P<panel>.*))?$")


def parse_frame(raw: bytes | bytearray) -> Pl31Frame:
    """Decode one complete PL3.1 frame, verifying LEN and CRC."""
    raw = bytes(raw)
    if len(raw) < PL31_HEADER_LEN + 2 or raw[0] != PL31_START or raw[-1] != PL31_END:
        raise Pl31Error("bad delimiters")
    if not (_HEX4_RE.fullmatch(raw[1:5]) and _HEX4_RE.fullmatch(raw[5:9])):
        raise Pl31Error("bad header")
    crc = int(raw[1:5], 16)
    length = int(raw[5:9], 16)
    span = raw[PL31_HEADER_LEN:-1]
    if len(span) != length:
        raise Pl31Error(f"LEN {length} but span is {len(span)}")
    if crc16_arc(span) != crc:
        raise Pl31Error(f"CRC {crc:04X} but computed {crc16_arc(span):04X}")
    if span[:1] != b'"':
        raise Pl31Error("no type")
    q = span.find(b'"', 1)
    if q < 0:
        raise Pl31Error("unterminated type")
    msg_type = span[1:q].decode("ascii", errors="replace")
    ib = span.find(b"[", q)
    if ib < 0:
        raise Pl31Error("no '['")
    if not _DEC4_RE.fullmatch(span[q + 1 : q + 5]):
        raise Pl31Error("bad msg id")
    msg_id = int(span[q + 1 : q + 5])
    header = span[q + 5 : ib].decode("ascii", errors="replace")
    m = _IDENT_RE.match(header)
    account = m.group("account") if m else None
    panel_id = m.group("panel") if m else None
    body = span[ib + 1 :]
    trailer = b""
    if msg_type.startswith("VIS-"):
        if not body.endswith(b"]"):
            raise Pl31Error("VIS frame without closing ']'")
        payload = body[:-1]
    elif body.startswith(b"]"):
        payload, trailer = b"", body[1:]
    elif body.endswith(b"]"):
        payload = body[:-1]
    else:
        payload = body
    return Pl31Frame(msg_type, msg_id, header, account, panel_id, payload, trailer, raw)


class Pl31Reassembler:
    """Reassemble PL3.1 frames from a TCP byte stream (split, merged or with binary payloads)."""

    def __init__(self, max_buffer: int = PL31_MAX_BUFFER) -> None:
        self._buf = bytearray()
        self._max = max_buffer
        self.dropped = 0

    def reset(self) -> None:
        self._buf.clear()

    def _drop(self, n: int) -> None:
        self.dropped += n
        del self._buf[:n]

    def _header_len(self, i: int) -> int | None:
        """Frame length of a plausible header at i, or None."""
        buf = self._buf
        if buf[i] != PL31_START or len(buf) < i + PL31_HEADER_LEN + 1:
            return None
        if buf[i + PL31_HEADER_LEN] != 0x22:
            return None
        if not (_HEX4_RE.fullmatch(buf[i + 1 : i + 5]) and _HEX4_RE.fullmatch(buf[i + 5 : i + 9])):
            return None
        length = int(buf[i + 5 : i + 9], 16)
        if length < 2 or length > PL31_MAX_LEN or PL31_HEADER_LEN + 1 + length > self._max:
            return None
        return PL31_HEADER_LEN + 1 + length

    def _complete_frame_after(self, start: int) -> int | None:
        """Offset of a later 0A that begins a complete, valid frame already in the buffer."""
        i = self._buf.find(PL31_START, start)
        while i >= 0:
            total = self._header_len(i)
            if total is not None and len(self._buf) >= i + total:
                with contextlib.suppress(Pl31Error):
                    parse_frame(self._buf[i : i + total])
                    return i
            i = self._buf.find(PL31_START, i + 1)
        return None

    def feed(self, data: bytes | bytearray) -> list[Pl31Frame]:
        self._buf.extend(data)
        out: list[Pl31Frame] = []
        while self._buf:
            i = self._buf.find(PL31_START)
            if i < 0:
                self._drop(len(self._buf))
                break
            if i:
                log.debug("[pl31] skipping %d bytes before frame start", i)
                self._drop(i)
            if len(self._buf) < PL31_HEADER_LEN + 1:
                break
            total = self._header_len(0)
            if total is None:
                self._drop(1)
                continue
            if len(self._buf) < total:
                j = self._complete_frame_after(1)
                if j is None:
                    break
                log.warning("[pl31] abandoning %d bytes of an incomplete frame for a valid one", j)
                self._drop(j)
                continue
            candidate = bytes(self._buf[:total])
            try:
                frame = parse_frame(candidate)
            except Pl31Error as ex:
                log.warning("[pl31] discarding invalid %d byte frame (%s)", len(candidate), ex)
                self._drop(1)
                continue
            out.append(frame)
            del self._buf[:total]
        if len(self._buf) > self._max:
            self._drop(len(self._buf) - self._max)
        return out


def panel_checksum(body: bytes | bytearray) -> int:
    """Panel checksum over cmd..last data byte."""
    cs = 0xFF - (sum(body) % 0xFF)
    return 0x00 if cs == 0xFF else cs


def panel_checksum_alt(body: bytes | bytearray) -> int:
    """pyvisonic's alternate checksum, accepted on receive only."""
    cs = 256 - (sum(body) % 255)
    return 1 if cs == 256 else cs & 0xFF


def build_panel_frame(cmd_and_data: bytes | bytearray) -> bytes:
    """Wrap cmd + data as 0D .. checksum 0A."""
    return bytes([PANEL_HEADER]) + bytes(cmd_and_data) + bytes([panel_checksum(cmd_and_data), PANEL_FOOTER])


class _Spec(NamedTuple):
    length: int
    varlenbytepos: int = 0
    flexible: int = 0
    check: bool = True


PANEL_LENGTHS: dict[int, _Spec] = {
    0x02: _Spec(0),
    0x06: _Spec(0),
    0x07: _Spec(0),
    0x08: _Spec(0),
    0x0B: _Spec(0),
    0x0F: _Spec(0),
    0x1F: _Spec(0),
    0x22: _Spec(14),
    0x25: _Spec(14),
    0x33: _Spec(14),
    0x3C: _Spec(14),
    0x3F: _Spec(7, 4, 5),
    0xA0: _Spec(15),
    0xA3: _Spec(15),
    0xA5: _Spec(15),
    0xA6: _Spec(15),
    0xA7: _Spec(15),
    0xAB: _Spec(15),
    0xAC: _Spec(15),
    0xAD: _Spec(15),
    0xB0: _Spec(8, 4, 2),
    0xC0: _Spec(5, 2),
    0xE0: _Spec(11),
    0xE1: _Spec(7),
    0xF1: _Spec(9, check=False),
}

PANEL_F4_LENGTHS: dict[int, _Spec] = {
    0x01: _Spec(9, check=False),
    0x03: _Spec(9, 5, check=False),
    0x05: _Spec(9, 5, check=False),
    0x15: _Spec(12, check=False),
}

_SKIP_TYPES = (0x00, 0xFD)


def panel_frame_valid(frame: bytes | bytearray, tolerant: bool = True) -> bool:
    """Validate 0D .. cs 0A, accepting pyvisonic's alternate and +/-1 checksums when tolerant."""
    if len(frame) < 4 or frame[0] != PANEL_HEADER or frame[-1] != PANEL_FOOTER:
        return False
    body, cs = frame[1:-2], frame[-2]
    want = panel_checksum(body)
    if cs == want:
        return True
    if not tolerant:
        return False
    return cs in (panel_checksum_alt(body), (want + 1) & 0xFF, (want - 1) & 0xFF)


class PanelFrameReassembler:
    """Reassemble panel serial frames from the raw UART byte stream.

    Known types use pyvisonic's fixed or variable lengths, so payload bytes equal to 0D or 0A are
    safe, and checksums are checked as tolerantly as pyvisonic does. Zero-length types end at the
    first 0A. Unknown types end at the first 0A with an exact checksum, but are abandoned once a
    complete known frame starts inside them, so a stray 0D cannot stall the stream. Anything that
    fails is resynchronised one byte at a time.
    """

    def __init__(self, max_gap: float | None = 2.0, max_size: int = PANEL_MAX_SIZE, clock=time.monotonic) -> None:
        self._buf = bytearray()
        self._max_gap = max_gap
        self._max = max_size
        self._clock = clock
        self._last = 0.0
        self.dropped = 0

    def reset(self) -> None:
        self._buf.clear()

    def _drop(self, n: int) -> None:
        if n:
            log.debug("[panel] dropping %d bytes: %s", n, redact_panel(self._buf[:n]))
        self.dropped += n
        del self._buf[:n]

    @staticmethod
    def _spec(buf: bytes | bytearray) -> _Spec | None:
        t = buf[1]
        if t == 0xF4:
            if len(buf) < 3:
                return None
            return PANEL_F4_LENGTHS.get(buf[2], _Spec(0, check=False))
        return PANEL_LENGTHS.get(t, _Spec(0))

    def _try(self, buf: bytes | bytearray | None = None, known_only: bool = False) -> tuple[str, int]:
        """Return ('frame', n), ('need', 0) or ('bad', 0) for the head of buf (default the buffer)."""
        if buf is None:
            buf = self._buf
        if len(buf) < 2:
            return "need", 0
        if buf[1] in _SKIP_TYPES:
            return "bad", 0
        spec = self._spec(buf)
        if spec is None:
            return "need", 0
        if buf[1] != 0xF4 and buf[1] not in PANEL_LENGTHS:
            return ("bad", 0) if known_only else self._try_unknown(buf)
        if spec.length == 0:
            k = buf.find(PANEL_FOOTER, 3, self._max)
            if k < 0:
                return ("bad", 0) if len(buf) >= self._max else ("need", 0)
            if not spec.check or panel_frame_valid(buf[: k + 1]):
                return "frame", k + 1
            return "bad", 0
        expected = spec.length
        if spec.varlenbytepos:
            if len(buf) <= spec.varlenbytepos:
                return "need", 0
            expected += buf[spec.varlenbytepos]
        if expected > self._max:
            return "bad", 0
        if spec.flexible:
            for k in range(max(3, expected - spec.flexible + 1), min(len(buf), expected - 1)):
                if buf[k] == PANEL_FOOTER and panel_frame_valid(buf[: k + 1]):
                    return "frame", k + 1
        if len(buf) < expected:
            return "need", 0
        candidate = buf[:expected]
        if candidate[-1] != PANEL_FOOTER:
            return "bad", 0
        if spec.check and not panel_frame_valid(candidate):
            return "bad", 0
        return "frame", expected

    def _try_unknown(self, buf: bytes | bytearray) -> tuple[str, int]:
        limit = len(buf)
        j = buf.find(PANEL_HEADER, 2)
        while j >= 0:
            if self._try(buf[j:], known_only=True)[0] == "frame":
                limit = j
                break
            j = buf.find(PANEL_HEADER, j + 1)
        k = buf.find(PANEL_FOOTER, 3, min(limit, self._max))
        while k >= 0:
            if panel_frame_valid(buf[: k + 1], tolerant=False):
                return "frame", k + 1
            k = buf.find(PANEL_FOOTER, k + 1, min(limit, self._max))
        if limit < len(buf) or len(buf) >= self._max:
            return "bad", 0
        return "need", 0

    def feed(self, data: bytes | bytearray) -> list[bytes]:
        now = self._clock()
        if self._max_gap is not None and self._buf and now - self._last >= self._max_gap:
            log.debug("[panel] stale partial frame discarded: %s", redact_panel(self._buf))
            self.dropped += len(self._buf)
            self._buf.clear()
        self._last = now
        self._buf.extend(data)
        out: list[bytes] = []
        while self._buf:
            i = self._buf.find(PANEL_HEADER)
            if i < 0:
                self._drop(len(self._buf))
                break
            self._drop(i)
            status, n = self._try()
            if status == "need":
                break
            if status == "bad":
                self._drop(1)
                continue
            out.append(bytes(self._buf[:n]))
            del self._buf[:n]
        return out
