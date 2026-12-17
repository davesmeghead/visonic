"""Wire frames of the Visonic PowerMaster serial protocol: build, parse, reassemble, redact.

Frame layout::

    0D <type> <body...> [43] <checksum> 0A

* ``43`` is present when ``type >= 0xA0``. The panel also sends its normal mode ACK as
  ``0D 02 43 BA 0A``, so a frame of type ``<= 0x1F`` may carry it too.
* The checksum covers every byte after ``0D`` up to and including the ``43``.
* The panel sends frames that carry the ``43`` in two checksum flavours: the one from
  ``checksum()`` and that value plus one (``0D 02 43 BB 0A`` is as common an ACK as
  ``0D 02 43 BA 0A``, and A5, A7, AB and B0 frames show both). Frames without the ``43``
  (3C, 3F and the short session frames) only ever use the first. ``FrameReader`` follows
  that: it takes both flavours with the ``43`` and is strict without it, so EEPROM data
  keeps the full check. We always send the first flavour.
* Body length depends on the type: none for ``type <= 0x1F``; ``f1 f2 len data[len]`` for
  ``3B``, ``3D``, ``3F`` and ``B0``; ``f1 f2`` plus 8 data bytes (10 bytes) for all others.

``0D`` and ``0A`` are ordinary values inside a body (an EEPROM address can end in ``0A``),
so nothing in here ever splits a stream on them.

Standard library only. No Home Assistant imports, no pyvisonic imports.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple

START = 0x0D
END = 0x0A
TRAILER = 0x43

T_ACK = 0x02  # acknowledge
T_DENIED = 0x08  # access denied (wrong code, or the panel is armed)
T_LOGIN = 0x09  # open a download session
T_EXIT = 0x0F  # close the session (either side sends it)
T_RETRY = 0x25  # download retry / blocked
T_INFO = 0x3C  # panel type and revision, the reply to a login
T_WRITE = 0x3D  # raw EEPROM write
T_READ = 0x3E  # raw EEPROM read request
T_DATA = 0x3F  # raw EEPROM data, the reply to a read
T_B0 = 0xB0  # PowerMaster message

SHORT_MAX = 0x1F  # types up to here have no body
TRAILER_MIN = 0xA0  # types from here carry the 43 before the checksum
VARIABLE_TYPES = frozenset({0x3B, 0x3D, 0x3F, 0xB0})  # body is f1 f2 len data[len]
FIXED_BODY = 10  # body length of every other type
MAX_BLOCK = 0xB0  # most EEPROM bytes in one read or write
MAX_FRAME = 2 + 3 + 0xFF + 3  # longest frame the type rules allow

B0_REQUEST = 0x01  # f1 of a B0 read request
B0_REPLY = 0x03  # f1 of a B0 reply from the panel
B0_WRITE = 0x00  # f1 of a B0 write, carries the download code
B0_DELETE = 0x04  # f1 of a B0 delete, carries the download code
B0_CMD_BUSY = 0x06
B0_CMD_DEVICE = 0x25
B0_CMD_SETTINGS = 0x35
B0_CMD_TABLE = 0x42

# B0 device type byte, by kind. The repeater value is not verified on a real panel.
DEVICE_TYPES: dict[str, int] = {
    "pendant": 0x01,
    "siren": 0x02,
    "sensor": 0x03,
    "keypad": 0x04,
    "keyfob": 0x05,
    "pgm": 0x0B,
    "repeater": 0x0D,
}

# B0 42 partition table, by kind (same kind names as DEVICE_TYPES).
PARTITION_TABLES: dict[str, int] = {
    "sensor": 0x36,
    "keyfob": 0x37,
    "keypad": 0x38,
    "siren": 0x39,
}


def checksum(body: Iterable[int]) -> int:
    """Return the checksum of the bytes between ``0D`` and the checksum byte.

    A one's complement sum with end-around carry, then inverted.
    """
    total = 0
    for value in body:
        total += value
        if total >= 0x100:
            total = (total & 0xFF) + 1
    return ~total & 0xFF


def _check_body(ftype: int, body: bytes) -> None:
    if ftype <= SHORT_MAX:
        if body:
            raise ValueError(f"type 0x{ftype:02x} takes no body")
    elif ftype in VARIABLE_TYPES:
        if len(body) < 3 or body[2] != len(body) - 3:
            raise ValueError(f"type 0x{ftype:02x} body must be f1 f2 len data[len]")
    elif len(body) != FIXED_BODY:
        raise ValueError(f"type 0x{ftype:02x} body must be {FIXED_BODY} bytes")


def build(ftype: int, body: bytes = b"") -> bytes:
    """Build a complete frame from a type and its body.

    The body must have the length the type demands (see the module docstring), so a frame
    that the panel could not parse is refused here and not on the wire.
    """
    if not 0 <= ftype <= 0xFF:
        raise ValueError("frame type must fit in one byte")
    body = bytes(body)
    _check_body(ftype, body)
    inner = bytes([ftype]) + body + (bytes([TRAILER]) if ftype >= TRAILER_MIN else b"")
    return bytes([START]) + inner + bytes([checksum(inner), END])


def build_b0(f1: int, cmd: int, data: bytes) -> bytes:
    """Build a PowerMaster ``B0 f1 cmd len data`` frame."""
    data = bytes(data)
    if not 0 <= f1 <= 0xFF or not 0 <= cmd <= 0xFF:
        raise ValueError("B0 f1 and cmd must each fit in one byte")
    if len(data) > 0xFF:
        raise ValueError("B0 data is limited to 255 bytes")
    return build(T_B0, bytes([f1, cmd, len(data)]) + data)


ACK = build(T_ACK)  # 0d 02 fd 0a: our ACK, and the panel's ACK inside a session
ACK_PL = bytes([START, T_ACK, TRAILER, checksum([T_ACK, TRAILER]), END])  # 0d 02 43 ba 0a
LOGIN = build(T_LOGIN)  # 0d 09 f6 0a
LOGOUT = build(T_EXIT)  # 0d 0f f0 0a

assert ACK == bytes.fromhex("0d02fd0a")
assert ACK_PL == bytes.fromhex("0d0243ba0a")
assert LOGIN == bytes.fromhex("0d09f60a")
assert LOGOUT == bytes.fromhex("0d0ff00a")


def _u16(value: int, name: str) -> bytes:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFF:
        raise ValueError(f"{name} must be an integer from 0 to 0xFFFF")
    return bytes([value & 0xFF, value >> 8])


def _u8(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFF:
        raise ValueError(f"{name} must be an integer from 0 to 0xFF")
    return value


def _index0(number: int, name: str) -> bytes:
    """Turn a 1-based zone or device number into the 0-based index on the wire."""
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= 0x10000:
        raise ValueError(f"{name} is 1-based and must be at least 1")
    return _u16(number - 1, name)


def _download_code(dc: bytes) -> bytes:
    # The value never goes into an error message: errors get logged.
    if isinstance(dc, (bytes, bytearray, memoryview)) and len(dc) == 2:
        return bytes(dc)
    raise ValueError("download code must be exactly 2 bytes")


def _digits(value: str | bytes, count: int, name: str) -> bytes:
    raw = value.encode("ascii", "replace") if isinstance(value, str) else bytes(value)
    if len(raw) != count or not all(0x30 <= b <= 0x39 for b in raw):
        raise ValueError(f"{name} must be exactly {count} ASCII digits")
    return raw


def read_req(addr: int, n: int) -> bytes:
    """Raw EEPROM read of ``n`` bytes at ``addr`` (``n`` from 1 to 0xB0). Reply: a 3F frame."""
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_BLOCK:
        raise ValueError(f"read length must be from 1 to {MAX_BLOCK}")
    head = _u16(addr, "address")
    if addr + n > 0x10000:
        raise ValueError("read runs past address 0xFFFF")
    return build(T_READ, head + _u16(n, "length") + bytes([0xB0, 0, 0, 0, 0, 0]))


def write_req(addr: int, data: bytes) -> bytes:
    """Raw EEPROM write of ``data`` at ``addr`` (1 to 0xB0 bytes). Only works in a session."""
    data = bytes(data)
    if not 1 <= len(data) <= MAX_BLOCK:
        raise ValueError(f"write length must be from 1 to {MAX_BLOCK}")
    head = _u16(addr, "address")
    if addr + len(data) > 0x10000:
        raise ValueError("write runs past address 0xFFFF")
    return build(T_WRITE, head + bytes([len(data)]) + data)


def b0_read_index(idx: int) -> bytes:
    """PowerMaster read of settings index ``idx`` (no session needed). Reply: ``B0 03 35``."""
    return build_b0(B0_REQUEST, B0_CMD_SETTINGS, bytes([0x02, 0xFF, 0x08, 0xFF, 0x02]) + _u16(idx, "index"))


def enrol_req(dc: bytes, prefix3: str | bytes, id4: str | bytes, zone: int) -> bytes:
    """Enrol the device with enrolment ID ``prefix3-id4`` into 1-based ``zone`` (in a session)."""
    data = (
        _download_code(dc)
        + bytes([0x01, 0xFF, 0x08, 0xFF, 0x09])
        + _digits(prefix3, 3, "enrolment prefix")
        + _digits(id4, 4, "enrolment id")
        + _index0(zone, "zone")
    )
    return build_b0(B0_WRITE, B0_CMD_DEVICE, data)


def delete_req(dc: bytes, devtype: int, number: int) -> bytes:
    """Delete the 1-based device ``number`` of B0 device type ``devtype`` (in a session)."""
    data = (
        _download_code(dc)
        + bytes([0x01, 0xFF, 0x08, _u8(devtype, "device type"), 0x02])
        + _index0(number, "device number")
    )
    return build_b0(B0_DELETE, B0_CMD_DEVICE, data)


def partition_req(dc: bytes, table: int, number: int, mask: int) -> bytes:
    """Set the partition ``mask`` of 1-based element ``number`` in partition ``table`` (in a session)."""
    data = (
        _download_code(dc)
        + bytes([0x01, 0xFF, 0x08, 0x0C, 0x05])
        + _u16(table, "table")
        + _index0(number, "element number")
        + bytes([_u8(mask, "partition mask")])
    )
    return build_b0(B0_WRITE, B0_CMD_TABLE, data)


# ---- Session-less settings access (proven live with two other masters on the line) ----
# These four need no login. The panel ACKs them with the normal mode ACK (0D 02 43 BA 0A)
# and answers a read with a B0 03 reply. A table id is the settings index of an array
# valued setting; its elements count from 0 (zone 13 is element 12).


def _value(value: bytes, name: str) -> bytes:
    if not isinstance(value, (bytes, bytearray, memoryview)) or not 1 <= len(value) <= MAX_BLOCK:
        raise ValueError(f"{name} must be 1 to {MAX_BLOCK} bytes")
    return bytes(value)


def index_read_req(idx: int) -> bytes:
    """Read settings index ``idx``: ``B0 01 35 07 | 02 FF 08 FF 02 idxL idxH``. Reply: ``B0 03 35``."""
    return b0_read_index(idx)


def index_write_req(dc: bytes, idx: int, value: bytes) -> bytes:
    """Write settings index ``idx``: ``B0 00 35 len | DC0 DC1 01 FF 08 FF n idxL idxH value`` (n = 2 + len(value))."""
    value = _value(value, "value")
    data = (
        _download_code(dc)
        + bytes([0x01, 0xFF, 0x08, 0xFF, _u8(2 + len(value), "record length")])
        + _u16(idx, "index")
        + value
    )
    return build_b0(B0_WRITE, B0_CMD_SETTINGS, data)


def table_read_req(tbl: int, first: int, last: int) -> bytes:
    """Read elements ``first..last`` (0-based, inclusive) of table ``tbl``.

    ``B0 01 42 0B | 02 FF 08 0C 06 tblL tblH firstL firstH lastL lastH``. Reply: ``B0 03 42``.
    """
    head = _u16(tbl, "table") + _u16(first, "first element") + _u16(last, "last element")
    if last < first:
        raise ValueError("last element must not be below the first")
    return build_b0(B0_REQUEST, B0_CMD_TABLE, bytes([0x02, 0xFF, 0x08, 0x0C, 0x06]) + head)


def table_write_req(dc: bytes, tbl: int, element: int, value: bytes) -> bytes:
    """Write 0-based ``element`` of table ``tbl``.

    ``B0 00 42 len | DC0 DC1 01 FF 08 0C n tblL tblH elL elH value`` (n = 4 + len(value)).
    """
    value = _value(value, "value")
    data = (
        _download_code(dc)
        + bytes([0x01, 0xFF, 0x08, 0x0C, _u8(4 + len(value), "record length")])
        + _u16(tbl, "table")
        + _u16(element, "element")
        + value
    )
    return build_b0(B0_WRITE, B0_CMD_TABLE, data)


def _checksum_ok(found: int, body: Iterable[int], *, trailer: bool) -> bool:
    """Check a received checksum. With the 43 trailer the panel also uses the value plus one."""
    expected = checksum(body)
    return found == expected or (trailer and found == (expected + 1) & 0xFF)


def _scan(buf: bytes | bytearray, pos: int, end: int) -> int:
    """Try to recognise one frame at ``buf[pos:end]``, which starts with ``0D``.

    Returns the frame length when a complete, valid frame is there, 0 when more bytes are
    needed to decide, and -1 when the bytes at ``pos`` cannot be the start of a frame.
    """
    avail = end - pos
    if avail < 2:
        return 0
    ftype = buf[pos + 1]

    if ftype <= SHORT_MAX:
        if avail < 4:
            return 0
        if buf[pos + 3] == END and buf[pos + 2] == checksum((ftype,)):
            return 4
        if buf[pos + 2] != TRAILER:
            return -1
        if avail < 5:
            return 0
        if buf[pos + 4] == END and _checksum_ok(buf[pos + 3], (ftype, TRAILER), trailer=True):
            return 5
        return -1

    if ftype in VARIABLE_TYPES:
        if avail < 5:
            return 0
        body = 3 + buf[pos + 4]
    else:
        body = FIXED_BODY
    trailer = 1 if ftype >= TRAILER_MIN else 0
    total = 2 + body + trailer + 2
    if avail < total:
        return 0
    last = pos + total - 1
    if buf[last] != END:
        return -1
    if trailer and buf[last - 2] != TRAILER:
        return -1
    if not _checksum_ok(buf[last - 1], buf[pos + 1 : last - 1], trailer=bool(trailer)):
        return -1
    return total


def is_valid(frame: bytes) -> bool:
    """Return True when ``frame`` is exactly one complete frame with a correct checksum."""
    frame = bytes(frame)
    return len(frame) >= 4 and frame[0] == START and _scan(frame, 0, len(frame)) == len(frame)


class FrameReader:
    """Reassemble frames from a byte stream that arrives in arbitrary pieces.

    ``feed`` returns the complete, validated frames found so far. A frame is accepted only
    when its length (from the type rules) puts ``0A`` at the end and the checksum matches.
    When the bytes at a ``0D`` turn out not to be a frame, one byte is dropped and the scan
    starts again, so garbage costs nothing but itself.

    A candidate that is still incomplete is kept until more bytes arrive. The caller decides
    when a partial frame has gone stale and calls ``reset``.

    Frames outside the type rules (the ``07`` frame with a body and the ``F4`` camera image
    frames this panel sends during an image transfer) are not recognised and count as garbage.
    """

    MAX_BUFFER = 4096

    def __init__(self, max_buffer: int = MAX_BUFFER) -> None:
        if max_buffer < MAX_FRAME:
            raise ValueError(f"max_buffer must be at least {MAX_FRAME}")
        self._max = max_buffer
        self._buf = bytearray()
        self.dropped = 0  # bytes discarded as garbage since creation

    @property
    def pending(self) -> int:
        """Number of buffered bytes that belong to a frame still being received."""
        return len(self._buf)

    def reset(self) -> None:
        """Forget any partial frame."""
        self.dropped += len(self._buf)
        self._buf.clear()

    def feed(self, data: bytes) -> list[bytes]:
        """Add received bytes and return every complete, validated frame, in order."""
        buf = self._buf
        buf += data
        frames: list[bytes] = []
        pos = 0
        end = len(buf)
        while pos < end:
            start = buf.find(START, pos)
            if start < 0:
                self.dropped += end - pos
                pos = end
                break
            self.dropped += start - pos
            pos = start
            size = _scan(buf, pos, end)
            if size > 0:
                frames.append(bytes(buf[pos : pos + size]))
                pos += size
            elif size == 0:
                break
            else:
                self.dropped += 1
                pos += 1
        del buf[:pos]
        if len(buf) > self._max:  # cannot happen while MAX_FRAME < max_buffer; kept as a hard bound
            excess = len(buf) - self._max
            self.dropped += excess
            del buf[:excess]
        return frames


def frame_type(frame: bytes) -> int:
    """Return the type byte of a frame."""
    if len(frame) < 2:
        raise ValueError("frame is too short to have a type")
    return frame[1]


def is_ack(frame: bytes) -> bool:
    """Return True for any ACK: ``0D 02 FD 0A``, ``0D 02 43 BA 0A`` or ``0D 02 43 BB 0A``."""
    return len(frame) >= 2 and frame[1] == T_ACK


def is_session_ack(frame: bytes) -> bool:
    """Return True for ``0D 02 FD 0A``, the ACK the panel gives inside a download session."""
    return bytes(frame) == ACK


def is_normal_ack(frame: bytes) -> bool:
    """Return True for the normal mode ACK (``0D 02 43 BA 0A`` or ``0D 02 43 BB 0A``).

    As the answer to a write, delete or enrol it means the panel was not in a session and
    ignored the command.
    """
    return len(frame) == 5 and frame[1] == T_ACK and frame[2] == TRAILER


def is_busy(frame: bytes) -> bool:
    """Return True for the panel's ``B0 03 06`` "busy, retry later" reply."""
    return len(frame) >= 4 and frame[1] == T_B0 and frame[2] == B0_REPLY and frame[3] == B0_CMD_BUSY


