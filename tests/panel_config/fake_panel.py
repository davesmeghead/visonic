"""A fake PowerMaster panel on 127.0.0.1 for the engine tests.

It speaks the wire protocol the way the real panel was seen to (design contract sections 1,
4 and 5) over one EEPROM image, with the settings map supplying every address:

* Login ``0D 09`` opens a download session: ACK ``0D 02 FD 0A`` and the 3C info frame.
  The session belongs to the line, not to a TCP connection, and ends on ``0D 0F`` or after
  ONE command (the panel then sends ``0D 0F F0 0A`` itself). A logout only ends the session
  when it comes over the connection that logged in: on the real line bytes keep their
  order, here two TCP connections can be served out of order, and a logout that was sent
  before the next login must not end that next session.
* 3E / 3D and B0 25 enrol / delete only work in a session. Outside one they are ACKed with
  ``0D 02 43 BA 0A`` and ignored.
* B0 35 / B0 42 reads and writes work without a session (ACK ``0D 02 43 BA 0A``).
* Any B0 frame that carries a wrong download code is answered with ``0D 08 F7 0A``.

Fault knobs (plain attributes, a count is used up one per event):

* ``drop_login_replies``       the next N logins get no answer at all
* ``end_session_after_login``  the next N logins are answered, then the session is gone
                               (another master stole the line): the command gets ``43 BA``
* ``busy_replies``             the next N commands get ``B0 03 06`` and do nothing
* ``drop_b0_replies``          the next N session-less B0 requests get no answer at all
* ``noise``                    A5 status, ``B0 03 24`` and replies meant for other masters
                               are interleaved around every reply
* ``armed``                    every login is answered with ``0D 08 F7 0A``
* ``stuck``                    addresses whose writes are ACKed but not stored
* ``hang_up``                  the next N enrol / delete commands are carried out, then the
                               TCP connection drops before the ACK
* ``b0_session_ack``           the ACK for a B0 command inside a session. The contract says
                               ``0D 02 FD 0A``; the first live logs showed ``0D 02 43 BA 0A``
* ``one_command_per_session``  False keeps the session open until the logout

Behaviours learned on the real panel (16 Dec 2026), each off unless switched on:

* ``drop_glued_commands``      seconds: a command that arrives within this time of the 3C
                               login reply is dropped without any reply (seen live with 0 ms;
                               the engine waits ``command_delay`` = 0.2 s). Measured on
                               ``glue_clock`` (real loop time unless a test sets one; the
                               tests pass a virtual clock that moves only when the engine's
                               ``command_sleep`` runs, so the check never depends on load).
* ``busy_after_session``       seconds: after a session ends the panel is in installer
                               programming for this long. B0 requests get busy (B0 03 06) and
                               a login gets a 3C whose byte 9 is 07, after which the command
                               is ignored. Measured on ``clock`` (a test passes the engine's
                               virtual clock so that the 10 s gap costs no real time).
* ``answer_identity_index``    index 0x24 answers 3f 08 (revision 63, type 8), the same pair
                               as the 3C login reply (on by default)
* ``answer_code_index``        index 0x0F answers the download code (on by default)

``log`` holds what the panel was asked, in order, as tuples that start with a name
(``login``, ``logout``, ``read``, ``write``, ``index_read``, ``index_write``, ``table_read``,
``table_write``, ``enrol``, ``delete``, ``partition`` is a ``table_write``) and
``ignored`` / ``busy`` / ``denied`` / ``dropped`` for what it did not do.
"""

from __future__ import annotations

import asyncio
from typing import Any, Self

from panel_config import frames

