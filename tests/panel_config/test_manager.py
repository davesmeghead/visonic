"""PanelConfigManager (manager.py) against the fake panel, with Home Assistant stubbed.

The manager builds its engine exactly as in production (``ENGINE_OPTIONS``: shared line, 10 s
session gap, identify by index, 0.2 s command delay, no download code given). Tests only add
a virtual clock, short line-idle waits and short reply timeouts through
``_engine_overrides``. The fake panel runs with the live behaviours on (commands glued to the
3C dropped, installer programming for 8 s after a session).

The stub coordinator reads "installer" for a while after each of our sessions, the way the
real integration did (SPEC 13o).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import types
from collections.abc import AsyncIterator
from typing import Any

import pytest
from conftest import MAP_DIR
from fake_panel import HOST, FakePanel
from ha_stubs import AlarmControlPanelState, AlarmPanelStatus, HomeAssistantError, Stubs
from panel_config.settings_map import SettingsMap
from test_engine_production import ENROLLED_RECORD, SHORT, VirtualClock

QUICK_ARM = "EE_FLAGS7_QUICK_ARM"  # no B0 index: download session
EXIT_DELAY = "EE_EXIT_DELAY"  # verified index
REED = "EE_DET_CONT_REED_SWITCH_N1"
CONTACT_WITH_REED = 42  # the class the reed switch applies to (show_if EE_ZONE_SUBTYPE == 42)


@pytest.fixture(scope="module")
def mgr_module():
    with Stubs("_visonic_manager_under_test") as stubs:
        yield stubs.load("manager")


@pytest.fixture(scope="module")
def smap() -> SettingsMap:
    found = SettingsMap.for_panel(MAP_DIR, 8, 63)
    assert found is not None
    return found


@pytest.fixture(scope="module")
def index_map() -> dict[str, Any]:
    return json.loads((MAP_DIR / "b0_index_pmax_8_63.json").read_text())


class SendQueue:
    """pyvisonic's send queue as far as the manager looks at it (asyncio.PriorityQueue.empty)."""

    def __init__(self) -> None:
        self.items: list[Any] = []

    def empty(self) -> bool:
        return not self.items


def pyvisonic_protocol() -> Any:
    """The attributes of pyvisonic 4.1.5's protocol object the manager reads (names as in its source)."""
    return types.SimpleNamespace(
        _send_queue=SendQueue(),
        pm_expected_response=set(),
        pm_download_mode=False,
        download_code="1234",  # not trusted: download_code_user_set is False (pyvisonic's guess)
        download_code_user_set=False,
    )


class Coordinator:
    """What check_safe_to_configure and the manager use of the integration's coordinator."""

    def __init__(self, panel: FakePanel, clock: VirtualClock, zones: dict[int, int]) -> None:
        self._stopping = False
        self._client = types.SimpleNamespace(_visonic_protocol=pyvisonic_protocol())
        self._coordinator_update_timer = None
        self._refresh_tasks: set[Any] = set()
        self.disable_all_panel_commands = False
        self._command_lock = asyncio.Lock()
        self.data = types.SimpleNamespace(
            zones={z: types.SimpleNamespace(sensor_type_id=c) for z, c in zones.items()}, mode="powerlink", device={}
        )
        self.connected = True
        self.armed = False
        self.installer_after_session = 0.0  # seconds the panel reads as installer after a session
        self.looks_after_session: list[bool] = []  # per state look after each session: True = installer (seen live)
        self._looks_after: dict[Any, int] = {}
        self._panel, self._clock = panel, clock
        self.deleted: list[int] = []
        self.changed = 0
        self.listeners: list[Any] = []
        self.platform_manager = types.SimpleNamespace(delete_sensor=self.deleted.append)

    def get_panel_and_partition_state(self, partition: int) -> Any:
        panel, alarm = AlarmPanelStatus.DISARMED, AlarmControlPanelState.DISARMED
        ended = self._panel._session_ended_at
        if ended is not None and self.looks_after_session:
            look = self._looks_after[ended] = self._looks_after.get(ended, 0) + 1
            if look <= len(self.looks_after_session) and self.looks_after_session[look - 1]:
                panel = AlarmPanelStatus.INSTALLER
        if ended is not None and self._clock.now - ended < self.installer_after_session:
            panel = AlarmPanelStatus.INSTALLER
        if self.armed:
            panel, alarm = AlarmPanelStatus.ARMED_AWAY, AlarmControlPanelState.ARMED_AWAY
        return types.SimpleNamespace(connected=self.connected, panel_state=panel, alarm_state=alarm)

    def image_download_active(self) -> bool:
        return False

    def state_changed_callback(self) -> None:
        self.changed += 1

    def async_add_listener(self, cb: Any) -> Any:
        self.listeners.append(cb)
        return lambda: self.listeners.remove(cb)


class Hass:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.tasks: list[asyncio.Task[Any]] = []

    def async_create_background_task(self, coro: Any, name: str) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro, name=name)
        self.tasks.append(task)
        return task