def _block(frame: bytes, ftype: int, name: str) -> tuple[int, bytes]:
    if len(frame) < 7 or frame[1] != ftype or len(frame) < 5 + frame[4] + 2:
        raise ValueError(f"not a complete {name} frame")
    return frame[2] | frame[3] << 8, bytes(frame[5 : 5 + frame[4]])


def parse_3f(frame: bytes) -> tuple[int, bytes]:
    """Split an EEPROM data frame (3F) into ``(address, data)``."""
    return _block(frame, T_DATA, "3F")


def parse_3c(frame: bytes) -> tuple[int, int]:
    """Split a panel info frame (3C) into ``(panel_type, revision)``.

    Our panel answers ``0d 3c fd 0a 00 00 3f 08 ...`` which is ``(8, 0x3F)``.
    """
    if len(frame) < 14 or frame[1] != T_INFO:
        raise ValueError("not a complete 3C frame")
    return frame[7], frame[6]


def parse_b0(frame: bytes) -> tuple[int, int, bytes]:
    """Split a PowerMaster frame (B0) into ``(f1, cmd, data)``.

    ``data`` is everything the length byte covers. In a reply from the panel that includes
    a trailing message counter byte after the records.
    """
    if len(frame) < 8 or frame[1] != T_B0 or len(frame) < 5 + frame[4] + 3:
        raise ValueError("not a complete B0 frame")
    return frame[2], frame[3], bytes(frame[5 : 5 + frame[4]])