HOST = "127.0.0.1"
INFO = bytes.fromhex("0d3cfd0a00003f080100000073" "0a")
DENIED = bytes.fromhex("0d08f70a")
BUSY = bytes.fromhex("0d b0 03 06 02 0d 00 43 f3 0a".replace(" ", ""))
STATUS = bytes.fromhex("0d a5 00 04 00 44 00 00 20 01 00 00 43 ae 0a".replace(" ", ""))
B0_24 = bytes.fromhex(
    "0d b0 03 24 1a ff 08 ff 15 04 00 00 00 20 00 00 00 1b 05 14 10 0c 1a 14 04 01 07 84 00 00"
    " cb 43 af 0a".replace(" ", "")
)
NOISE_BYTE = 0xEE  # the value in every reply that is meant for another master
NOT_READY_INFO = frames.build(frames.T_INFO, INFO[2:9] + b"\x07" + INFO[10:-2])  # 3C, byte 9 = 07
IDENTITY = bytes([0x3F, 0x08])  # index 0x24: revision, panel type
RECORD_SIZE = 10
PARTITION_TABLES = {"zone": 0x36, "keyfob": 0x37, "keypad": 0x38, "siren": 0x39}
KIND_OF_DEVTYPE = {0x03: "zone", 0x05: "keyfob", 0x04: "keypad", 0x02: "siren", 0x01: "pendant"}


def _u16(value: int) -> bytes:
    return bytes([value & 0xFF, value >> 8])