class Rig:
    def __init__(self, module: Any, panel: FakePanel, clock: VirtualClock, zones: dict[int, int]) -> None:
        self.panel, self.clock = panel, clock
        self.coordinator = Coordinator(panel, clock, zones)
        self.hass = Hass()
        self.entry = types.SimpleNamespace(
            entry_id="entry1",
            data={"type": "ethernet", "host": HOST, "port": panel.port},
            runtime_data=types.SimpleNamespace(coordinator=self.coordinator),
            async_on_unload=lambda func: None,
        )
        self.manager = module.PanelConfigManager(self.hass, self.entry)
        self.glue = VirtualClock()  # the fake's glued-command check runs on the engine's command_sleep
        panel.glue_clock = self.glue.time
        self.manager._engine_overrides = dict(
            command_sleep=self.glue.sleep,
            sleep=clock.sleep,
            uniform=lambda low, high: low,
            clock=clock.time,
            idle_quiet=0.02,
            b0_quiet=0.01,
            **SHORT,
        )
        self.manager._sleep = clock.sleep
        self.manager._monotonic = clock.time

    async def run(self, coro: Any) -> Any:
        try:
            return await coro
        finally:
            await self.panel.settle()

    def sessions(self) -> int:
        return self.panel.count("login")


@contextlib.asynccontextmanager
async def rig(mgr_module: Any, smap: SettingsMap, index_map: dict[str, Any], zones: dict[int, int] | None = None) -> AsyncIterator[Rig]:
    clock = VirtualClock()
    async with FakePanel(smap, index_map, clock=clock.time) as panel:
        panel.drop_glued_commands = 0.05
        panel.busy_after_session = 8.0
        made = Rig(mgr_module, panel, clock, zones or {})
        try:
            yield made
        finally:
            made.manager.close()
            await asyncio.gather(*made.hass.tasks, return_exceptions=True)
            await panel.settle()
        assert not panel.in_session


def test_production_engine_options_are_the_live_ones(mgr_module):
    assert mgr_module.ENGINE_OPTIONS == {
        "session_gap": 10.0,
        "shared_line": True,
        "identify_by_index": True,
        "command_delay": 0.2,
    }


def test_manager_uses_no_private_engine_attributes():
    text = (MAP_DIR.parent / "manager.py").read_text(encoding="utf-8")
    assert not re.search(r"engine\)?\._[a-z]", text), "manager.py reaches into the engine"
    assert not re.search(r"getattr\(\s*(self\.)?_?engine\s*,\s*[\"']_", text)
    assert not re.search(r"getattr\(\s*self\._engine\s*,", text)


# ---------------------------------------------------------------------------------- refresh


async def test_routine_refresh_sends_no_download_session(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: 45, 2: 45}) as r:
        m = r.manager
        m._session_read_at = r.clock.now  # the hourly budget is used up
        result = await r.run(m.async_refresh("enabled"))
        assert result["zones_enrolled"] == [1, 2]
        assert m.ready and r.sessions() == 0
        m.register_interest(m.map[EXIT_DELAY])
        quick = m.register_interest(m.map[QUICK_ARM])
        r.panel.poke(m.map[EXIT_DELAY].addr, 60)
        await r.run(m.async_refresh("enabled"))
        assert m.raw_value(m.map[EXIT_DELAY]) == 60
        assert m.raw_value(m.map[QUICK_ARM]) is None  # needs a session: put off, not given up
        assert r.sessions() == 0
        assert m._up_to_date()  # no spin while the budget is used up
        r.panel.busy_replies = 100  # a busy B0 read must not fall back to a session either
        with pytest.raises(HomeAssistantError, match="busy"):
            await r.run(m.async_refresh("core"))
        assert r.sessions() == 0
        quick()


async def test_first_automatic_refresh_reads_reed_switches_in_one_session(mgr_module, smap, index_map, caplog):
    zones = {1: CONTACT_WITH_REED, 30: CONTACT_WITH_REED, 64: CONTACT_WITH_REED, 2: 45}
    async with rig(mgr_module, smap, index_map, zones) as r:
        m = r.manager
        await r.run(m.async_refresh("enabled"))  # the first background refresh: no entities yet
        assert r.sessions() == 0
        reeds = {z: m.map.zone(REED, z) for z in (1, 30, 64)}
        assert all(s in m.zone_settings(z) for z, s in reeds.items())
        assert REED not in {s.base for s in m.zone_settings(2)}
        for setting in reeds.values():
            m.register_interest(setting)  # the entities were added: the follow-up refresh runs
        r.panel.poke(reeds[30].addr, 1)
        caplog.set_level(logging.INFO)
        await r.run(m.async_refresh("enabled"))
        assert {z: m.raw_value(s) for z, s in reeds.items()} == {1: 0, 30: 1, 64: 0}
        assert r.sessions() == 1  # 0xCC80..0xCCBF in one read
        assert any("using 1 session(s)" in rec.getMessage() for rec in caplog.records)

        # a second wave within the hour: put off, no session, no spin
        z5 = m.map.zone(REED, 5)
        r.coordinator.data.zones[5] = types.SimpleNamespace(sensor_type_id=CONTACT_WITH_REED)
        m.register_interest(z5)
        await r.run(m.async_refresh("enabled"))
        assert r.sessions() == 1 and m.raw_value(z5) is None
        assert m._up_to_date()
        r.clock.now += 3600.0
        assert not m._up_to_date()  # the budget is back: the background refresh runs again
        await r.run(m.async_refresh("enabled"))
        assert m.raw_value(z5) == 0 and r.sessions() == 2
        # values already read are not read again by an automatic refresh
        r.clock.now += 3600.0
        await r.run(m.async_refresh("enabled"))
        assert r.sessions() == 2


async def test_requested_refresh_may_open_sessions(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: CONTACT_WITH_REED}) as r:
        m = r.manager
        await r.run(m.async_refresh("enabled"))
        reed = m.map.zone(REED, 1)
        m.register_interest(reed)
        m._session_read_at = r.clock.now  # budget used: a person may still ask
        await r.run(m.async_refresh("enabled", requested=True))
        assert m.raw_value(reed) == 0 and r.sessions() == 1
        r.panel.poke(reed.addr, 1)
        await r.run(m.async_refresh("enabled", requested=True))  # read again on every press
        assert m.raw_value(reed) == 1 and r.sessions() == 2