def b0_records(data: bytes) -> list[tuple[int, int, int, bytes]]:
    """Split B0 reply data into its records: a list of ``(r0, type, sub, payload)``.

    Reply data is a run of ``[r0][type][sub][len][payload]`` records and then one message
    counter byte. Parsing stops at the first position that cannot hold a whole record, so
    the counter (and any data that is not record shaped, such as a busy reply) is left out.
    """
    data = bytes(data)
    records: list[tuple[int, int, int, bytes]] = []
    pos = 0
    while pos + 4 <= len(data):
        stop = pos + 4 + data[pos + 3]
        if stop > len(data):
            break
        records.append((data[pos], data[pos + 1], data[pos + 2], data[pos + 4 : stop]))
        pos = stop
    return records


def parse_b0_index(frame: bytes) -> tuple[int, int, bytes] | None:
    """Decode a ``B0 03 35`` reply to a read by index into ``(index, dtype, values)``.

    Returns None when ``frame`` is anything else, so it also works as a filter in a
    predicate: other masters on the line read other indexes at the same time.
    """
    try:
        f1, cmd, data = parse_b0(frame)
    except ValueError:
        return None
    if f1 != B0_REPLY or cmd != B0_CMD_SETTINGS:
        return None
    records = b0_records(data)
    if not records or len(records[0][3]) < 3:
        return None
    payload = records[0][3]
    return payload[0] | payload[1] << 8, payload[2], payload[3:]