class FakePanel:
    """``async with FakePanel(settings_map, index_map) as panel:`` then connect to ``panel.port``."""

    def __init__(
        self,
        settings_map: Any,
        index_map: dict[str, dict[str, Any]] | None = None,
        *,
        download_code: bytes = b"\x12\x34",
        clock: Any = None,
    ) -> None:
        self.map = settings_map
        self.eeprom = bytearray(0x10000)
        self.dc = bytes(download_code)
        self.eeprom[0x20E:0x210] = self.dc
        self.info = INFO

        # table id -> address of each one byte element; settings index -> address
        self.tables: dict[int, list[int]] = {}
        self.scalars: dict[int, int] = {}
        for base, entry in (index_map or {}).items():
            addrs = [s.addr for s in settings_map.settings if s.base == base]
            if entry["kind"] == "table":
                self.tables[entry["index"]] = addrs
            elif addrs:
                self.scalars[entry["index"]] = addrs[0]
        for kind, table in PARTITION_TABLES.items():
            self.tables[table] = [
                next(s.addr for s in settings_map.for_device(kind, number) if "PARTITON" in s.base)
                for number in settings_map.device_numbers(kind)
            ]

        self.drop_login_replies = 0
        self.end_session_after_login = 0
        self.busy_replies = 0
        self.drop_b0_replies = 0
        self.noise = False
        self.armed = False
        self.stuck: set[int] = set()
        self.hang_up = 0
        self.b0_session_ack = frames.ACK
        self.one_command_per_session = True
        self.drop_glued_commands = 0.0
        self.busy_after_session = 0.0
        self.answer_identity_index = True
        self.answer_code_index = True
        self._clock = clock
        self.glue_clock: Any = None  # the clock of drop_glued_commands (None: real loop time)
        self._info_sent_at: float | None = None  # glue_clock time the last 3C went out
        self._session_ended_at: float | None = None  # on ``clock``
        self._not_ready = False  # the last login was answered with 3C status 07

        self.in_session = False
        self._owner: object = None  # the connection whose login opened the session
        self.log: list[tuple[Any, ...]] = []
        self.read_log: list[tuple[int, int]] = []  # every 3E asked for: (address, count)
        self.clients = 0
        self.peak_clients = 0
        self.connections = 0
        self.port = 0
        self._counter = 0x80
        self._drop_now = False
        self._server: asyncio.Server | None = None
        self._handlers: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------ test helpers

    def poke(self, addr: int, data: bytes | int) -> None:
        data = bytes([data]) if isinstance(data, int) else bytes(data)
        self.eeprom[addr : addr + len(data)] = data

    def peek(self, addr: int, count: int = 1) -> bytes:
        return bytes(self.eeprom[addr : addr + count])

    def setting_addr(self, key: str) -> int:
        return self.map[key].addr

    def record_addr(self, kind: str, number: int) -> int:
        return next(s.addr for s in self.map.for_device(kind, number) if s.type == "RFID")

    def now(self) -> float:
        """The panel's clock for ``busy_after_session``."""
        return self._clock() if self._clock is not None else asyncio.get_running_loop().time()

    def _end_session(self) -> None:
        if self.in_session:
            self._session_ended_at = self.now()
        self.in_session = False

    def _programming(self) -> bool:
        """Still in installer programming after the last session (``busy_after_session``)."""
        return (
            self.busy_after_session > 0
            and self._session_ended_at is not None
            and self.now() - self._session_ended_at < self.busy_after_session
        )

    def _glued(self) -> bool:
        """The command came too soon after the 3C (``drop_glued_commands``)."""
        if self.drop_glued_commands <= 0 or self._info_sent_at is None:
            return False
        return self._glue_now() - self._info_sent_at < self.drop_glued_commands

    def _glue_now(self) -> float:
        return self.glue_clock() if self.glue_clock is not None else asyncio.get_running_loop().time()

    def _refused_in_session(self, what: str) -> bool:
        """A command inside a session that the panel drops without a reply."""
        if self._not_ready:
            self.log.append(("ignored", what, "not ready"))
            return True
        if self.in_session and self._glued():
            self.log.append(("dropped", what, "glued to the 3C"))
            return True
        return False

    def names(self) -> list[str]:
        return [entry[0] for entry in self.log]

    def count(self, name: str) -> int:
        return self.names().count(name)

    async def settle(self, timeout: float = 2.0) -> None:
        """Wait until every connection has gone and with it every byte sent has been handled.

        A client that has closed its link may be ahead of the panel: its last frame (the
        logout) is handled a moment later. Call this before looking at ``log``.
        """
        deadline = asyncio.get_running_loop().time() + timeout
        while self.clients and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.002)

    # ------------------------------------------------------------------ server

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._client, HOST, 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        assert self._server is not None
        self._server.close()
        for task in list(self._handlers):
            task.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        try:
            await asyncio.wait_for(self._server.wait_closed(), 2)
        except TimeoutError:
            pass

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        self.clients += 1
        self.connections += 1
        self.peak_clients = max(self.peak_clients, self.clients)
        decoder = frames.FrameReader()
        try:
            while data := await reader.read(4096):
                for frame in decoder.feed(data):
                    out = self._answer(frame, writer)
                    if self._drop_now:
                        self._drop_now = False
                        return
                    if out:
                        writer.write(b"".join(self._with_noise(frame, out)))
                        await writer.drain()
                        if any(frames.frame_type(f) == frames.T_INFO for f in out):
                            self._info_sent_at = self._glue_now()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self.clients -= 1
            self._handlers.discard(task)
            writer.close()

    # ------------------------------------------------------------------ noise

    def _next_counter(self) -> int:
        self._counter = (self._counter + 1) & 0xFF
        return self._counter

    def _with_noise(self, request: bytes, out: list[bytes]) -> list[bytes]:
        """Wrap a reply in frames that belong to other masters on the line."""
        if not self.noise:
            return out
        foreign = [
            STATUS,
            B0_24,
            frames.build(frames.T_DATA, bytes([0x00, 0x01, 0x02, NOISE_BYTE, NOISE_BYTE])),  # 3F at 0x0100
            self.index_reply(0x7FFE, bytes([NOISE_BYTE])),
        ]
        if request[1] == frames.T_B0 and request[3] == frames.B0_CMD_TABLE and request[2] == frames.B0_REQUEST:
            table = request[10] | request[11] << 8
            first = request[12] | request[13] << 8
            last = request[14] | request[15] << 8
            total = len(self.tables.get(table, ())) or 64
            if (first, last) != (0, total - 1):  # somebody else reads the whole table
                foreign.append(self.table_reply(table, 0, bytes([NOISE_BYTE]) * total, total))
            foreign.append(self.table_reply(table ^ 0x4000, first, bytes([NOISE_BYTE]) * (last - first + 1), total))
        mixed: list[bytes] = list(foreign)
        for frame in out:
            mixed.append(frame)
            mixed.extend((STATUS, B0_24))
        return mixed

    # ------------------------------------------------------------------ replies

    def index_reply(self, idx: int, values: bytes) -> bytes:
        payload = _u16(idx) + bytes([0x04]) + values
        data = bytes([0xFF, 0x08, 0xFF, len(payload)]) + payload + bytes([self._next_counter()])
        return frames.build_b0(frames.B0_REPLY, frames.B0_CMD_SETTINGS, data)

    def table_reply(self, table: int, first: int, values: bytes, total: int) -> bytes:
        payload = (
            _u16(table) + _u16(total) + _u16(8) + bytes([0x00, 0x00, 0x04, 0x1E]) + _u16(first) + _u16(len(values)) + values
        )
        data = bytes([0xFF, 0x08, 0xFF, len(payload)]) + payload + bytes([self._next_counter()])
        return frames.build_b0(frames.B0_REPLY, frames.B0_CMD_TABLE, data)

    def _store(self, addr: int, data: bytes) -> None:
        for offset, value in enumerate(data):
            if addr + offset not in self.stuck:
                self.eeprom[addr + offset] = value

    def _session_done(self, out: list[bytes]) -> list[bytes]:
        """The panel ends the session itself once the one command is done."""
        if self.one_command_per_session:
            self._end_session()
            out.append(frames.LOGOUT)
        return out

    def _busy(self, what: str) -> bool:
        if self.busy_replies > 0:
            self.busy_replies -= 1
            self.log.append(("busy", what))
            return True
        return False

    # ------------------------------------------------------------------ the panel

    def _answer(self, frame: bytes, connection: object = None) -> list[bytes]:
        ftype = frames.frame_type(frame)
        if ftype == frames.T_ACK:
            return []
        if ftype == frames.T_LOGIN:
            self._owner = connection
            return self._login()
        if ftype == frames.T_EXIT:
            self.log.append(("logout",))
            if connection is self._owner:
                self._end_session()
                self._not_ready = False
            return []
        if ftype == frames.T_READ:
            addr = frame[2] | frame[3] << 8
            count = frame[4] | frame[5] << 8
            self.read_log.append((addr, count))
            if self._refused_in_session("read"):
                return []
            if not self.in_session:
                self.log.append(("ignored", "read", addr, count))
                return [frames.ACK_PL]
            if self._busy("read"):
                return [BUSY]
            self.log.append(("read", addr, count))
            data = frames.build(frames.T_DATA, _u16(addr) + bytes([count]) + self.peek(addr, count))
            return self._session_done([frames.ACK, data])
        if ftype == frames.T_WRITE:
            addr, data = frame[2] | frame[3] << 8, bytes(frame[5 : 5 + frame[4]])
            if self._refused_in_session("write"):
                return []
            if not self.in_session:
                self.log.append(("ignored", "write", addr, data))
                return [frames.ACK_PL]
            if self._busy("write"):
                return [BUSY]
            self.log.append(("write", addr, data))
            self._store(addr, data)
            return self._session_done([frames.ACK])
        if ftype == frames.T_B0:
            return self._b0(*frames.parse_b0(frame))
        self.log.append(("unknown", ftype))
        return [frames.ACK_PL]

    def _login(self) -> list[bytes]:
        self.log.append(("login",))
        if self.armed:
            self.log.append(("denied", "login"))
            return [DENIED]
        if self.drop_login_replies > 0:
            self.drop_login_replies -= 1
            self.log.append(("dropped", "login"))
            return []
        if self._programming():
            self.log.append(("not ready", "login"))
            self.in_session = False
            self._not_ready = True
            return [frames.ACK, NOT_READY_INFO]
        self._not_ready = False
        self.in_session = True
        if self.end_session_after_login > 0:
            self.end_session_after_login -= 1
            self.in_session = False
        return [frames.ACK, self.info]

    def _b0(self, f1: int, cmd: int, data: bytes) -> list[bytes]:
        if cmd == frames.B0_CMD_DEVICE and f1 in (frames.B0_WRITE, frames.B0_DELETE):
            if self._refused_in_session("enrol" if f1 == frames.B0_WRITE else "delete"):
                return []
            return self._device(f1, data)
        if self._refused_in_session(f"b0 {cmd:02x}"):
            return []
        if not self.in_session and self._programming():
            self.log.append(("busy", "installer programming"))
            return [BUSY]
        if cmd in (frames.B0_CMD_SETTINGS, frames.B0_CMD_TABLE) and f1 in (frames.B0_REQUEST, frames.B0_WRITE):
            if self.drop_b0_replies > 0:
                self.drop_b0_replies -= 1
                self.log.append(("dropped", "b0", cmd))
                return []
            if self._busy(f"b0 {cmd:02x}"):
                return [BUSY]
            ack = self.b0_session_ack if self.in_session else frames.ACK_PL
            if f1 == frames.B0_REQUEST:
                out = [ack, *self._settings_read(cmd, data)]
            else:
                if data[:2] != self.dc:
                    self.log.append(("denied", "b0 write"))
                    return [DENIED]
                self._settings_write(cmd, data[2:])
                out = [ack]
            return self._session_done(out) if self.in_session else out
        self.log.append(("unknown", "b0", f1, cmd))
        return [frames.ACK_PL]

    def _settings_read(self, cmd: int, data: bytes) -> list[bytes]:
        if cmd == frames.B0_CMD_SETTINGS:  # 02 FF 08 FF 02 idxL idxH
            idx = data[5] | data[6] << 8
            self.log.append(("index_read", idx))
            if idx == 0x24 and self.answer_identity_index:  # IND_PANEL_TYPE: same pair as the 3C
                return [self.index_reply(idx, IDENTITY)]
            if idx == 0x0F and self.answer_code_index:  # IND_DOWNLOAD_CODE: the two bytes at 0x20E (the real panel answers dtype 1, BCD)
                return [self.index_reply(idx, bytes(self.eeprom[0x20E:0x210]))]
            if idx in self.scalars:
                return [self.index_reply(idx, self.peek(self.scalars[idx]))]
            if idx in self.tables:  # an array valued index answers with the whole array
                return [self.index_reply(idx, bytes(self.eeprom[a] for a in self.tables[idx]))]
            return []
        table, first, last = (data[i] | data[i + 1] << 8 for i in (5, 7, 9))  # 02 FF 08 0C 06 tbl first last
        self.log.append(("table_read", table, first, last))
        addrs = self.tables.get(table)
        if addrs is None or first >= len(addrs):
            return []
        values = bytes(self.eeprom[a] for a in addrs[first : last + 1])
        return [self.table_reply(table, first, values, len(addrs))]

    def _settings_write(self, cmd: int, data: bytes) -> None:
        if cmd == frames.B0_CMD_SETTINGS:  # 01 FF 08 FF n idxL idxH value
            idx, value = data[5] | data[6] << 8, data[7 : 5 + data[4]]
            self.log.append(("index_write", idx, value))
            if idx in self.scalars:
                self._store(self.scalars[idx], value[:1])
            return
        table, element = data[5] | data[6] << 8, data[7] | data[8] << 8  # 01 FF 08 0C n tbl el value
        value = data[9 : 5 + data[4]]
        self.log.append(("table_write", table, element, value))
        addrs = self.tables.get(table, ())
        if element < len(addrs):
            self._store(addrs[element], value[:1])

    def _device(self, f1: int, data: bytes) -> list[bytes]:
        """B0 00 25 enrol and B0 04 25 delete: only inside a session."""
        what = "enrol" if f1 == frames.B0_WRITE else "delete"
        if not self.in_session:
            self.log.append(("ignored", what))
            return [frames.ACK_PL]
        if self._busy(what):
            return [BUSY]
        if data[:2] != self.dc:
            self.log.append(("denied", what))
            return [DENIED]
        if f1 == frames.B0_DELETE:  # DC DC 01 FF 08 devtype 02 nL nH
            kind, number = KIND_OF_DEVTYPE[data[5]], (data[7] | data[8] << 8) + 1
            self.log.append(("delete", kind, number))
            self._store(self.record_addr(kind, number), bytes(RECORD_SIZE))
        else:  # DC DC 01 FF 08 FF 09 T T T I I I I zL zH
            prefix, id4 = data[7:10].decode("ascii"), data[10:14].decode("ascii")
            zone = (data[14] | data[15] << 8) + 1
            self.log.append(("enrol", prefix, id4, zone))
            rf_class = self.map.rf_class_for_prefix(prefix, "zone")
            if rf_class is not None:
                low13 = int(id4) & 0x1FFF
                record = bytes([low13 & 0xFF, low13 >> 8, 0, 0, 0, rf_class, 0x97, 0x2B, 0x02, 0xEA])
                self._store(self.record_addr("zone", zone), record)
                self._store(self.map.zone("EE_ZONE_TYPE", zone).addr, b"\x07")  # enrol resets both
                self._store(self.map.zone("EE_ZONE_DESCRIPT", zone).addr, b"\x04")
        if self.hang_up > 0:
            self.hang_up -= 1
            self._end_session()
            self._drop_now = True
            return []
        return self._session_done([self.b0_session_ack])