def test_refresh_button_and_service_are_requests():
    root = MAP_DIR.parent
    assert 'manager.async_refresh(call.data[ATTR_SCOPE], requested=True)' in (root / "services.py").read_text()
    assert 'self._manager.async_refresh("enabled", requested=True)' in (root / "entities.py").read_text()
    assert 'self._manager.async_refresh("enabled")' in (root / "entities.py").read_text()  # the follow-up


async def test_busy_b0_reads_fail_the_routine_refresh(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: 45}) as r:
        m = r.manager
        await r.run(m.async_refresh("core"))  # identify first (index 0x24)
        m.ready = False
        r.panel.busy_replies = 1000
        with pytest.raises(HomeAssistantError, match="busy"):
            await r.run(m.async_refresh("enabled"))
        assert not m.ready and r.sessions() == 0
        r.panel.busy_replies = 0
        await r.run(m.async_refresh("enabled"))
        assert m.ready and m.raw_value(m.map.zone("EE_ZONE_TYPE", 1)) == 0
        # an entity's setting that stays busy is not given up on either
        m.register_interest(m.map[EXIT_DELAY])
        r.panel.busy_replies = 1000
        with pytest.raises(HomeAssistantError, match="busy"):
            await r.run(m.async_refresh("enabled"))
        assert not m._unreadable and not m._up_to_date()
        r.panel.busy_replies = 0
        await r.run(m.async_refresh("enabled"))
        assert m.raw_value(m.map[EXIT_DELAY]) == 0 and r.sessions() == 0


async def test_a_failed_session_pass_uses_up_the_budget(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: CONTACT_WITH_REED}) as r:
        m = r.manager
        await r.run(m.async_refresh("enabled"))
        m.register_interest(m.map.zone(REED, 1))
        r.panel.drop_login_replies = 100
        await r.run(m.async_refresh("enabled"))  # no session got through
        assert m.raw_value(m.map.zone(REED, 1)) is None
        assert m._up_to_date()  # not tried again within the hour
        r.clock.now += 3600.0
        assert not m._up_to_date()