def parse_index_reply(frame: bytes) -> tuple[int, int, bytes] | None:
    """Decode a ``B0 03 35`` reply into ``(index, dtype, value_bytes)``; None for any other frame.

    ``0d b0 03 35 09 ff 08 ff 04 2d 01 04 01 b9 43 d1 0a`` is ``(0x12D, 4, b"\x01")``: one
    record ``FF 08 FF n | idxL idxH dtype value...``, then one running counter byte (``b9``)
    before the ``43``. dtype: 0 ASCII, 1 BCD, 2 UINT32, 3 UINT16, 4 UINT8, 5 BIT, 6 to 9
    strings, 10 UNICODE.
    """
    return parse_b0_index(frame)


class TableReply(NamedTuple):
    """A ``B0 03 42`` reply: ``count`` elements of ``bits`` bits each, starting at ``first``."""

    table: int
    total: int  # number of elements the table has
    bits: int  # size of one element
    dtype: int
    first: int
    count: int
    values: bytes


_TABLE_HEAD = 14  # payload bytes in front of the values


def parse_table_reply(frame: bytes) -> TableReply | None:
    """Decode a ``B0 03 42`` reply; None for any other frame.

    The record payload is ``tblL tblH | totalL totalH | bitsL bitsH | 00 00 | dtype | xx |
    firstL firstH | countL countH | values...`` and one running counter byte follows the
    record. Other masters read whole tables all the time, so a caller must compare table,
    first and count with what it asked for.
    """
    try:
        f1, cmd, data = parse_b0(frame)
    except ValueError:
        return None
    if f1 != B0_REPLY or cmd != B0_CMD_TABLE:
        return None
    records = b0_records(data)
    if not records or len(records[0][3]) < _TABLE_HEAD:
        return None
    p = records[0][3]
    return TableReply(
        table=p[0] | p[1] << 8,
        total=p[2] | p[3] << 8,
        bits=p[4] | p[5] << 8,
        dtype=p[8],
        first=p[10] | p[11] << 8,
        count=p[12] | p[13] << 8,
        values=p[_TABLE_HEAD:],
    )


