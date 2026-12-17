"""The engine with the values manager.py runs it with, against a fake panel that behaves as live.

``manager.py`` builds the engine with ``shared_line=True``, ``session_gap=10.0``,
``identify_by_index=True`` and ``command_delay=0.2``. Most of ``test_engine.py`` runs with
those off. Here they are on, and the fake panel is switched to the behaviours seen on the real
panel (SPEC 13n, 13o):

* a command glued to the 3C login reply (within 50 ms) is dropped;
* for 8 s after a session the panel is in installer programming: B0 requests get busy and a
  login gets a 3C with status 07, after which the command is ignored;
* index 0x24 answers the panel type, index 0x0F the download code.

The 10 s session gap runs on a virtual clock shared by the engine and the fake panel, so it
costs no real time. The 0.2 s command delay runs on a second virtual clock (``Prod.glue``) that
the fake's glued-command check also reads, so that check is deterministic.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from conftest import MAP_DIR
from fake_panel import FakePanel, HOST, NOT_READY_INFO
from panel_config import engine as E
from panel_config.engine import PanelConfigEngine
from panel_config.settings_map import SettingsMap

PRODUCTION = dict(shared_line=True, session_gap=10.0, identify_by_index=True, command_delay=0.2)
SHORT = dict(login_timeout=0.5, reply_timeout=0.5, b0_timeout=0.5)
ZONE = 13
QUICK_ARM = "EE_FLAGS7_QUICK_ARM"  # BITS, no B0 index: raw session path
EXIT_DELAY = "EE_EXIT_DELAY"  # verified scalar index 0x58
ENROLLED_RECORD = bytes.fromhex("b9f8bf00012d1300" "1401")
DC = b"\x12\x34"


@pytest.fixture(scope="module")
def smap() -> SettingsMap:
    found = SettingsMap.for_panel(MAP_DIR, 8, 63)
    assert found is not None
    return found


@pytest.fixture(scope="module")
def index_map() -> dict[str, Any]:
    return json.loads((MAP_DIR / "b0_index_pmax_8_63.json").read_text())


class VirtualClock:
    """Monotonic seconds that only move when something sleeps on them."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []
        # awaited before the clock moves: lets the fake panel handle what is still in flight
        # (a logout sent just before) so it is stamped with the time it was really sent at
        self.before_sleep: Any = None

    def time(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.slept.append(delay)
        if self.before_sleep is not None:
            await self.before_sleep()
        self.now += max(0.0, delay)
        await asyncio.sleep(0)


class Prod:
    """A fake panel with the live behaviours on, and engines built like manager.py builds them.

    ``glue`` is the clock of the fake's glued-command check: it moves only when the engine
    waits its ``command_delay``, so whether a command counts as glued to the 3C never depends
    on how loaded the machine is.
    """

    def __init__(self, panel: FakePanel, clock: VirtualClock) -> None:
        self.panel = panel
        self.clock = clock
        self.glue = VirtualClock()
        panel.glue_clock = self.glue.time

    def engine(self, **options: Any) -> PanelConfigEngine:
        settings: dict[str, Any] = dict(
            map_dir=MAP_DIR,
            command_sleep=self.glue.sleep,
            sleep=self.clock.sleep,
            uniform=lambda low, high: low,
            clock=self.clock.time,
            idle_quiet=0.02,
            b0_quiet=0.01,
            **SHORT,
        )
        settings.update(PRODUCTION)
        settings.update(options)
        return PanelConfigEngine(HOST, self.panel.port, **settings)

    async def call(self, coro: Any) -> Any:
        try:
            return await coro
        finally:
            await self.panel.settle()

    def trouble(self) -> list[tuple[Any, ...]]:
        """What the panel dropped, ignored or answered busy (should stay empty in production)."""
        return [e for e in self.panel.log if e[0] in ("dropped", "not ready", "busy") or e[-1] == "not ready"]


@contextlib.asynccontextmanager
async def prod(smap: SettingsMap, index_map: dict[str, Any], **knobs: Any) -> AsyncIterator[Prod]:
    clock = VirtualClock()
    async with FakePanel(smap, index_map, clock=clock.time) as panel:
        panel.drop_glued_commands = knobs.pop("drop_glued_commands", 0.05)
        panel.busy_after_session = knobs.pop("busy_after_session", 8.0)
        for name, value in knobs.items():
            setattr(panel, name, value)
        # The engine sleeps on this clock only with no link open (backoff, session gap), so the
        # fake can catch up first: virtual time never runs ahead of a logout still on its way.
        clock.before_sleep = panel.settle
        yield Prod(panel, clock)
        await panel.settle()
        assert panel.clients == 0, "a link was left open"
        assert not panel.in_session, "a download session was left open"


# ------------------------------------------------------------------------- the fake's knobs


async def test_fake_drops_a_command_glued_to_the_login_reply(smap, index_map):
    async with prod(smap, index_map) as rig:
        # a generous login timeout: a slow 3C on a loaded machine must not end an attempt early
        engine = rig.engine(command_delay=0.0, download_code=DC, login_timeout=5.0)
        await rig.call(engine.identify())
        with pytest.raises(E.PanelBusy):
            await rig.call(engine.get(QUICK_ARM))
        dropped = [e for e in rig.panel.log if e[0] == "dropped"]
        assert len(dropped) == 4 and all(e[2] == "glued to the 3C" for e in dropped), (rig.panel.log, engine.stats)
        assert rig.panel.count("read") == 0


async def test_command_delay_is_waited_on_the_injected_sleep(smap, index_map):
    async with prod(smap, index_map) as rig:
        engine = rig.engine(download_code=DC)
        await rig.call(engine.identify())
        assert await rig.call(engine.get(QUICK_ARM)) == 0
        assert rig.glue.slept == [0.2]  # once, inside the one session, and not on the real clock
        assert rig.trouble() == []


async def test_glued_check_does_not_depend_on_real_time(smap, index_map):
    async with prod(smap, index_map) as rig:
        engine = rig.engine(command_delay=0.0, download_code=DC, login_timeout=5.0)
        await rig.call(engine.identify())
        real_sleep = asyncio.sleep

        async def slow_line(*args: Any, **kwargs: Any) -> Any:
            await real_sleep(0.08)  # a loaded machine: longer than the 50 ms glue window
            return await original(*args, **kwargs)

        from panel_config import transport

        original = transport.PanelLink.send
        transport.PanelLink.send = slow_line  # type: ignore[method-assign]
        try:
            with pytest.raises(E.PanelBusy):
                await rig.call(engine.get(QUICK_ARM))
        finally:
            transport.PanelLink.send = original  # type: ignore[method-assign]
        assert len([e for e in rig.panel.log if e[0] == "dropped"]) == 4, (rig.panel.log, engine.stats)


async def test_fake_glue_window_is_a_knob(smap, index_map):
    async with prod(smap, index_map, drop_glued_commands=0.0) as rig:
        engine = rig.engine(command_delay=0.0, download_code=DC)
        await rig.call(engine.identify())
        assert await rig.call(engine.get(QUICK_ARM)) == 0
        assert rig.trouble() == []


async def test_fake_refuses_a_login_too_soon_after_a_session(smap, index_map):
    async with prod(smap, index_map) as rig:
        engine = rig.engine(session_gap=0.0, download_code=DC)
        await rig.call(engine.identify())
        await rig.call(engine.get(QUICK_ARM))  # first session: fine
        assert await rig.call(engine.get(QUICK_ARM)) == 0  # retried until the 8 s are over
        refused = [e for e in rig.panel.log if e == ("not ready", "login")]
        # backoff 3 s a time on the virtual clock: refused at +0, +3 and +6 s, through at +9 s
        assert len(refused) == 3
        assert rig.panel.count("read") == 2
        assert ("ignored", "read", "not ready") not in rig.panel.log  # the engine never sent it


def test_not_ready_info_has_status_seven():
    assert NOT_READY_INFO[1] == 0x3C and NOT_READY_INFO[9] == 0x07


async def test_fake_ignores_a_command_after_a_not_ready_login(smap, index_map):
    async with prod(smap, index_map) as rig:
        rig.panel._session_ended_at = rig.clock.now  # just after a session
        reader, writer = await asyncio.open_connection(HOST, rig.panel.port)
        try:
            from panel_config import frames as F

            writer.write(F.LOGIN)
            await writer.drain()
            got = await asyncio.wait_for(reader.read(64), 1.0)
            assert NOT_READY_INFO in got
            writer.write(F.read_req(0x0100, 4))
            await writer.drain()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(reader.read(64), 0.2)  # no reply at all
            writer.write(F.LOGOUT)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
        await rig.panel.settle()
        assert ("ignored", "read", "not ready") in rig.panel.log


async def test_fake_answers_b0_busy_after_a_session(smap, index_map):
    async with prod(smap, index_map) as rig:
        engine = rig.engine(session_gap=0.0, download_code=DC)
        await rig.call(engine.identify())
        await rig.call(engine.get(QUICK_ARM))
        # backoff 2 s a time: busy at +0, +2, +4 and +6 s, then the engine gives up on B0
        assert await rig.call(engine.read_settings([EXIT_DELAY], allow_session=False)) == {}
        assert rig.panel.log.count(("busy", "installer programming")) == 4
        rig.clock.now += 8.0
        assert await rig.call(engine.read_settings([EXIT_DELAY], allow_session=False)) == {EXIT_DELAY: 0}


async def test_fake_answers_the_identity_and_code_indexes(smap, index_map):
    async with prod(smap, index_map) as rig:
        engine = rig.engine()
        assert await rig.call(engine.identify()) == (8, 63)
        assert ("index_read", 0x24) in rig.panel.log and rig.panel.count("login") == 0
        await rig.call(engine.set(EXIT_DELAY, 60))  # needs the download code: index 0x0F
        assert ("index_read", 0x0F) in rig.panel.log and rig.panel.count("login") == 0


async def test_fake_identity_index_is_a_knob(smap, index_map):
    async with prod(smap, index_map, answer_identity_index=False, answer_code_index=False) as rig:
        engine = rig.engine()
        assert await rig.call(engine.identify()) == (8, 63)
        assert rig.panel.count("login") == 1  # fell back to the 3C of a login
        with pytest.raises(E.PanelBusy):  # no code index: no code, and NO raw read of 0x20E
            await rig.call(engine.set(EXIT_DELAY, 60))
        assert rig.panel.count("read") == 0 and (0x20E, 2) not in rig.panel.read_log
        assert rig.panel.count("index_write") == 0


async def test_download_code_given_by_the_caller_needs_no_read(smap, index_map):
    async with prod(smap, index_map, answer_code_index=False) as rig:
        engine = rig.engine(download_code=DC)
        await rig.call(engine.set(EXIT_DELAY, 60))
        assert ("index_read", 0x0F) not in rig.panel.log and rig.panel.count("read") == 0
        assert rig.panel.peek(smap[EXIT_DELAY].addr) == bytes([60])


# ------------------------------------------------------------------- production engine flows


async def test_production_identify_and_b0_get_need_no_session(smap, index_map):
    async with prod(smap, index_map) as rig:
        rig.panel.poke(smap[EXIT_DELAY].addr, 90)
        engine = rig.engine()
        assert await rig.call(engine.identify()) == (8, 63)
        assert await rig.call(engine.get(EXIT_DELAY)) == 90
        assert rig.panel.count("login") == 0 and engine.session_count == 0
        assert engine.seconds_since_session() is None
        assert rig.trouble() == []


async def test_production_b0_set(smap, index_map):
    async with prod(smap, index_map) as rig:
        engine = rig.engine()
        result = await rig.call(engine.set(EXIT_DELAY, 120))
        assert result["verified"] and result["path"] == "b0" and result["new"] == 120
        assert rig.panel.peek(smap[EXIT_DELAY].addr) == bytes([120])
        assert rig.panel.count("login") == 0
        assert rig.trouble() == []


async def test_production_raw_read_and_write_keep_the_gap(smap, index_map):
    async with prod(smap, index_map) as rig:
        engine = rig.engine()
        await rig.call(engine.identify())
        assert await rig.call(engine.get(QUICK_ARM)) == 0
        assert engine.session_count == 1
        assert engine.seconds_since_session() == 0.0
        result = await rig.call(engine.set(QUICK_ARM, 1))  # read, write, read back: 3 sessions
        assert result["verified"] and result["path"] == "session"
        assert engine.session_count == 4
        assert rig.panel.count("write") == 1
        # every session after the first waited the full 10 s on the virtual clock
        assert rig.clock.slept.count(10.0) == 3
        assert rig.trouble() == []
        # a B0 request right after a session also waits out the gap
        before = len(rig.clock.slept)
        await rig.call(engine.get(EXIT_DELAY))
        assert rig.clock.slept[before:] == [10.0]
        assert rig.trouble() == []


async def test_production_enrol_and_remove(smap, index_map):
    async with prod(smap, index_map) as rig:
        engine = rig.engine()
        result = await rig.call(engine.enrol_device("104-6329", ZONE, zone_type=0, location=19, chime=0))
        assert result["complete"], result["errors"]
        assert result["partitions"] == 1
        record = rig.panel.peek(rig.panel.record_addr("zone", ZONE), 10)
        assert int.from_bytes(record[:2], "little") & 0x1FFF == 6329
        assert rig.panel.peek(smap.zone("EE_ZONE_TYPE", ZONE).addr) == b"\x00"
        assert rig.trouble() == []
        removed = await rig.call(engine.remove_device("zone", ZONE))
        assert removed["removed"]["enrol_id"] == "104-6329"
        assert not any(rig.panel.peek(rig.panel.record_addr("zone", ZONE), 10))
        assert rig.trouble() == []
        assert rig.panel.count("login") == engine.session_count


async def test_production_read_settings_without_a_session(smap, index_map):
    async with prod(smap, index_map) as rig:
        engine = rig.engine()
        await rig.call(engine.identify())
        got = await rig.call(engine.read_settings([EXIT_DELAY, QUICK_ARM], allow_session=False))
        assert got == {EXIT_DELAY: 0}  # QUICK_ARM needs a session: left out
        assert rig.panel.count("login") == 0
        assert engine.needs_session(smap[QUICK_ARM]) and not engine.needs_session(smap[EXIT_DELAY])


async def test_busy_b0_does_not_fall_back_to_a_session_when_sessions_are_off(smap, index_map):
    async with prod(smap, index_map) as rig:
        engine = rig.engine()
        await rig.call(engine.identify())
        rig.panel.busy_replies = 100
        got = await rig.call(engine.read_settings([EXIT_DELAY, smap.zone("EE_ZONE_CHIME", 1)], allow_session=False))
        assert got == {}
        assert rig.panel.count("login") == 0


async def test_merge_gap_reads_sparse_zones_in_one_session(smap, index_map):
    async with prod(smap, index_map) as rig:
        engine = rig.engine()
        await rig.call(engine.identify())
        reeds = [smap.zone("EE_DET_CONT_REED_SWITCH_N1", z) for z in (1, 30, 64)]
        assert len(engine.plan_reads(reeds)) == 3  # 16 byte gaps only
        assert engine.plan_reads(reeds, merge_gap=0xB0) == [(reeds[0].addr, 64)]
        rig.panel.poke(reeds[1].addr, 1)
        got = await rig.call(engine.read_settings(reeds, merge_gap=0xB0))
        assert got == {reeds[0].key: 0, reeds[1].key: 1, reeds[2].key: 0}
        assert engine.session_count == 1


def test_plan_reads_needs_the_map(smap):
    engine = PanelConfigEngine(HOST, 1, map_dir=MAP_DIR)
    with pytest.raises(E.UnknownPanel):
        engine.plan_reads([smap[QUICK_ARM]])
    assert engine.needs_session(smap[EXIT_DELAY])  # nothing is known before identify


async def test_production_flows_with_other_masters_on_the_line(smap, index_map):
    """shared_line: foreign 43 BA ACKs, B0 busy frames and replies for others are not ours."""
    async with prod(smap, index_map, noise=True) as rig:
        engine = rig.engine()
        assert await rig.call(engine.identify()) == (8, 63)
        assert (await rig.call(engine.set(EXIT_DELAY, 60)))["verified"]
        assert (await rig.call(engine.set(QUICK_ARM, 1)))["verified"]
        assert await rig.call(engine.get(QUICK_ARM)) == 1
        assert rig.trouble() == []


async def test_production_session_stolen_by_another_master(smap, index_map):
    async with prod(smap, index_map, end_session_after_login=1) as rig:
        engine = rig.engine()
        await rig.call(engine.identify())
        assert await rig.call(engine.get(QUICK_ARM)) == 0  # the first attempt was ignored, the second worked
        assert ("ignored", "read", smap[QUICK_ARM].addr, 1) in rig.panel.log
        assert rig.panel.count("login") == 2 and engine.stats["retries"] == 1
