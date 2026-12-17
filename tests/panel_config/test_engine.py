"""Tests for panel_config.engine against the fake panel (tests/panel_config/fake_panel.py).

Every test talks to a fake panel on 127.0.0.1 with the real settings map. The backoff clock
and dice are injected (no real waiting), and the line-idle and reply timeouts are shrunk.
Each rig checks on the way out that no download session was left open.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest
from conftest import MAP_DIR
from fake_panel import BUSY, HOST, NOISE_BYTE, FakePanel
from panel_config import engine as E
from panel_config import frames as F
from panel_config.engine import PanelConfigEngine
from panel_config.settings_map import SettingsMap, resolve_map

DC = b"\x12\x34"  # an obvious fake
INDEX_FILE = MAP_DIR / "b0_index_pmax_8_63.json"
ZONE = 13
CHIME, ZTYPE, LOCATION = "EE_ZONE_CHIME+12", "EE_ZONE_TYPE+12", "EE_ZONE_DESCRIPT+12"
QUICK_ARM = "EE_FLAGS7_QUICK_ARM"  # BITS, bit 3 of 0x011B, no B0 index
ENROLLED_RECORD = bytes.fromhex("b9f8bf00012d1300" "1401")  # zone 13 as the real panel had it: 104-6329, joined


@pytest.fixture(scope="module")
def smap() -> SettingsMap:
    found = SettingsMap.for_panel(MAP_DIR, 8, 63)
    assert found is not None
    return found


@pytest.fixture(scope="module")
def index_map() -> dict[str, dict[str, Any]]:
    return json.loads(INDEX_FILE.read_text())


# Waits for replies that never come are kept short in the tests that drop replies. Everywhere
# else the real timeouts stay, so a slow machine cannot turn a late reply into a retry.
SHORT = dict(login_timeout=0.5, reply_timeout=0.5, b0_timeout=0.5)


class Settled:
    """An engine whose every call is followed by ``panel.settle()``.

    The engine is done when its link is closed; the fake panel handles the last frame (the
    logout) a moment later. Tests look at the panel's log right after a call, so they wait.
    """

    def __init__(self, engine: PanelConfigEngine, panel: FakePanel) -> None:
        self._engine, self._panel = engine, panel

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._engine, name)
        if not inspect.iscoroutinefunction(found):
            return found

        async def call(*args: Any, **kwargs: Any) -> Any:
            try:
                return await found(*args, **kwargs)
            finally:
                await self._panel.settle()

        return call


class Rig:
    """A fake panel plus what the engine was made to wait for and guard."""

    def __init__(self, panel: FakePanel) -> None:
        self.panel = panel
        self.sleeps: list[float] = []
        self.ranges: list[tuple[float, float]] = []
        self.guard_entries = 0
        self.guard_depth = 0
        self.guard_peak = 0
        self.slept_inside_guard = False

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.slept_inside_guard = self.slept_inside_guard or self.guard_depth > 0
        await asyncio.sleep(0)

    def uniform(self, low: float, high: float) -> float:
        self.ranges.append((low, high))
        return low

    @contextlib.asynccontextmanager
    async def guard(self) -> AsyncIterator[None]:
        self.guard_entries += 1
        self.guard_depth += 1
        self.guard_peak = max(self.guard_peak, self.guard_depth)
        try:
            yield
        finally:
            self.guard_depth -= 1

    def engine(self, *, settled: bool = True, **options: Any) -> Any:
        settings: dict[str, Any] = dict(
            map_dir=MAP_DIR,
            download_code=DC,
            session_guard=self.guard,
            sleep=self.sleep,
            uniform=self.uniform,
            idle_quiet=0.02,
            b0_quiet=0.01,
        )
        settings.update(options)
        engine = PanelConfigEngine(HOST, self.panel.port, **settings)
        return Settled(engine, self.panel) if settled else engine


@contextlib.asynccontextmanager
async def rig(smap: SettingsMap, index_map: dict[str, Any] | None, **panel_options: Any) -> AsyncIterator[Rig]:
    async with FakePanel(smap, index_map, **panel_options) as panel:
        made = Rig(panel)
        yield made
        await panel.settle()
        assert panel.clients == 0, "a link was left open"
        assert not panel.in_session, "a download session was left open"
        assert made.guard_depth == 0
        assert not made.slept_inside_guard, "a backoff wait happened inside the session guard"


def sessions_are_whole(panel: FakePanel) -> bool:
    """Every login is followed by its logout before the next login."""
    is_open = False
    for name in panel.names():
        if name == "login":
            if is_open:
                return False
            is_open = True
        elif name == "logout":
            is_open = False
    return not is_open


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def capture_logger(name: str) -> tuple[logging.Logger, Capture]:
    logger = logging.getLogger(f"test.panel_config.{name}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = Capture()
    logger.handlers[:] = [handler]
    return logger, handler


# ------------------------------------------------------------------------- identify


async def test_identify_logs_in_once_and_caches(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        assert engine.panel is None and engine.settings_map is None
        assert await engine.identify() == (8, 63)
        assert await engine.identify() == (8, 63)
        assert r.panel.names() == ["login", "logout"]
        assert engine.panel == (8, 63)
        assert engine.settings_map is smap  # for_panel caches per file
        assert engine.stats["sessions"] == 1 and engine.stats["retries"] == 0


async def test_identify_unknown_panel(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.info = F.build(F.T_INFO, bytes([0xFD, 0x0A, 0, 0, 0x3F, 0x09, 1, 0, 0, 0]))
        engine = r.engine()
        with pytest.raises(E.UnknownPanel):
            await engine.identify()
        with pytest.raises(E.UnknownPanel):
            await engine.get(CHIME)  # key based methods identify first
        assert "read" not in r.panel.names()


async def test_a_known_panel_needs_no_login(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.armed = True  # every login would be refused
        r.panel.poke(smap[CHIME].addr, 1)
        engine = r.engine(panel=(8, 63))
        assert await engine.identify() == (8, 63)
        assert (await engine.set(CHIME, 0))["verified"] is True  # the B0 path works all the same
        assert "login" not in r.panel.names() and r.panel.peek(smap[CHIME].addr) == b"\x00"
        with pytest.raises(E.PanelDenied):
            await engine.set(QUICK_ARM, 1)  # this one needs a session
        with pytest.raises(E.UnknownPanel):
            await r.engine(panel=(9, 99)).get(CHIME)



async def test_a_broken_chain_of_maps_is_an_unknown_panel(smap, index_map, tmp_path) -> None:
    (tmp_path / "pmax_8_63.json").write_text(json.dumps({"extends": "base_404", "panel_type": 8, "revision": 63}))
    async with rig(smap, index_map) as r:
        with pytest.raises(E.UnknownPanel):
            await r.engine(map_dir=tmp_path, panel=(8, 63)).get(CHIME)

async def test_key_methods_identify_lazily(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.poke(smap[CHIME].addr, 2)
        assert await r.engine().get(CHIME) == 2
        assert r.panel.names() == ["login", "logout", "table_read"]


# ------------------------------------------------------------------------- raw read


async def test_read_is_one_session_with_one_command(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.poke(0x900, bytes(range(1, 9)))
        engine = r.engine()
        await engine.identify()
        assert await engine.read(0x900, 8) == bytes(range(1, 9))
        assert r.panel.log[2:] == [("login",), ("read", 0x900, 8), ("logout",)]
        assert r.guard_entries == 2  # identify and the read: one guard entry per session


async def test_read_splits_above_0xb0_into_one_session_per_chunk(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        start, count = 0xB872, 400  # the zone device records, 640 bytes of them
        pattern = bytes((7 * i + 1) & 0xFF for i in range(count))
        r.panel.poke(start, pattern)
        engine = r.engine()
        await engine.identify()
        assert await engine.read(start, count) == pattern
        assert r.panel.read_log == [(start, 0xB0), (start + 0xB0, 0xB0), (start + 0x160, 400 - 0x160)]
        assert r.panel.count("login") == 1 + 3
        assert sessions_are_whole(r.panel)


async def test_read_ignores_3f_frames_for_other_addresses(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.noise = True  # a foreign 3F for 0x0100 is sent in front of every reply
        r.panel.poke(0x900, b"\x05\x06")
        engine = r.engine()
        data = await engine.read(0x900, 2)
        assert data == b"\x05\x06" and NOISE_BYTE not in data
        assert engine.stats["retries"] == 0


async def test_read_refuses_sensitive_ranges(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        for addr, count in ((0x20E, 2), (0x20C, 4), (0x0A98, 2), (0x200, 0x20)):
            with pytest.raises(E.SensitiveRead):
                await engine.read(addr, count)
        assert r.panel.read_log == []
        with pytest.raises(ValueError):
            await engine.read(0x900, 0)


# ------------------------------------------------------------------------- raw write


async def test_write_is_acked_in_session_and_read_back(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        addr = smap[ZTYPE].addr
        engine = r.engine()
        await engine.identify()
        assert await engine.write(addr, b"\x05") is None
        assert r.panel.peek(addr) == b"\x05"
        assert r.panel.log[2:] == [
            ("login",), ("write", addr, b"\x05"), ("logout",),
            ("login",), ("read", addr, 1), ("logout",),
        ]  # fmt: skip


async def test_write_refuses_sensitive_and_unmapped(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        with pytest.raises(E.SensitiveWrite):
            await engine.write(0x20E, b"\x00\x00")
        with pytest.raises(E.SensitiveWrite):
            await engine.write(0x0A96, b"\x00" * 4)  # runs into the user codes
        unmapped = next(a for a in range(0x100, 0x400) if not smap.by_addr(a))
        with pytest.raises(E.UnmappedWrite):
            await engine.write(unmapped, b"\x01")
        with pytest.raises(ValueError):
            await engine.write(0x900, b"")
        assert "write" not in r.panel.names() and r.panel.peek(0x20E, 2) == DC
        await engine.write(unmapped, b"\x01", allow_unmapped=True)
        assert r.panel.peek(unmapped) == b"\x01"


async def test_write_verify_failure(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        addr = smap[ZTYPE].addr
        r.panel.stuck.add(addr)  # ACKed but not stored
        with pytest.raises(E.VerifyFailed):
            await r.engine().write(addr, b"\x05")
        assert r.panel.count("write") == 1


async def test_write_outside_a_session_is_a_failed_attempt(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        addr = smap[ZTYPE].addr
        engine = r.engine()
        await engine.identify()
        r.panel.end_session_after_login = 1  # another master steals the line: 0D 02 43 BA 0A
        await engine.write(addr, b"\x05")
        assert ("ignored", "write", addr, b"\x05") in r.panel.log
        assert r.panel.count("write") == 1 and r.panel.peek(addr) == b"\x05"
        assert r.sleeps == [3.0] and r.ranges == [(3.0, 8.0)]
        assert "not in a session" in engine.stats["last_error"]


# ------------------------------------------------------------------------- retries


async def test_dropped_login_replies_are_retried_with_backoff(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine(**SHORT)
        await engine.identify()
        r.panel.poke(0x900, b"\x09")
        r.panel.drop_login_replies = 2
        assert await engine.read(0x900, 1) == b"\x09"
        assert r.sleeps == [3.0, 3.0] and r.ranges == [(3.0, 8.0)] * 2
        assert engine.stats["retries"] == 2 and engine.stats["sessions"] == 4
        assert r.panel.count("login") == 4 and r.panel.count("logout") == 4  # a logout after every attempt
        assert r.guard_entries == 4
        assert "no 3C" in engine.stats["last_error"]


async def test_four_failed_attempts_raise_panel_busy(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine(**SHORT)
        await engine.identify()
        r.panel.drop_login_replies = 99
        with pytest.raises(E.PanelBusy):
            await engine.read(0x900, 1)
        assert r.panel.count("login") == 1 + 4 and len(r.sleeps) == 3
        assert r.panel.count("logout") == 1 + 4


async def test_a_stolen_session_is_retried(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        await engine.identify()
        r.panel.poke(0x900, b"\x09")
        r.panel.end_session_after_login = 2
        assert await engine.read(0x900, 1) == b"\x09"
        assert r.panel.count("ignored") == 2 and r.panel.count("read") == 1
        assert len(r.sleeps) == 2


async def test_busy_replies_are_retried(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        await engine.identify()
        r.panel.poke(0x900, b"\x09")
        r.panel.busy_replies = 1
        assert await engine.read(0x900, 1) == b"\x09"
        assert r.panel.count("busy") == 1 and len(r.sleeps) == 1
        assert "busy" in engine.stats["last_error"]


async def test_noise_around_every_reply_changes_nothing(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.noise = True
        r.panel.poke(smap[CHIME].addr, 1)
        r.panel.poke(smap[QUICK_ARM].addr, 0xF0)
        engine = r.engine()
        assert await engine.get(CHIME) == 1
        assert (await engine.set(QUICK_ARM, 1))["new"] == 1
        assert (await engine.set(CHIME, 0))["new"] == 0
        assert (await engine.table_read(0x31, 0, 15)).values == bytes(16)
        assert await engine.index_read(0x58) == (4, b"\x00")
        assert r.panel.peek(smap[QUICK_ARM].addr) == b"\xf8"
        assert engine.stats["retries"] == 0 and r.sleeps == []


async def test_armed_panel_denies_at_once(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.armed = True
        engine = r.engine()
        with pytest.raises(E.PanelDenied):
            await engine.identify()
        assert r.panel.names() == ["login", "denied", "logout"]  # one login, logged out, no retry
        assert r.sleeps == [] and engine.stats["retries"] == 0


async def test_a_refused_connection_is_reported_as_such(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        await engine.identify()
        port = r.panel.port
    dead = PanelConfigEngine(HOST, port, map_dir=MAP_DIR, sleep=r.sleep, uniform=r.uniform, connect_timeout=0.5)
    with pytest.raises(ConnectionError):
        await dead.identify()
    assert len(r.sleeps) == 3


# ------------------------------------------------------------------------- download code


async def test_download_code_is_read_once_from_0x20e(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine(download_code=None)
        await engine.identify()
        r.panel.poke(smap[CHIME].addr, 1)
        await engine.set(CHIME, 0)
        await engine.set(CHIME, 2)
        assert r.panel.read_log == []  # no raw read: the code comes from index 0x0F without a session
        assert r.panel.log.count(("index_read", 0x0F)) == 1  # once
        assert r.panel.count("table_write") == 2 and r.panel.peek(smap[CHIME].addr) == b"\x02"


async def test_download_code_from_the_caller(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine(download_code=None)
        for bad in (b"", b"\x12", b"\x12\x34\x56", "1234", None):
            with pytest.raises(ValueError) as caught:
                engine.set_download_code(bad)  # type: ignore[arg-type]
            assert "12" not in str(caught.value)
        engine.set_download_code(bytearray(DC))
        r.panel.poke(smap[CHIME].addr, 1)
        await engine.set(CHIME, 0)
        assert r.panel.read_log == []


async def test_wrong_download_code_is_denied_without_retry(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine(download_code=b"\xaa\xbb")
        r.panel.poke(smap[CHIME].addr, 1)
        with pytest.raises(E.PanelDenied):
            await engine.set(CHIME, 0)
        with pytest.raises(E.PanelDenied):
            await engine.enrol_device("104-6329", ZONE)
        with pytest.raises(E.PanelDenied):
            await engine.index_write(0x12D, b"\x02")
        assert r.sleeps == [] and r.panel.peek(smap[CHIME].addr) == b"\x01"
        assert not any(r.panel.peek(r.panel.record_addr("zone", ZONE), 10))


# ------------------------------------------------------------------------- B0 primitives


async def test_index_read_and_write_need_no_session(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        volume = smap["EE_CONFIRM_BEEPS_VOL_LEVEL"].addr
        r.panel.poke(volume, 1)
        engine = r.engine()
        assert await engine.index_read(0x12D) == (4, b"\x01")
        assert await engine.b0_read_index(0x12D) == (4, b"\x01")
        assert await engine.index_write(0x12D, b"\x02") is None
        assert r.panel.peek(volume) == b"\x02"
        assert r.panel.names() == ["index_read", "index_read", "index_write", "index_read"]
        assert engine.stats["sessions"] == 0 and engine.stats["b0_requests"] == 4
        assert r.guard_entries == 4


async def test_table_read_and_write_need_no_session(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        types = smap["EE_ZONE_TYPE+0"].addr
        r.panel.poke(types, bytes(range(1, 65)))
        engine = r.engine()
        reply = await engine.table_read(0x31, 0, 15)
        assert reply == (0x31, 64, 8, 4, 0, 16, bytes(range(1, 17)))
        assert (await engine.table_read(0x31, 60, 63)).values == bytes(range(61, 65))
        assert (await engine.table_read(0x31, 60, 70)).values == bytes(range(61, 65))  # cut off at the end
        assert await engine.index_read(0x31) == (4, bytes(range(1, 65)))  # an array index answers whole
        assert await engine.table_write(0x33, 12, b"\x02") is None
        assert r.panel.peek(smap[CHIME].addr) == b"\x02"
        assert r.panel.log[-2:] == [("table_write", 0x33, 12, b"\x02"), ("table_read", 0x33, 12, 12)]
        assert "login" not in r.panel.names()


async def test_b0_busy_and_lost_replies_are_retried(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.poke(smap["EE_EXIT_DELAY"].addr, 30)
        engine = r.engine(**SHORT)
        r.panel.busy_replies = 2
        assert await engine.index_read(0x58) == (4, b"\x1e")
        assert r.sleeps == [2.0, 2.0] and r.ranges == [(2.0, 5.0)] * 2
        r.panel.drop_b0_replies = 1
        assert (await engine.table_read(0x33, 12, 12)).values == b"\x00"
        assert len(r.sleeps) == 3 and r.guard_entries == 3 + 2
        r.panel.drop_b0_replies = 99
        with pytest.raises(E.PanelBusy):
            await engine.index_read(0x58)
        assert r.panel.log[-4:] == [("dropped", "b0", 0x35)] * 4


async def test_b0_write_is_sent_again_when_the_ack_is_lost(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine(**SHORT)
        r.panel.drop_b0_replies = 1
        await engine.table_write(0x33, 12, b"\x01")
        assert r.panel.peek(smap[CHIME].addr) == b"\x01" and r.panel.count("table_write") == 1
        assert len(r.sleeps) == 1


async def test_b0_write_verify_failure(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.stuck.add(smap[CHIME].addr)
        engine = r.engine()
        with pytest.raises(E.VerifyFailed):
            await engine.table_write(0x33, 12, b"\x01")
        assert r.panel.count("table_write") == 4  # sent again each time the read-back differed
        r.panel.stuck.add(smap["EE_CONFIRM_BEEPS_VOL_LEVEL"].addr)
        with pytest.raises(E.VerifyFailed):
            await engine.index_write(0x12D, b"\x03")


async def test_b0_reply_must_match_table_and_range(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.noise = True  # sends the whole table and another table first, all 0xEE
        r.panel.poke(smap[CHIME].addr, 2)
        engine = r.engine()
        assert (await engine.table_read(0x33, 12, 12)).values == b"\x02"
        whole = await engine.table_read(0x33, 0, 63)
        assert whole.count == 64 and whole.values[12] == 2 and NOISE_BYTE not in whole.values


async def test_code_indexes_are_refused_outright(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        for index in (0x08, 0x0F, 0x54, 0x55, 0x56, 0xAA):
            with pytest.raises(E.SensitiveRead):
                await engine.index_read(index)
            with pytest.raises(E.SensitiveRead):
                await engine.table_read(index, 0, 0)
            with pytest.raises(E.SensitiveWrite):
                await engine.index_write(index, b"\x00\x00")
            with pytest.raises(E.SensitiveWrite):
                await engine.table_write(index, 0, b"\x00\x00")
        assert r.panel.log == []


# ------------------------------------------------------------------------- get / set


async def test_get_refuses_codes(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        for key in ("PP_DOWNLOAD_CODE", "PP_USER_CODE_1"):
            with pytest.raises(E.SensitiveRead):
                await engine.get(key)
        with pytest.raises(E.SensitiveRead):
            await engine.get_many([CHIME, "PP_USER_CODE_1"])
        with pytest.raises(E.UnknownSetting):
            await engine.get("EE_NO_SUCH_KEY")
        assert r.panel.read_log == [] and r.panel.count("table_read") == 0
        assert await engine.get("PP_DOWNLOAD_CODE", allow_sensitive=True) == DC.hex()


async def test_get_many_batches_and_never_reads_a_sensitive_byte(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        low, high = 0x100, 0x240  # holds six sensitive ranges, the download code among them
        for addr in range(low, high):
            r.panel.poke(addr, 0x5A if smap.is_sensitive(addr) else (addr * 7 + 3) & 0xFF)
        wanted = [s for s in smap.settings if low <= s.addr and s.end <= high and not s.sensitive and smap.get(s.key) is s]
        wanted = [s for s in wanted if not smap.is_sensitive(s.addr, s.nbytes)]
        assert len(wanted) > 100
        engine = r.engine(use_b0=False)
        values = await engine.get_many([s.key for s in wanted])
        assert list(values) == [s.key for s in wanted]
        for setting in wanted:
            assert values[setting.key] == smap.decode(setting, r.panel.peek(setting.addr, setting.nbytes))

        reads = r.panel.read_log
        assert 1 < len(reads) < 20, reads  # batched: far fewer reads than settings
        for addr, count in reads:
            assert count <= 0xB0
            assert not smap.is_sensitive(addr, count), f"read 0x{addr:04X}+{count} touches a code"
        for (addr, count), (after, _) in zip(reads, reads[1:]):
            gap = after - (addr + count)
            assert gap > 0
            # two reads stay apart for one of three reasons only
            assert gap > E.MAX_GAP or smap.is_sensitive(addr + count, gap) or after + 1 - addr > 0xB0


async def test_get_many_groups_table_settings_into_one_range_read(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.poke(smap["EE_ZONE_TYPE+0"].addr, bytes(range(64)))
        r.panel.poke(smap["EE_EXIT_DELAY"].addr, 60)
        r.panel.poke(smap[QUICK_ARM].addr, 0x08)
        engine = r.engine()
        await engine.identify()
        keys = ["EE_ZONE_TYPE+20", "EE_ZONE_TYPE+3", "EE_ZONE_TYPE+9", "EE_EXIT_DELAY", QUICK_ARM, CHIME]
        assert await engine.get_many(keys) == {
            "EE_ZONE_TYPE+20": 20, "EE_ZONE_TYPE+3": 3, "EE_ZONE_TYPE+9": 9, "EE_EXIT_DELAY": 60, QUICK_ARM: 1, CHIME: 0,
        }  # fmt: skip
        assert r.panel.log[2:] == [
            ("table_read", 0x31, 3, 20), ("table_read", 0x33, 12, 12), ("index_read", 0x58),
            ("login",), ("read", smap[QUICK_ARM].addr, 1), ("logout",),
        ]  # fmt: skip
        assert await engine.read_settings([smap["EE_ZONE_TYPE+3"], "EE_EXIT_DELAY"]) == {
            "EE_ZONE_TYPE+3": 3, "EE_EXIT_DELAY": 60,
        }  # fmt: skip
        assert await engine.read_keys(["EE_EXIT_DELAY"]) == {"EE_EXIT_DELAY": 60}


async def test_b0_read_falls_back_to_a_session(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.poke(smap[CHIME].addr, 2)
        engine = r.engine(**SHORT)
        await engine.identify()
        r.panel.drop_b0_replies = 4
        assert await engine.get(CHIME) == 2
        assert r.panel.log[-3:] == [("login",), ("read", smap[CHIME].addr, 1), ("logout",)]


async def test_set_zone_chime_performs_no_login(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.poke(smap[CHIME].addr, 1)
        engine = r.engine()
        await engine.identify()
        mark = len(r.panel.log)
        result = await engine.set(CHIME, "chime OFF")
        assert result == {
            "key": CHIME, "old": 1, "new": 0, "old_label": "melody-chime", "new_label": "chime OFF",
            "changed": True, "verified": True, "path": "b0",
        }  # fmt: skip
        assert r.panel.log[mark:] == [
            ("table_read", 0x33, 12, 12), ("table_write", 0x33, 12, b"\x00"), ("table_read", 0x33, 12, 12),
        ]  # fmt: skip
        assert "login" not in r.panel.names()[mark:] and r.panel.read_log == []
        assert r.panel.peek(smap[CHIME].addr) == b"\x00"

        mark = len(r.panel.log)
        assert (await engine.set("EE_EXIT_DELAY", 60))["new_label"] == "60 seconds"
        assert r.panel.log[mark:] == [("index_read", 0x58), ("index_write", 0x58, b"\x3c"), ("index_read", 0x58)]

        mark = len(r.panel.log)
        same = await engine.set(CHIME, 0)  # nothing to change: nothing is written
        assert same["changed"] is False and same["verified"] is True
        assert r.panel.log[mark:] == [("table_read", 0x33, 12, 12)]


async def test_set_bits_is_read_modify_write_in_sessions(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        setting = smap[QUICK_ARM]
        assert (setting.type, setting.bitoff, setting.bits) == ("BITS", 3, 1)
        r.panel.poke(setting.addr, 0b1010_0101)
        engine = r.engine()
        await engine.identify()
        result = await engine.set(QUICK_ARM, "ON")
        assert (result["old"], result["new"], result["verified"], result["path"]) == (0, 1, True, "session")
        assert r.panel.peek(setting.addr) == bytes([0b1010_1101])  # only bit 3 changed
        assert r.panel.log[2:] == [
            ("login",), ("read", setting.addr, 1), ("logout",),
            ("login",), ("write", setting.addr, bytes([0b1010_1101])), ("logout",),
            ("login",), ("read", setting.addr, 1), ("logout",),
        ]  # fmt: skip


async def test_set_refuses_codes_and_bad_values(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        await engine.identify()
        with pytest.raises(E.SensitiveWrite):
            await engine.set("PP_USER_CODE_1", "1111")
        with pytest.raises(E.UnknownSetting):
            await engine.set("EE_NO_SUCH_KEY", 1)
        with pytest.raises(ValueError):
            await engine.set(CHIME, 9)  # not one of the options
        with pytest.raises(ValueError):
            await engine.set(CHIME, "no such label")
        for base in ("EE_ZONE_ENROLLED", "EE_ZONE_SUBTYPE"):
            with pytest.raises(ValueError, match="device record"):
                await engine.set(smap.zone_key(base, ZONE), 1)
        with pytest.raises((ValueError, NotImplementedError)):
            await engine.set(smap.zone_key("EE_ZONE_RFID", ZONE), 1)
        assert "write" not in r.panel.names() and "table_write" not in r.panel.names()

        result = await engine.set("PP_USER_CODE_1", "4321", allow_sensitive=True)
        assert r.panel.peek(smap["PP_USER_CODE_1"].addr, 2) == bytes.fromhex("4321")
        assert result["verified"] is True
        assert result["old"] is None and result["new"] is None and result["new_label"] is None  # never handed back


async def test_set_verify_failure(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.stuck.update((smap[QUICK_ARM].addr, smap[CHIME].addr))
        engine = r.engine()
        with pytest.raises(E.VerifyFailed):
            await engine.set(QUICK_ARM, 1)
        with pytest.raises(E.VerifyFailed):
            await engine.set(CHIME, 1)



def copy_map(tmp_path) -> None:
    """The type 8 revision 63 map as one full file (the shipped one extends a base)."""
    (tmp_path / "pmax_8_63.json").write_text(json.dumps(resolve_map(MAP_DIR / "pmax_8_63.json")))


async def test_without_an_index_map_everything_goes_by_session(smap, tmp_path) -> None:
    copy_map(tmp_path)
    async with rig(smap, None) as r:
        r.panel.poke(smap[CHIME].addr, 1)
        engine = r.engine(map_dir=tmp_path)
        result = await engine.set(CHIME, 0)
        assert result["path"] == "session" and r.panel.peek(smap[CHIME].addr) == b"\x00"
        assert r.panel.count("table_write") == 0 and r.panel.count("write") == 1


async def test_unverified_indexes_are_not_trusted_by_default(smap, index_map, tmp_path) -> None:
    copy_map(tmp_path)
    unverified = {key: {**entry, "verified": False} for key, entry in index_map.items()}
    (tmp_path / "b0_index_pmax_8_63.json").write_text(json.dumps(unverified))
    async with rig(smap, index_map) as r:
        r.panel.poke(smap[CHIME].addr, 1)
        assert (await r.engine(map_dir=tmp_path).set(CHIME, 0))["path"] == "session"
        assert (await r.engine(map_dir=tmp_path, trust_unverified_index=True).set(CHIME, 2))["path"] == "b0"


# ------------------------------------------------------------------------- zones and devices


async def test_zone_snapshot(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.poke(r.panel.record_addr("zone", ZONE), ENROLLED_RECORD)
        r.panel.poke(smap[ZTYPE].addr, 12)
        r.panel.poke(smap[LOCATION].addr, 19)
        r.panel.poke(smap[CHIME].addr, 1)
        engine = r.engine()
        snapshot = await engine.zone_snapshot(ZONE)
        assert snapshot["device"] == {
            "present": True, "enrolled": True, "pre_enrolled": False, "rf_class": 45,
            "class_prefix": "104", "class_name": "Contact Vanish", "enrol_id": "104-6329",
        }  # fmt: skip
        assert snapshot["EE_ZONE_CHIME"] == {
            "value": 1, "label": "melody-chime", "setting_label": "Chime",
            "options": {0: "chime OFF", 1: "melody-chime", 2: "zone name-chime"},
        }  # fmt: skip
        assert snapshot["EE_ZONE_TYPE"]["value"] == 12 and snapshot["EE_ZONE_DESCRIPT"]["label"] == "Living room"
        assert snapshot["EE_ZONE_SUBTYPE"]["value"] == 45

        # only what applies to a class 45 device, by the map's own show_if rules
        subtype_key = next(s.key for s in smap.for_zone(ZONE) if s.base == "EE_ZONE_SUBTYPE")
        lookup = {subtype_key: 45, "EE_PARTITIONIG_SET": 0}.get
        expected = {s.base for s in smap.for_zone(ZONE) if smap.applies(s, lookup)}
        assert set(snapshot) == expected | {"device"}
        assert "EE_DETECTOR_MOTION_ALARM_LED" not in snapshot  # a motion detector setting
        assert "EE_ZONES_ENROLLED_PARTITON+0" not in snapshot  # partitioning is off
        assert sessions_are_whole(r.panel)


async def test_zone_snapshot_of_an_empty_zone(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        snapshot = await r.engine().zone_snapshot(40)
        assert snapshot["device"]["present"] is False and snapshot["device"]["enrol_id"] is None
        assert snapshot["device"]["enrolled"] is False and snapshot["device"]["pre_enrolled"] is False
        with pytest.raises(ValueError):
            await r.engine().zone_snapshot(65)


async def test_enrol_then_restore_the_zone(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        await engine.identify()
        mark = len(r.panel.log)
        result = await engine.enrol_device("104-6329", ZONE, zone_type=12, location="Living room", chime=1)
        record = r.panel.peek(r.panel.record_addr("zone", ZONE), 10)
        assert record == bytes.fromhex("b918000000" "2d972b02ea")
        assert result["pre_enrolled"] is True and result["complete"] is True and result["errors"] == {}
        assert result["enrol_id"] == "104-6329" and result["zone"] == ZONE and result["partitions"] == 1
        assert result["device"]["enrol_id"] == "104-6329" and result["device"]["class_name"] == "Contact Vanish"
        assert "triggered" in result["note"]
        assert result["settings"]["zone_type"]["old"] == 7 and result["settings"]["zone_type"]["new"] == 12
        assert result["settings"]["location"]["old"] == 4 and result["settings"]["location"]["new"] == 19
        assert result["settings"]["chime"]["new"] == 1
        assert r.panel.peek(smap[ZTYPE].addr) == b"\x0c" and r.panel.peek(smap[LOCATION].addr) == b"\x13"
        assert r.panel.peek(smap[CHIME].addr) == b"\x01"
        assert r.panel.peek(r.panel.tables[0x36][ZONE - 1]) == b"\x01"

        names = r.panel.names()[mark:]
        assert names[:9] == ["login", "read", "logout", "login", "enrol", "logout", "login", "read", "logout"]
        assert names.count("enrol") == 1
        assert ("enrol", "104", "6329", ZONE) in r.panel.log and ("table_write", 0x36, 12, b"\x01") in r.panel.log
        assert sessions_are_whole(r.panel)


async def test_enrol_accepts_seven_digits_and_checks_its_arguments(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        for bad in ("104-632", "1046-329", "abc-defg", "104 6329", ""):
            with pytest.raises(ValueError):
                await engine.enrol_device(bad, ZONE)
        with pytest.raises(ValueError):
            await engine.enrol_device("999-0001", ZONE)  # not a zone device type
        with pytest.raises(ValueError):
            await engine.enrol_device("104-6329", 65)
        with pytest.raises(ValueError):
            await engine.enrol_device("104-6329", ZONE, partitions=0)
        with pytest.raises(ValueError):
            await engine.enrol_device("104-6329", ZONE, chime=9)
        assert "enrol" not in r.panel.names() and r.panel.read_log == []
        result = await engine.enrol_device("1046329", ZONE, partitions=0x03)
        assert result["enrol_id"] == "104-6329" and result["partitions"] == 3 and result["settings"] == {}
        assert r.panel.peek(r.panel.tables[0x36][ZONE - 1]) == b"\x03"


async def test_enrol_refuses_an_occupied_zone(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.poke(r.panel.record_addr("zone", ZONE), ENROLLED_RECORD)
        with pytest.raises(E.ZoneOccupied):
            await r.engine().enrol_device("104-0001", ZONE)
        assert "enrol" not in r.panel.names()
        assert r.panel.peek(r.panel.record_addr("zone", ZONE), 10) == ENROLLED_RECORD


async def test_an_ignored_enrol_is_sent_again(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        await engine.identify()
        r.panel.end_session_after_login = 1  # the enrol lands outside the session: 43 BA, ignored
        await engine.enrol("104", "6329", ZONE)
        assert r.panel.log.count(("ignored", "enrol")) == 1 and r.panel.count("enrol") == 1
        assert r.panel.peek(r.panel.record_addr("zone", ZONE), 2) == bytes.fromhex("b918")
        assert len(r.sleeps) == 1


async def test_enrol_is_judged_by_the_record_not_by_the_ack_form(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.b0_session_ack = F.ACK_PL  # what the first live logs showed for commands that worked
        engine = r.engine()
        result = await engine.enrol_device("104-6329", ZONE, zone_type=12)
        assert result["complete"] is True and r.panel.count("enrol") == 1  # sent exactly once
        removed = await engine.remove_device("zone", ZONE)
        assert removed["removed"]["enrol_id"] == "104-6329" and r.panel.count("delete") == 1
        assert r.sleeps == []


async def test_enrol_is_not_sent_twice_when_the_link_drops_after_it(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        await engine.identify()
        r.panel.hang_up = 1  # the enrol is carried out, then the connection is gone: no ACK
        result = await engine.enrol_device("104-6329", ZONE)
        assert result["complete"] is True and r.panel.count("enrol") == 1
        assert len(r.sleeps) == 1 and "link" in engine.stats["last_error"]

        r.panel.hang_up = 1
        await engine.delete_device("zone", ZONE)
        assert r.panel.count("delete") == 1 and not any(r.panel.peek(r.panel.record_addr("zone", ZONE), 10))


async def test_enrol_without_effect(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.stuck.update(range(r.panel.record_addr("zone", ZONE), r.panel.record_addr("zone", ZONE) + 10))
        with pytest.raises(E.VerifyFailed):  # ACKed in the session, yet the record stays empty
            await r.engine().enrol_device("104-6329", ZONE)
        assert r.panel.count("enrol") == 4
        r.panel.b0_session_ack = F.ACK_PL
        with pytest.raises(E.PanelBusy):  # with that ACK it looks like being ignored every time
            await r.engine().enrol("104", "6329", ZONE)


async def test_enrol_reports_what_was_done_when_a_later_step_fails(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.stuck.add(smap[LOCATION].addr)
        result = await r.engine().enrol_device("104-6329", ZONE, zone_type=12, location=19, chime=1)
        assert result["complete"] is False and list(result["errors"]) == ["location"]
        assert result["errors"]["location"].startswith("VerifyFailed")
        assert result["pre_enrolled"] is True and result["partitions"] == 1
        assert set(result["settings"]) == {"zone_type", "chime"}  # the others still went through
        assert r.panel.peek(smap[ZTYPE].addr) == b"\x0c" and r.panel.peek(smap[CHIME].addr) == b"\x01"


async def test_remove_returns_what_was_removed(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        addr = r.panel.record_addr("zone", ZONE)
        r.panel.poke(addr, ENROLLED_RECORD)
        r.panel.poke(smap[ZTYPE].addr, 12)
        r.panel.poke(smap[LOCATION].addr, 19)
        r.panel.poke(smap[CHIME].addr, 1)
        r.panel.poke(r.panel.tables[0x36][ZONE - 1], 0x05)
        engine = r.engine()
        result = await engine.remove_device("Zone", ZONE)
        assert result == {
            "kind": "zone", "number": ZONE, "verified": True,
            "removed": {
                "present": True, "enrolled": True, "pre_enrolled": False, "rf_class": 45,
                "class_prefix": "104", "class_name": "Contact Vanish", "enrol_id": "104-6329",
                "zone_type": 12, "zone_type_label": smap[ZTYPE].options[12],
                "location": 19, "location_label": "Living room",
                "chime": 1, "chime_label": "melody-chime", "partitions": 5,
            },
        }  # fmt: skip
        assert r.panel.peek(addr, 10) == bytes(10)
        assert ("delete", "zone", ZONE) in r.panel.log and r.panel.names()[-3:] == ["login", "read", "logout"]

        # the description is enough to put the device back
        removed = result["removed"]
        again = await engine.enrol_device(
            removed["enrol_id"], ZONE, partitions=removed["partitions"],
            zone_type=removed["zone_type"], location=removed["location"], chime=removed["chime"],
        )  # fmt: skip
        assert again["complete"] is True
        assert r.panel.peek(smap[ZTYPE].addr) == b"\x0c" and r.panel.peek(smap[LOCATION].addr) == b"\x13"


@pytest.mark.parametrize(("kind", "number"), [("keyfob", 3), ("keypad", 2), ("siren", 1), ("pendant", 4)])
async def test_remove_other_device_kinds(smap, index_map, kind: str, number: int) -> None:
    async with rig(smap, index_map) as r:
        addr = r.panel.record_addr(kind, number)
        class_byte = next(c for c, info in smap.rf_classes_by_kind[kind].items() if info.get("prefix") not in (None, "000"))
        r.panel.poke(addr, bytes([0x39, 0x05, 0, 0, 0, class_byte, 0, 0, 0, 1]))
        result = await r.engine().remove_device(kind, number)
        expected_prefix = smap.rf_classes_by_kind[kind][class_byte]["prefix"]
        assert result["removed"]["enrol_id"] == f"{expected_prefix}-1337"
        assert result["removed"]["rf_class"] == class_byte and "zone_type" not in result["removed"]
        assert r.panel.peek(addr, 10) == bytes(10) and ("delete", kind, number) in r.panel.log


async def test_remove_of_an_empty_slot_sends_nothing(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        result = await engine.remove_device("zone", 40)
        assert result["removed"] is None and "already empty" in result["note"]
        assert "delete" not in r.panel.names()
        with pytest.raises(ValueError):
            await engine.remove_device("repeater", 1)
        with pytest.raises(ValueError):
            await engine.remove_device("zone", 65)


async def test_a_delete_without_effect(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        addr = r.panel.record_addr("zone", ZONE)
        r.panel.poke(addr, ENROLLED_RECORD)
        r.panel.stuck.update(range(addr, addr + 10))
        with pytest.raises(E.VerifyFailed):
            await r.engine().delete_device("zone", ZONE)
        assert r.panel.count("delete") == 4


async def test_set_partitions_primitive(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine()
        await engine.set_partitions("zone", ZONE, 0x06)
        assert r.panel.peek(r.panel.tables[0x36][ZONE - 1]) == b"\x06"
        await engine.set_partitions("keyfob", 2, 0x01)
        assert r.panel.peek(r.panel.tables[0x37][1]) == b"\x01"
        with pytest.raises(ValueError):
            await engine.set_partitions("pendant", 1, 0x01)


# ------------------------------------------------------------------------- dump


async def test_dump_leaves_the_codes_out(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        for start, end in smap.sensitive_ranges():
            r.panel.poke(start, b"\x5a" * (end - start))
        r.panel.poke(0x20E, DC)
        r.panel.poke(smap[CHIME].addr, 2)
        r.panel.poke(smap[QUICK_ARM].addr, 0x08)
        ticks: list[tuple[int, int, str]] = []
        engine = r.engine(progress=lambda done, total, what: ticks.append((done, total, what)))
        dump = await engine.dump()

        shown = [s for s in smap.settings if s.show and smap.get(s.key) is s]
        secret = {s.key for s in shown if s.sensitive or smap.is_sensitive(s.addr, s.nbytes)}
        assert secret and set(dump) == {s.key for s in shown} - secret
        assert dump[CHIME] == 2 and dump[QUICK_ARM] == 1 and dump["EE_EXIT_DELAY"] == 0
        assert "PP_DOWNLOAD_CODE" not in dump and "PP_USER_CODE_1" not in dump
        assert "5a" not in json.dumps(dump)
        for addr, count in r.panel.read_log:
            assert count <= 0xB0 and not smap.is_sensitive(addr, count)
        assert len(r.panel.read_log) < 100  # batches, not one session per setting
        assert ticks and ticks[-1][0] == ticks[-1][1] == len(r.panel.read_log)
        assert r.panel.count("table_read") == 4 and sessions_are_whole(r.panel)


async def test_dump_with_codes_only_when_asked(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.poke(smap["PP_USER_CODE_1"].addr, bytes.fromhex("9876"))
        dump = await r.engine().dump(include_sensitive=True)
        assert dump["PP_DOWNLOAD_CODE"] == DC.hex() and dump["PP_USER_CODE_1"] == "9876"


# ------------------------------------------------------------------------- redaction


async def test_the_download_code_never_reaches_the_log(smap, index_map) -> None:
    logger, seen = capture_logger("redaction")
    async with rig(smap, index_map) as r:
        r.panel.poke(smap[CHIME].addr, 1)
        engine = r.engine(download_code=None, logger=logger)  # the engine reads the code from 0x20E itself
        result = await engine.enrol_device("104-6329", ZONE, zone_type=12, location=19, chime=0)
        removed = await engine.remove_device("zone", ZONE)
        await engine.index_write(0x12D, b"\x02")
        await engine.set(QUICK_ARM, 1)
        with pytest.raises(E.SensitiveRead):
            await engine.get("PP_DOWNLOAD_CODE")

    text = "\n".join(seen.lines)
    # the frames that carry the code were logged, with the code masked
    assert "TX 0d b0 00 25 10 ** ** 01 ff 08 ff 09 31 30 34 36 33 32 39 0c 00 43 ** 0a" in text
    assert "TX 0d b0 04 25 09 ** ** 01 ff 08 03 02 0c 00 43 ** 0a" in text
    assert "TX 0d b0 00 42 0c ** ** 01 ff 08 0c 05 36 00 0c 00 01 43 ** 0a" in text
    assert "TX 0d b0 00 35 0a ** ** 01 ff 08 ff 03 2d 01 02 43 ** 0a" in text
    assert any("b0 03 35" in line and " 0f 00 " in line and "**" in line for line in text.splitlines())  # the read of index 0x0F, masked
    assert "RX 0d 3c fd 0a 00 00 3f 08 01 00 00 00 73 0a" in text  # other frames are readable
    for line in seen.lines:
        assert "12 34" not in line and "1234" not in line and "\\x124" not in line, line
    for value in (result, removed, engine.stats):
        assert "1234" not in json.dumps(value) and "\\x124" not in repr(value)


async def test_eeprom_data_is_masked_until_the_map_is_known(smap, index_map) -> None:
    logger, seen = capture_logger("unknown-map")
    async with rig(smap, index_map) as r:
        engine = r.engine(logger=logger)
        assert await engine.read(0x20E, 2, allow_sensitive=True) == DC  # no identify, no map, no ranges
    assert "RX 0d 3f 0e 02 02 ** ** ** 0a" in "\n".join(seen.lines)
    assert all("12 34" not in line for line in seen.lines)


# ------------------------------------------------------------------------- lock and guard


async def test_queued_operations_run_one_after_the_other(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.poke(0x900, bytes(range(8)))
        r.panel.poke(smap[CHIME].addr, 1)
        engine = r.engine(settled=False)
        await engine.identify()
        await r.panel.settle()
        mark = len(r.panel.log)
        results = await asyncio.gather(
            engine.set(QUICK_ARM, 1),  # three sessions
            engine.read(0x900, 8),
            engine.set(CHIME, 0),
            engine.zone_snapshot(ZONE),
        )
        await r.panel.settle()
        assert results[0]["new"] == 1 and results[1] == bytes(range(8)) and results[2]["new"] == 0
        assert r.guard_peak == 1  # never two attempts at once
        assert sessions_are_whole(r.panel)
        addr = smap[QUICK_ARM].addr
        assert r.panel.log[mark : mark + 12] == [
            ("login",), ("read", addr, 1), ("logout",),
            ("login",), ("write", addr, b"\x08"), ("logout",),
            ("login",), ("read", addr, 1), ("logout",),
            ("login",), ("read", 0x900, 8), ("logout",),
        ]  # fmt: skip  the whole set() ran before the read that was queued behind it
        assert r.panel.log[mark + 12 : mark + 15] == [
            ("table_read", 0x33, 12, 12), ("table_write", 0x33, 12, b"\x00"), ("table_read", 0x33, 12, 12),
        ]  # fmt: skip


async def test_guard_is_entered_once_per_attempt_and_not_held_while_waiting(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine(**SHORT)
        await engine.identify()
        r.panel.poke(0x900, b"\x09")
        before = r.guard_entries
        r.panel.drop_login_replies = 2
        await engine.read(0x900, 1)
        assert r.guard_entries - before == 3 and len(r.sleeps) == 2

        before = r.guard_entries
        r.panel.busy_replies = 1
        await engine.index_read(0x58)
        assert r.guard_entries - before == 2 and len(r.sleeps) == 3

        before = r.guard_entries
        await engine.set(CHIME, 1)  # read, write, read-back: three B0 attempts
        assert r.guard_entries - before == 3
        assert not r.slept_inside_guard and r.guard_peak == 1  # the rig checks the first again on the way out


async def test_what_the_guard_raises_ends_the_operation(smap, index_map) -> None:
    class NotSafe(Exception):
        pass

    entered = 0

    @contextlib.asynccontextmanager
    async def refusing():
        nonlocal entered
        entered += 1
        raise NotSafe("the panel is armed")
        yield  # pragma: no cover

    async with rig(smap, index_map) as r:
        allowed = r.engine()
        await allowed.identify()
        mark = len(r.panel.log)
        engine = r.engine(session_guard=refusing)
        for call in (
            lambda: engine.read(0x900, 1, allow_sensitive=True),
            lambda: engine.index_read(0x58),
            lambda: engine.table_write(0x33, 12, b"\x01"),
            lambda: engine.identify(),
        ):
            with pytest.raises(NotSafe):
                await call()
        assert entered == 4 and r.sleeps == []  # no retry
        assert r.panel.log[mark:] == []  # and nothing was sent


async def test_a_cancelled_operation_logs_out(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine(login_timeout=5.0)
        r.panel.drop_login_replies = 1
        task = asyncio.ensure_future(engine.read(0x900, 1, allow_sensitive=True))
        for _ in range(200):
            if "login" in r.panel.names():
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(200):
            if "logout" in r.panel.names():
                break
            await asyncio.sleep(0.01)
        assert r.panel.names() == ["login", "dropped", "logout"]
        r.panel.poke(0x900, b"\x07")
        assert await engine.read(0x900, 1, allow_sensitive=True) == b"\x07"  # the lock was released


async def test_stats_and_close(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine(download_code=None)
        assert engine.stats == {"sessions": 0, "b0_requests": 0, "b0_writes": 0, "retries": 0, "last_error": None}
        r.panel.poke(smap[CHIME].addr, 1)
        await engine.set(CHIME, 0)
        # identify is the only download session: the code comes from index 0x0F without one
        assert engine.stats["sessions"] == 1 and engine.stats["b0_requests"] == 4
        assert engine.stats["b0_writes"] == 1  # the index write; the three reads are not counted
        await engine.close()
        await engine.set(CHIME, 1)
        assert r.panel.read_log == []  # no raw read of 0x20E at all
        assert r.panel.log.count(("index_read", 0x0F)) == 2  # close forgot the code


# ------------------------------------------------------------------------- the fake itself


def test_fake_panel_builds_the_replies_the_real_panel_sent(smap, index_map) -> None:
    panel = FakePanel(smap, index_map)
    panel._counter = 0x8C - 1
    values = bytes.fromhex("04060c0c0c0404040c0c060500070c0c")
    live = bytes.fromhex(
        "0db0034223ff08ff1e31004000080000" "00041e0000100004060c0c0c0404040c0c060500070c0c8c43c80a"
    )
    assert panel.table_reply(0x31, 0, values, 64)[:-2] == live[:-2]
    panel._counter = 0xB9 - 1
    assert panel.index_reply(0x12D, b"\x01")[:-2] == bytes.fromhex("0db0033509ff08ff042d010401b943d10a")[:-2]
    assert F.is_busy(BUSY) and F.is_valid(BUSY)
    assert panel.tables[0x31][12] == smap[ZTYPE].addr and panel.tables[0x33][12] == smap[CHIME].addr
    assert panel.tables[0x32][12] == smap[LOCATION].addr and panel.scalars[0x58] == smap["EE_EXIT_DELAY"].addr


def test_index_map_matches_the_settings_map(smap, index_map) -> None:
    """Every entry names whole-byte BYTE settings; a table has one element per zone, in zone order."""
    assert index_map["EE_ZONE_CHIME"] == {"index": 0x33, "kind": "table", "verified": True}
    for base, entry in index_map.items():
        members = [s for s in smap.settings if s.base == base]
        assert members, base
        assert all(s.type == "BYTE" and s.bits == 8 and s.bitoff == 0 and not s.sensitive for s in members), base
        assert entry["index"] not in E.SENSITIVE_INDEXES
        if entry["kind"] == "table":
            assert [s.device.number for s in members] == list(range(1, 65)), base
        else:
            assert entry["kind"] == "scalar" and len(members) == 1 and members[0].device is None, base


def test_engine_imports_only_the_standard_library() -> None:
    import ast
    import sys
    from pathlib import Path

    tree = ast.parse(Path(E.__file__).read_text())
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 1  # only siblings inside the package
    assert not found - set(sys.stdlib_module_names), found


# ------------------------------------------------------------------------- review fixes (Dec 2026)


def _guard_with(hook: Any) -> Any:
    """A session guard that runs ``hook()`` on entry (it may raise)."""

    @contextlib.asynccontextmanager
    async def guard() -> AsyncIterator[None]:
        hook()
        yield

    return guard


async def test_guard_busy_is_a_failed_attempt_then_panel_busy(smap, index_map) -> None:
    left = {"busy": 0}

    def hook() -> None:
        if left["busy"]:
            left["busy"] -= 1
            raise E.AttemptBusy("pyvisonic has a reply pending")

    async with rig(smap, index_map) as r:
        engine = r.engine(session_guard=_guard_with(hook), **SHORT)
        await engine.identify()
        mark = len(r.panel.log)
        left["busy"] = 2
        assert (await engine.index_read(0x58))[1] == b"\x00"
        assert r.panel.log[mark:] == [("index_read", 0x58)] and len(r.sleeps) == 2
        left["busy"] = 2
        r.panel.poke(0x900, b"\x05")
        assert await engine.read(0x900, 1) == b"\x05"
        assert r.panel.names()[mark + 1 :] == ["login", "read", "logout"]
        left["busy"] = 100
        mark = len(r.panel.log)
        with pytest.raises(E.PanelBusy, match="not free"):
            await engine.index_read(0x58)
        with pytest.raises(E.PanelBusy, match="not free"):
            await engine.read(0x900, 1)
        assert r.panel.log[mark:] == []  # nothing was sent


async def test_b0_checks_the_line_again_inside_the_guard(smap, index_map, monkeypatch) -> None:
    from panel_config import transport

    async with rig(smap, index_map) as r:
        original = transport.PanelLink.wait_idle
        calls: list[tuple[float, float, int]] = []
        noisy = {"on": False}

        async def spy(self: Any, quiet: float, timeout: float) -> bool:
            calls.append((quiet, timeout, r.guard_depth))
            if r.guard_depth and noisy["on"]:
                return False  # somebody talked while we waited for the guard
            return await original(self, quiet, timeout)

        monkeypatch.setattr(transport.PanelLink, "wait_idle", spy)
        engine = r.engine(**SHORT)
        await engine.index_read(0x58)
        assert (0.01, 0.01, 1) in calls  # b0_quiet, inside the guard
        noisy["on"] = True
        mark = len(r.panel.log)
        with pytest.raises(E.PanelBusy, match="not idle"):
            await engine.index_read(0x58)
        assert r.panel.log[mark:] == []


async def test_settle_runs_before_the_link_opens_after_the_gap(smap, index_map, monkeypatch) -> None:
    from panel_config import transport

    events: list[tuple[str, Any]] = []
    links = {"open": 0}
    opener, closer = transport.PanelLink.open, transport.PanelLink.close

    async def open_(self: Any, *args: Any, **kwargs: Any) -> Any:
        links["open"] += 1
        return await opener(self, *args, **kwargs)

    async def close_(self: Any, *args: Any, **kwargs: Any) -> Any:
        links["open"] -= 1
        return await closer(self, *args, **kwargs)

    monkeypatch.setattr(transport.PanelLink, "open", open_)
    monkeypatch.setattr(transport.PanelLink, "close", close_)
    async with rig(smap, index_map) as r:
        now = {"t": 100.0}

        async def sleep(delay: float) -> None:
            events.append(("sleep", delay))
            now["t"] += delay
            await asyncio.sleep(0)

        async def settle() -> None:
            events.append(("settle", links["open"]))  # links this engine holds open

        engine = r.engine(settle=settle, sleep=sleep, clock=lambda: now["t"], session_gap=10.0, **SHORT)
        await engine.read(0x900, 1)  # identify (a session) and the read (a session)
        await engine.index_read(0x58)
        settles = [e for e in events if e[0] == "settle"]
        assert len(settles) == 3 and all(clients == 0 for _, clients in settles)
        # the gap wait comes first, then the settle wait
        assert events[events.index(("sleep", 10.0)) + 1][0] == "settle"


async def test_device_read_back_is_one_attempt_inside_the_outer_loop(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine(**SHORT)
        await engine.identify()
        r.panel.poke(r.panel.record_addr("zone", ZONE), ENROLLED_RECORD)
        state = {"armed": True}

        def hook() -> None:
            # once the delete has gone out, every read-back login gets no answer
            if state["armed"] and "delete" in r.panel.names():
                state["armed"] = False
                r.panel.drop_login_replies = 100

        engine = r.engine(session_guard=_guard_with(hook), **SHORT)
        with pytest.raises(E.PanelBusy, match=r"^delete zone 13: gave up after 4"):
            await engine.delete_device("zone", ZONE)
        assert r.panel.count("delete") == 1  # never sent again without knowing
        assert r.panel.count("login") == 1 + 1 + 1 + 4  # identify, record read, the delete, 4 single read-backs


async def test_raw_write_read_back_is_one_attempt_and_the_write_is_not_sent_again(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        engine = r.engine(**SHORT)
        await engine.identify()
        state = {"drops": 0}

        def hook() -> None:
            if state["drops"] and "write" in r.panel.names():
                r.panel.drop_login_replies, state["drops"] = state["drops"], 0

        engine = r.engine(session_guard=_guard_with(hook), **SHORT)
        state["drops"] = 1
        out = await engine.set(QUICK_ARM, 1)
        assert out["verified"] and r.panel.count("write") == 1
        r.panel.log.clear()
        state["drops"] = 100
        with pytest.raises(E.PanelBusy, match=r"^write 0x011B\+1: gave up after 4"):
            await engine.set(QUICK_ARM, 0)
        assert r.panel.count("write") == 1
        r.panel.drop_login_replies = 0


async def test_no_raw_read_of_the_download_code(smap, index_map) -> None:
    async with rig(smap, index_map) as r:
        r.panel.answer_code_index = False
        engine = r.engine(download_code=None, **SHORT)
        await engine.identify()
        with pytest.raises(E.PanelBusy):
            await engine.set(CHIME, 1)
        assert r.panel.read_log == [] and r.panel.count("table_write") == 0
        no_b0 = r.engine(download_code=None, use_b0=False, **SHORT)
        with pytest.raises(E.PanelConfigError, match="no download code"):
            await no_b0.delete_device("zone", ZONE + 1)  # an empty slot is read first: nothing to do
        r.panel.poke(r.panel.record_addr("zone", ZONE), ENROLLED_RECORD)
        with pytest.raises(E.PanelConfigError, match="no download code"):
            await no_b0.delete_device("zone", ZONE)
        assert (0x20E, 2) not in r.panel.read_log


def test_sensitive_indexes_match_the_cloud_uplink_when_present():
    """If the cloud uplink is in the same tree, both must protect the same code indexes."""
    import pathlib
    import re

    arbiter = pathlib.Path(__file__).resolve().parents[2] / "custom_components/visonic/direct/pl31/arbiter.py"
    if not arbiter.is_file():
        pytest.skip("the cloud uplink is not in this tree")
    m = re.search(r"SENSITIVE_B0_INDEXES = frozenset\(\s*\{([^}]*)\}", arbiter.read_text())
    assert m is not None
    assert {int(x, 16) for x in re.findall(r"0x[0-9A-Fa-f]+", m.group(1))} == set(E.SENSITIVE_INDEXES)