MASK = "**"

# Legacy login (download start): 0D 24 00 00 <download code> ... Its whole body is masked.
_LOGIN_WITH_CODE = 0x24

# 3B, 3D and 3F all carry aL aH n data[n]: the data is EEPROM content.
_BLOCK_TYPES = frozenset({0x3B, T_WRITE, T_DATA})

# In a B0 35 / B0 42 frame the first 7 data bytes are record header, index and data type.
# What follows are setting values, and several indexes hold codes (user, download,
# installer, master, guard), so the values never go into a log.
_B0_VALUE_CMDS = frozenset({B0_CMD_SETTINGS, B0_CMD_TABLE})
_B0_CLEAR_BYTES = 7


def _structure_ok(frame: bytes) -> bool:
    """Return True when ``frame`` has the length its type demands (checksum not checked)."""
    size = len(frame)
    if size < 4 or frame[0] != START or frame[-1] != END:
        return False
    ftype = frame[1]
    if ftype <= SHORT_MAX:
        return size == 4 or (size == 5 and frame[2] == TRAILER)
    if ftype in VARIABLE_TYPES:
        body = 3 + frame[4] if size > 4 else -1
    else:
        body = FIXED_BODY
    trailer = 1 if ftype >= TRAILER_MIN else 0
    return body >= 0 and size == 2 + body + trailer + 2