async def test_session_pass_is_capped_and_reads_what_was_put_off_first(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        m = r.manager
        await r.run(m.async_refresh("enabled"))
        # settings spread over more raw reads than one pass may make
        far = [
            s
            for s in m.map
            if s.type == "BYTE" and s.options and not s.sensitive and m.map.get(s.key) is s and not m._sessionless(s)
        ]
        spread = []
        for s in sorted(far, key=lambda s: s.addr):
            if not spread or s.addr - spread[-1].addr > 0x100:
                spread.append(s)
        cap = mgr_module.SESSION_READS
        assert len(spread) > 2 * cap
        for s in spread:
            m.register_interest(s)
        await r.run(m.async_refresh("enabled", requested=True))
        assert r.sessions() == cap
        first = {s for s in spread if m.raw_value(s) is not None}
        assert len(first) == cap and len(m._deferred) == len(spread) - cap
        await r.run(m.async_refresh("enabled", requested=True))  # the next press reads the next ones
        assert r.sessions() == 2 * cap
        second = {s for s in spread if m.raw_value(s) is not None}
        assert len(second) == 2 * cap and len(m._deferred) == len(spread) - 2 * cap


# ---------------------------------------------------------------------------------- writes


async def test_set_by_option_label(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {13: 45}) as r:
        m = r.manager
        out = await r.run(m.async_set(EXIT_DELAY, "60 seconds"))
        assert out["new"] == 60 and out["new_label"] == "60 seconds" and out["verified"]
        assert r.panel.peek(m.map[EXIT_DELAY].addr) == bytes([60])
        out = await r.run(m.async_set("EE_ZONE_CHIME", "melody-chime", zone=13))
        assert out["new"] == 1 and m.raw_value(m.map.zone("EE_ZONE_CHIME", 13)) == 1
        assert r.sessions() == 0  # both by B0
        with pytest.raises(HomeAssistantError):
            await r.run(m.async_set(EXIT_DELAY, "17 minutes"))


async def test_settle_wait_after_an_own_session(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        r.coordinator.installer_after_session = 15.0  # longer than the 10 s gap
        m = r.manager
        out = await r.run(m.async_set(QUICK_ARM, 1))  # read, write, read back: three sessions
        assert out["verified"] and r.panel.peek(m.map[QUICK_ARM].addr)[0] & 0x08
        assert r.clock.slept.count(1.0) >= 5  # waited for the panel to read disarmed again
        assert r.sessions() == 3


async def test_installer_mode_reported_late_after_our_session_is_retried(mgr_module, smap, index_map):
    """Live 17 Dec: the panel reads disarmed straight after our session and only reports
    installer mode a few seconds later, so the settle wait passes and the guard then refused
    the next step of the same operation. That refusal is now a retryable busy."""
    async with rig(mgr_module, smap, index_map) as r:
        # live: the post-session hold and the settle wait both looked while it still read disarmed,
        # then the guard's own look saw installer mode
        r.coordinator.looks_after_session = [False, False, True, True, True]
        m = r.manager
        out = await r.run(m.async_set(QUICK_ARM, 1))  # read, write, read back: three sessions
        assert out["verified"] and r.panel.peek(m.map[QUICK_ARM].addr)[0] & 0x08


async def test_a_second_operation_waits_out_installer_mode_from_our_session(mgr_module, smap, index_map):
    """Live 17 Dec: restoring a reed switch straight after setting it was refused at once
    ("must be disarmed") by the up-front check, because our own session had just put the
    panel into installer mode. The up-front check now waits that out."""
    async with rig(mgr_module, smap, index_map) as r:
        m = r.manager
        await r.run(m.async_set(QUICK_ARM, 1))
        r.coordinator.looks_after_session = [True, True, True]  # the next looks see installer mode
        r.panel._session_ended_at = r.clock.now  # as if our session just ended
        m._engine._last_session_end = m._engine._clock()
        out = await r.run(m.async_set(QUICK_ARM, 0))
        assert out["verified"]


async def test_settle_wait_gives_up_and_the_guard_refuses(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        r.coordinator.installer_after_session = 100.0
        m = r.manager
        with pytest.raises(HomeAssistantError, match="disarmed|busy"):
            await r.run(m.async_set(QUICK_ARM, 1))
        assert r.panel.count("write") == 0


# ---------------------------------------------------------------------------------- safety guard


async def test_guard_refuses_when_armed(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        r.coordinator.armed = True
        for call in (r.manager.async_set(EXIT_DELAY, 60), r.manager.async_refresh("enabled")):
            with pytest.raises(mgr_module.PanelNotSafe, match="disarmed"):
                await r.run(call)
        assert r.panel.log == []


@pytest.mark.parametrize(
    "breakage",
    ["no_stopping_flag", "state_raises", "state_shapeless", "panel_state_unknown_type", "no_image_flag", "data_none_mode"],
)
async def test_guard_fails_closed_on_unexpected_coordinator_shapes(mgr_module, smap, index_map, breakage):
    async with rig(mgr_module, smap, index_map) as r:
        c = r.coordinator
        if breakage == "no_stopping_flag":
            del c._stopping
        elif breakage == "state_raises":
            c.get_panel_and_partition_state = lambda partition: (_ for _ in ()).throw(KeyError(partition))
        elif breakage == "state_shapeless":
            c.get_panel_and_partition_state = lambda partition: object()
        elif breakage == "panel_state_unknown_type":
            c.get_panel_and_partition_state = lambda partition: types.SimpleNamespace(
                connected=True, panel_state="disarmed", alarm_state="disarmed"
            )
        elif breakage == "no_image_flag":
            c.image_download_active = None
        elif breakage == "data_none_mode":
            c.data = types.SimpleNamespace(mode="download", zones={})
        with pytest.raises(Exception):  # noqa: B017  any refusal: what matters is the panel log
            await r.run(r.manager.async_set(EXIT_DELAY, 60))
        r.manager._plan_refresh()  # a coordinator listener must never raise
        assert r.panel.log == []


# ---------------------------------------------------------------------------------- devices


async def test_enrol_reports_incomplete_when_a_later_step_is_refused(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        c = r.coordinator
        real = c.get_panel_and_partition_state

        def armed_once_enrolled(partition: int) -> Any:
            names = r.panel.names()
            if "enrol" in names and "read" in names[names.index("enrol"):]:
                c.armed = True  # armed just after the enrol was read back from the record
            return real(partition)

        c.get_panel_and_partition_state = armed_once_enrolled
        out = await r.run(r.manager.async_enrol("104-6329", 13, zone_type="Perimeter", location=19))
        assert out["complete"] is False
        assert "partitions" in out["errors"] and "disarmed" in out["errors"]["partitions"]
        assert out["refreshed"] is False
        assert r.panel.count("enrol") == 1
        assert not any(e[0] == "table_write" for e in r.panel.log)


async def test_remove_deletes_the_ha_sensor_only_when_something_was_removed(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {13: 45}) as r:
        out = await r.run(r.manager.async_remove("zone", 11))
        assert out["removed"] is None and r.coordinator.deleted == []
        assert r.panel.count("delete") == 0
        r.panel.poke(r.panel.record_addr("zone", 13), ENROLLED_RECORD)
        out = await r.run(r.manager.async_remove("zone", 13))
        assert out["removed"]["enrol_id"] == "104-6329"
        assert r.coordinator.deleted == [13] and r.coordinator.changed == 1


# ---------------------------------------------------------------------------------- secrets


def test_leak_check_finds_the_encodings():
    for text in ("dc 12 34 sent", "b'\\x124'", "value 4660", "[18, 52]", "code=1234"):
        assert _leaks(text, 99999), text
    assert not _leaks("port 51234 time 12:34", 51234)


def _leaks(text: str, port: int) -> list[str]:
    """Encodings of the fake download code 12 34 found in text (the port is taken out first)."""
    text = text.replace(str(port), "<port>")
    patterns = [
        r"(?<![0-9a-fA-F])12\s?34(?![0-9a-fA-F])",  # hex, with or without a space
        r"\\x12\\x34|\\x124",  # bytes repr
        r"(?<!\d)4660(?!\d)",  # 0x1234 as a number
        r"18,\s*52",  # as a list of ints
    ]
    return [p for p in patterns if re.search(p, text)]


async def test_nothing_logged_or_returned_holds_the_download_code(mgr_module, smap, index_map, caplog):
    caplog.set_level(logging.DEBUG)
    async with rig(mgr_module, smap, index_map, {13: CONTACT_WITH_REED}) as r:
        m = r.manager
        results: list[Any] = []
        results.append(await r.run(m.async_refresh("enabled")))
        m.register_interest(m.map.zone(REED, 13))
        results.append(await r.run(m.async_refresh("enabled", requested=True)))
        results.append(await r.run(m.async_set(EXIT_DELAY, "60 seconds")))
        results.append(await r.run(m.async_set(QUICK_ARM, 1)))
        results.append(await r.run(m.async_get(key=QUICK_ARM)))
        results.append(await r.run(m.async_get(zone=13)))
        results.append(await r.run(m.async_remove("zone", 13)))
        results.append(await r.run(m.async_enrol("104-6329", 13)))
        with pytest.raises(HomeAssistantError):
            await r.run(m.async_get(key="PP_DOWNLOAD_CODE"))
        results.append(m.diagnostics())
        assert ("index_read", 0x0F) in r.panel.log  # the code was used
        assert any(e[0] == "index_write" for e in r.panel.log)
        # positive control: frames were logged at debug, so the check below looked at them
        frame_lines = [rec.getMessage() for rec in caplog.records if rec.getMessage().startswith(("TX ", "RX "))]
        assert any(line.startswith("TX 0d b0 00 35") and "** **" in line for line in frame_lines)  # the masked write
        texts = [repr(x) for x in results] + [rec.getMessage() for rec in caplog.records]
        found = {t[:200]: _leaks(t, r.panel.port) for t in texts if _leaks(t, r.panel.port)}
        assert found == {}


# ---------------------------------------------------------------------------------- review fixes (Dec 2026)


def _protocol(r: Rig) -> Any:
    return r.coordinator._client._visonic_protocol


@pytest.mark.parametrize("mode", ["standard", "powerlink_bridged", "starting", "stopped", "paused", "unknown", "", None])
async def test_guard_refuses_modes_other_than_powerlink_and_standard_plus(mgr_module, smap, index_map, mode):
    async with rig(mgr_module, smap, index_map) as r:
        r.coordinator.data.mode = mode
        with pytest.raises(mgr_module.PanelNotSafe, match="Powerlink or Standard Plus"):
            await r.run(r.manager.async_refresh("core"))
        assert r.panel.log == []


async def test_guard_allows_standard_plus(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: 45}) as r:
        r.coordinator.data.mode = "standard_plus"
        await r.run(r.manager.async_refresh("core"))
        assert r.manager.ready


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        ("coordinator", "_stopping"),
        ("coordinator", "_client"),
        ("coordinator", "_command_lock"),
        ("coordinator", "_coordinator_update_timer"),
        ("coordinator", "_refresh_tasks"),
        ("client", "_visonic_protocol"),
        ("protocol", "pm_download_mode"),
        ("protocol", "_send_queue"),
        ("protocol", "pm_expected_response"),
        ("protocol", "download_code"),
        ("protocol", "download_code_user_set"),
    ],
)
async def test_guard_fails_closed_when_a_private_attribute_is_missing(mgr_module, smap, index_map, owner, name):
    async with rig(mgr_module, smap, index_map) as r:
        target = {
            "coordinator": r.coordinator,
            "client": r.coordinator._client,
            "protocol": _protocol(r),
        }[owner]
        delattr(target, name)
        with pytest.raises(mgr_module.PanelNotSafe, match="does not look as expected"):
            await r.run(r.manager.async_refresh("core"))
        r.manager._plan_refresh()  # a coordinator listener must never raise
        assert r.panel.log == []
        assert not r.coordinator._command_lock.locked() if hasattr(r.coordinator, "_command_lock") else True


async def test_guard_refuses_without_a_running_protocol(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        r.coordinator._client._visonic_protocol = None
        with pytest.raises(mgr_module.PanelNotSafe, match="no running connection"):
            await r.run(r.manager.async_refresh("core"))
        assert r.panel.log == []


@pytest.mark.parametrize("busy", ["queue", "expected", "timer", "task"])
async def test_guard_refuses_while_pyvisonic_has_work_in_flight(mgr_module, smap, index_map, busy):
    async with rig(mgr_module, smap, index_map) as r:
        p, c = _protocol(r), r.coordinator
        blocker: asyncio.Future[None] | None = None
        if busy == "queue":
            p._send_queue.items.append("keep-alive")
        elif busy == "expected":
            p.pm_expected_response.add(0x02)
        elif busy == "timer":
            c._coordinator_update_timer = lambda: None
        else:
            blocker = asyncio.get_running_loop().create_future()
            c._refresh_tasks.add(asyncio.ensure_future(blocker))
        try:
            with pytest.raises(HomeAssistantError, match="busy"):
                await r.run(r.manager.async_refresh("core"))
        finally:
            if blocker is not None:
                blocker.set_result(None)
                await asyncio.gather(*c._refresh_tasks)
        assert r.panel.log == []  # the B0 identify never went out
        assert not c._command_lock.locked()
        assert r.clock.slept.count(mgr_module.PYVISONIC_IDLE_STEP) >= 4 * 10  # waited each attempt, then gave up


async def test_guard_waits_out_a_short_burst_of_pyvisonic_traffic(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: 45}) as r:
        queue = _protocol(r)._send_queue
        queue.items.append("ack")
        real_sleep = r.manager._sleep

        async def sleep(delay: float) -> None:
            queue.items.clear()  # pyvisonic sent it meanwhile
            await real_sleep(delay)

        r.manager._sleep = sleep
        await r.run(r.manager.async_refresh("core"))
        assert r.manager.ready and r.clock.slept.count(mgr_module.PYVISONIC_IDLE_STEP) == 1


async def test_no_engine_without_the_session_guard(mgr_module, smap, index_map, monkeypatch):
    import sys

    engine_module = sys.modules[mgr_module.__name__.rsplit(".", 1)[0] + ".engine"]
    built: list[dict[str, Any]] = []

    class OldEngine:
        def __init__(self, host: str, port: int, **options: Any) -> None:
            built.append(options)
            if "session_guard" in options:
                raise TypeError("unexpected keyword argument 'session_guard'")

    monkeypatch.setattr(engine_module, "PanelConfigEngine", OldEngine)
    async with rig(mgr_module, smap, index_map) as r:
        with pytest.raises(HomeAssistantError):
            await r.run(r.manager.async_refresh("core"))
        assert len(built) == 1 and r.manager._engine is None  # no second, unguarded engine
        assert not hasattr(r.manager, "_engine_guards")


async def test_the_download_code_pyvisonic_holds_is_used(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        p = _protocol(r)
        p.download_code, p.download_code_user_set = "1234", True  # the fake panel's code
        out = await r.run(r.manager.async_set(EXIT_DELAY, 60))
        assert out["verified"] and ("index_read", 0x0F) not in r.panel.log
        p.download_code = "5678"  # pyvisonic learnt another one: the engine gets it
        with pytest.raises(HomeAssistantError, match="refused"):
            await r.run(r.manager.async_set(EXIT_DELAY, 30))
        assert r.panel.peek(r.manager.map[EXIT_DELAY].addr) == bytes([60])
        assert ("index_read", 0x0F) not in r.panel.log
        assert not any(e[0] == "read" for e in r.panel.log)  # never a raw read of 0x20E


async def test_an_untrusted_pyvisonic_code_is_not_used(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        _protocol(r).download_code = "5678"  # a default or a guess: download_code_user_set is False
        out = await r.run(r.manager.async_set(EXIT_DELAY, 60))
        assert out["verified"] and ("index_read", 0x0F) in r.panel.log  # fell back to the B0 index


async def test_a_malformed_pyvisonic_code_refuses(mgr_module, smap, index_map, caplog):
    async with rig(mgr_module, smap, index_map) as r:
        p = _protocol(r)
        p.download_code, p.download_code_user_set = "12x4", True
        with pytest.raises(mgr_module.PanelNotSafe, match="expected form") as err:
            await r.run(r.manager.async_set(EXIT_DELAY, 60))
        assert "12x4" not in str(err.value) and not any("12x4" in rec.getMessage() for rec in caplog.records)
        assert r.panel.log == []


async def test_settle_wait_holds_no_link(mgr_module, smap, index_map, monkeypatch):
    import sys

    import importlib

    transport = importlib.import_module(mgr_module.__name__.rsplit(".", 1)[0] + ".transport")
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
    async with rig(mgr_module, smap, index_map) as r:
        r.coordinator.installer_after_session = 15.0
        m = r.manager
        seen: list[int] = []
        real_sleep = m._sleep

        async def sleep(delay: float) -> None:
            if delay == 1.0:
                seen.append(links["open"])
            await real_sleep(delay)

        m._sleep = sleep
        out = await r.run(m.async_set(QUICK_ARM, 1))
        assert out["verified"] and seen and set(seen) == {0}


async def test_settle_wait_ends_at_once_when_stopping(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        r.coordinator.installer_after_session = 100.0
        m = r.manager
        await r.run(m.async_get(key=QUICK_ARM))  # one session
        r.coordinator._stopping = True
        settles_before = r.clock.slept.count(1.0)
        await m._await_settled()
        assert r.clock.slept.count(1.0) == settles_before
        m._closed = True
        r.coordinator._stopping = False
        await m._await_settled()
        assert r.clock.slept.count(1.0) == settles_before
        m._closed = False


async def test_set_of_a_session_setting_gets_the_long_timeout_and_no_session_reread(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        m = r.manager
        timeouts: list[tuple[str, float]] = []
        real_run = m._run

        async def run(op: str, call: Any, **kwargs: Any) -> Any:
            timeouts.append((op, kwargs.get("timeout", mgr_module.OP_TIMEOUT)))
            return await real_run(op, call, **kwargs)

        m._run = run
        await r.run(m.async_set(QUICK_ARM, 1))
        assert ("set", mgr_module.LONG_TIMEOUT) in timeouts
        await r.run(m.async_set(EXIT_DELAY, 60))
        assert timeouts[-1] == ("set", mgr_module.OP_TIMEOUT)
        assert m.raw_value(m.map[QUICK_ARM]) == 1
        r.clock.now += 60.0
        r.panel.log.clear()
        r.panel.drop_login_replies = 1000
        with pytest.raises(HomeAssistantError, match="busy"):
            await r.run(m.async_set(QUICK_ARM, 0))
        assert r.panel.count("login") == 4  # the set's own attempts; the re-read opened no session
        assert m.raw_value(m.map[QUICK_ARM]) is None  # outcome unknown: forgotten
        r.panel.drop_login_replies = 0


async def test_session_only_setting_is_given_up_after_three_failed_passes(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: CONTACT_WITH_REED}) as r:
        m = r.manager
        await r.run(m.async_refresh("enabled"))
        reed = m.map.zone(REED, 1)
        m.register_interest(reed)
        r.panel.drop_login_replies = 10000
        for _ in range(mgr_module.SESSION_FAILURE_LIMIT):
            assert not m._up_to_date()
            await r.run(m.async_refresh("enabled"))
            r.clock.now += 3600.0
        assert reed.addr in {f[0] for f in m._unreadable} and not m._deferred
        assert m._up_to_date()  # not tried again every hour
        r.panel.drop_login_replies = 0
        await r.run(m.async_refresh("enabled", requested=True))  # a person may still ask
        assert m.raw_value(reed) == 0


async def test_failed_pass_count_resets_on_success(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: CONTACT_WITH_REED}) as r:
        m = r.manager
        await r.run(m.async_refresh("enabled"))
        reed = m.map.zone(REED, 1)
        m.register_interest(reed)
        r.panel.drop_login_replies = 10000
        await r.run(m.async_refresh("enabled"))
        assert m._session_failures
        r.panel.drop_login_replies = 0
        r.clock.now += 3600.0
        await r.run(m.async_refresh("enabled"))
        assert m.raw_value(reed) == 0 and not m._session_failures


def test_reed_switch_stays_enabled_by_default():
    text = (MAP_DIR.parent / "entities.py").read_text()
    assert '"EE_DET_CONT_REED_SWITCH_N1": EntityDesc(SWITCH, "Reed switch", "reed_switch", True)' in text


async def test_lock_is_held_after_an_own_session_until_installer_mode_ends(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        r.coordinator.installer_after_session = 3.0
        m = r.manager
        lock = r.coordinator._command_lock
        got_lock: list[float] = []
        real_sleep = m._sleep
        arm: list[asyncio.Task[None]] = []

        async def arm_request() -> None:
            async with lock:  # what coordinator_direct.send_command does
                got_lock.append(r.clock.now)

        async def sleep(delay: float) -> None:
            if delay == mgr_module.RELEASE_STEP and not arm:
                arm.append(asyncio.ensure_future(arm_request()))
            await real_sleep(delay)

        m._sleep = sleep
        await r.run(m.async_get(key=QUICK_ARM))  # one session, read while disarmed
        await asyncio.gather(*arm)
        ended = r.panel._session_ended_at
        assert got_lock and got_lock[0] >= ended + 3.0  # the arm waited until the panel was back
        # a B0 request is not held
        before = r.clock.slept.count(mgr_module.RELEASE_STEP)
        r.clock.now += 20.0
        await r.run(m.async_get(key=EXIT_DELAY))
        assert r.clock.slept.count(mgr_module.RELEASE_STEP) == before


async def test_lock_hold_after_a_session_is_capped(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        r.coordinator.installer_after_session = 1000.0
        await r.run(r.manager.async_get(key=QUICK_ARM))
        assert r.clock.slept.count(mgr_module.RELEASE_STEP) == int(mgr_module.RELEASE_HOLD / mgr_module.RELEASE_STEP)
        assert not r.coordinator._command_lock.locked()


async def test_seeded_device_class_follows_the_coordinator(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: 45}) as r:
        m = r.manager
        await r.run(m.async_refresh("core"))
        assert m.zone_record(1)["rf_class"] == 45
        r.coordinator.data.zones[1] = types.SimpleNamespace(sensor_type_id=CONTACT_WITH_REED)
        assert m.zone_record(1)["rf_class"] == CONTACT_WITH_REED
        assert REED in {s.base for s in m.zone_settings(1)}
        class_field = (m.map.zone("EE_ZONE_SUBTYPE", 1).addr, 0, 8)
        del r.coordinator.data.zones[1]  # the zone left the integration
        m._plan_refresh()  # the coordinator listener
        assert class_field not in m._values and m.zone_record(1) is None


async def test_a_class_change_from_the_coordinator_notifies_the_entities(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: 45}) as r:
        m = r.manager
        await r.run(m.async_refresh("core"))
        assert m.zone_record(1)["rf_class"] == 45
        heard: list[int] = []
        m.async_add_listener(lambda: heard.append(m.zone_record(1)["rf_class"]))
        r.coordinator.data.zones[1] = types.SimpleNamespace(sensor_type_id=CONTACT_WITH_REED)
        for listener in list(r.coordinator.listeners):  # the coordinator pushes its update
            listener()
        assert heard == [CONTACT_WITH_REED]
        for listener in list(r.coordinator.listeners):
            listener()
        assert heard == [CONTACT_WITH_REED]  # no change, no notify


async def test_a_record_read_from_the_panel_beats_the_seed(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {13: 45}) as r:
        m = r.manager
        await r.run(m.async_refresh("core"))
        assert m.zone_record(13)["rf_class"] == 45
        r.panel.poke(r.panel.record_addr("zone", 13), ENROLLED_RECORD)  # the panel says class 0x2D
        assert await r.run(m._reread_zone(13))
        r.coordinator.data.zones[13] = types.SimpleNamespace(sensor_type_id=CONTACT_WITH_REED)
        assert m.zone_record(13)["rf_class"] == ENROLLED_RECORD[5]


async def test_bytes_settings_are_read_only(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: 1}) as r:  # a motion detector
        m = r.manager
        await r.run(m.async_refresh("core"))
        activity = m.map.zone("EE_DETECTOR_MOTION_DISARM_ACTIVITY", 1)
        assert activity.type == "BYTES"
        assert activity in m._zone_settings(1) and activity not in m.zone_settings(1)  # read, no entity
        with pytest.raises(HomeAssistantError, match="byte order unverified"):
            await r.run(m.async_set(activity, 300))
        assert not any(e[0] in ("write", "index_write", "table_write") for e in r.panel.log)
        assert not any(s.type == "BYTES" for s in m.panel_settings())


# ------------------------------------------------------- the cloud uplink on the same line (review F1)


class FakeUplink:
    """VisonicCloudUplink as panel_config sees it: busy, hold, expire_download_cache (duck-typed)."""

    def __init__(self, lock: asyncio.Lock, clock: Any) -> None:
        self.busy: str | None = None
        self.held = False
        self.events: list[tuple[Any, ...]] = []
        self._lock, self._clock = lock, clock

    def hold(self, on: bool) -> None:
        self.held = on
        self.events.append(("hold", on, self._lock.locked(), self._clock.now))

    def expire_download_cache(self, why: str) -> None:
        self.events.append(("expire", self._lock.locked()))


def _with_uplink(r: Rig) -> FakeUplink:
    up = FakeUplink(r.coordinator._command_lock, r.clock)
    r.entry.runtime_data.cloud_uplink = up
    return up


async def test_a_busy_cloud_uplink_refuses_the_attempt(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        up = _with_uplink(r)
        up.busy = "a cloud request is in flight"
        with pytest.raises(HomeAssistantError, match="busy"):
            await r.run(r.manager.async_refresh("core"))
        assert r.panel.log == [] and up.events == [] and not r.coordinator._command_lock.locked()


async def test_the_cloud_uplink_is_held_for_each_attempt(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: 45}) as r:
        up = _with_uplink(r)
        await r.run(r.manager.async_get(key=EXIT_DELAY))
        holds = [e for e in up.events if e[0] == "hold"]
        assert holds and len(holds) % 2 == 0
        assert all(e[2] for e in holds)  # all with the command lock held
        assert [e[1] for e in holds] == [True, False] * (len(holds) // 2)
        assert not up.held


async def test_b0_reads_leave_the_uplink_download_cache_alone(mgr_module, smap, index_map):
    """Review loop 4: a B0 read changes nothing on the panel, so the cloud keeps its cache."""
    async with rig(mgr_module, smap, index_map, {1: 45}) as r:
        up = _with_uplink(r)
        await r.run(r.manager.async_get(key=EXIT_DELAY))
        assert {e[0] for e in r.panel.log} == {"index_read"}
        assert [e for e in up.events if e[0] == "expire"] == []


async def test_a_b0_write_expires_the_uplink_download_cache_once(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map, {1: 45}) as r:
        up = _with_uplink(r)
        await r.run(r.manager.async_set(EXIT_DELAY, 60))
        assert [e[0] for e in r.panel.log].count("index_write") == 1
        assert [e for e in up.events if e[0] == "expire"] == [("expire", True)]  # the write attempt only
        # expiry comes before the release, so a cloud 09 released by it goes to the panel
        i = up.events.index(("expire", True))
        assert up.events[i + 1][:2] == ("hold", False)


async def test_a_download_session_expires_the_uplink_download_cache(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        up = _with_uplink(r)
        await r.run(r.manager.async_get(key=QUICK_ARM))  # read in a download session
        assert ("expire", True) in up.events


async def test_the_cloud_uplink_stays_held_until_installer_mode_ends(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:
        r.coordinator.installer_after_session = 3.0
        up = _with_uplink(r)
        await r.run(r.manager.async_get(key=QUICK_ARM))  # one download session
        ended = r.panel._session_ended_at
        releases = [e[3] for e in up.events if e[:2] == ("hold", False)]
        assert releases and releases[-1] >= ended + 3.0


async def test_an_uplink_whose_busy_check_fails_counts_as_busy(mgr_module, smap, index_map):
    async with rig(mgr_module, smap, index_map) as r:

        class Broken:
            @property
            def busy(self) -> str:
                raise RuntimeError("boom")

            def hold(self, on: bool) -> None:
                raise AssertionError("must not be held")

        r.entry.runtime_data.cloud_uplink = Broken()
        with pytest.raises(HomeAssistantError, match="busy"):
            await r.run(r.manager.async_refresh("core"))
        assert r.panel.log == []


def test_no_manager_while_panel_configuration_is_off(mgr_module):
    """Opt-in (review 3A-1): the services stay registered but say why they do nothing."""
    hass = Hass()
    entry = types.SimpleNamespace(
        entry_id="entry1", data={"type": "ethernet", "host": HOST, "port": 1}, options={},
        runtime_data=types.SimpleNamespace(coordinator=None), async_on_unload=lambda func: None,
    )
    with pytest.raises(HomeAssistantError, match="Panel configuration is turned off in the integration options"):
        mgr_module.async_get_manager(hass, entry)
    assert not any(hass.data.values())
    entry.options = {"panel_config": True}
    manager = mgr_module.async_get_manager(hass, entry)
    assert mgr_module.async_get_manager(hass, entry) is manager
    manager.close()


@pytest.mark.parametrize(
    ("busy", "why"),
    [("queue", "messages waiting to be sent"), ("expected", "waiting for a reply"), ("timer", "state update pending")],
)
async def test_the_busy_condition_is_logged_at_debug(mgr_module, smap, index_map, caplog, busy, why):
    """Review fix 9: say which pyvisonic condition held the attempt up."""
    caplog.set_level(logging.DEBUG)
    async with rig(mgr_module, smap, index_map, {1: 45}) as r:
        p, c = _protocol(r), r.coordinator
        if busy == "queue":
            p._send_queue.items.append("ack")
        elif busy == "expected":
            p.pm_expected_response.add(0x02)
        else:
            c._coordinator_update_timer = lambda: None
        real_sleep = r.manager._sleep

        async def sleep(delay: float) -> None:
            p._send_queue.items.clear()  # steady state: pyvisonic drains, the reply comes, the timer fires
            p.pm_expected_response.clear()
            c._coordinator_update_timer = None
            await real_sleep(delay)

        r.manager._sleep = sleep
        await r.run(r.manager.async_refresh("core"))
        assert r.manager.ready
    assert any("waiting for the integration" in m and why in m for m in caplog.messages)