def _touches(addr: int, count: int, ranges: Iterable[tuple[int, int]]) -> bool:
    last = addr + count - 1
    for first, second in ranges:
        low, high = (first, second) if first <= second else (second, first)
        if addr <= high and last >= low:
            return True
    return False


def _hidden(raw: bytes, sensitive_ranges: Iterable[tuple[int, int]] | None) -> list[bool]:
    """Return, for each byte of ``raw``, whether it must be masked in a log."""
    size = len(raw)
    hidden = [False] * size

    def hide(start: int, stop: int) -> None:
        for i in range(max(start, 0), min(stop, size)):
            hidden[i] = True

    if not size or raw[0] != START:
        hide(0, size)
    elif not _structure_ok(raw):
        hide(2, size - 1 if raw[-1] == END else size)
    else:
        ftype = raw[1]
        if ftype == _LOGIN_WITH_CODE:
            hide(2, size - 2)
        elif ftype in _BLOCK_TYPES:
            count = raw[4]
            if count and (sensitive_ranges is None or _touches(raw[2] | raw[3] << 8, count, sensitive_ranges)):
                hide(5, 5 + count)
        elif ftype == T_B0:
            data_end = 5 + raw[4]
            if raw[2] in (B0_WRITE, B0_DELETE):
                hide(5, min(7, data_end))
            elif raw[3] in _B0_VALUE_CMDS:
                hide(5 + _B0_CLEAR_BYTES, data_end)
        if any(hidden):
            hidden[size - 2] = True
    return hidden


def redact(frame: bytes, sensitive_ranges: Iterable[tuple[int, int]] | None = ()) -> str:
    """Return ``frame`` as spaced hex that is safe to log: every code byte shows as ``**``.

    * B0 frames with f1 ``00`` or ``04`` (write, delete): the download code is masked.
    * 3B / 3D / 3F frames: the data is masked when its address range touches one of
      ``sensitive_ranges``, a list of ``(start, end)`` EEPROM addresses. ``end`` counts as
      part of the range, so a half-open range only ever masks one byte too many. Pass
      ``None`` when the ranges are not known: then the data is always masked.
    * Login frames that carry a payload (type ``24``, or ``09`` with extra bytes): the
      whole payload is masked.
    * B0 ``35`` / ``42`` frames that are not a write: setting values are masked, the
      record header, index and data type stay readable.
    * Anything that is not a well formed frame: everything after the type is masked.

    Whenever a byte is masked the checksum is masked too, because the checksum of a frame
    with two hidden bytes gives away their sum. Never raises.
    """
    try:
        raw = bytes(frame)
    except (TypeError, ValueError):
        return MASK
    size = len(raw)
    try:
        hidden = _hidden(raw, sensitive_ranges)
    except Exception:  # noqa: BLE001 - a bad range list must fail closed, not open
        hidden = [True] * size
    return " ".join(MASK if masked else f"{value:02x}" for value, masked in zip(raw, hidden))
